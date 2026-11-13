"""生成项目中的飞书传输：连接复用、断点重试和并发编排。"""

import importlib.util
import io
import json
import sys
import threading
import tomllib
import types
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from xb.utils.template_engine import TemplateEngine


@pytest.fixture()
def project(tmp_path, monkeypatch):
    target = tmp_path / "transfer"
    TemplateEngine().render_project(
        target_dir=target,
        package_name="transfer",
        enable_update=True,
        enable_feishu_notify=True,
        enable_feishu_bitable=True,
        enable_csv_test=True,
    )
    managers = types.ModuleType("managers")
    managers.get_logger = lambda _: Mock()
    managers.path_manager = Mock()
    monkeypatch.setitem(sys.modules, "managers", managers)

    loaded = []

    def load(name, relative):
        spec = importlib.util.spec_from_file_location(name, target / relative)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        loaded.append(module)
        return module

    load("feishu_http", "backend/feishu_http.py")
    yield target, load
    for module in reversed(loaded):
        for attr in ("_attachment_pool", "_push_pool"):
            if hasattr(module, attr):
                getattr(module, attr).shutdown(wait=True)
        if hasattr(module, "close_pools"):
            module.close_pools()


class Response:
    def __init__(self, body=b"", status=200, headers=None, fail_after=None):
        self.status = status
        self.headers = headers or {}
        self.stream = io.BytesIO(body)
        self.fail_after = fail_after
        self.closed = False

    def read(self, size=-1):
        if self.fail_after is not None and self.stream.tell() >= self.fail_after:
            raise OSError("模拟连接中断")
        return self.stream.read(size)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def range_response(body, start, end, total, **kwargs):
    return Response(body, 206, {"Content-Range": f"bytes {start}-{end}/{total}"}, **kwargs)


def test_download_resumes_without_counting_bytes_twice(project, tmp_path, monkeypatch):
    _, load = project
    module = load("transfer_client", "backend/services/feishu_client.py")
    monkeypatch.setattr(module.time, "sleep", Mock())
    payload = b"abcdefgh" * (640 * 1024)
    total = len(payload)
    offset = 256 * 1024
    responses = [
        Response(headers={"Content-Length": str(total)}),
        range_response(payload[:1024], 0, 1023, total),
        range_response(payload, 0, total - 1, total, fail_after=offset),
        range_response(payload[offset:], offset, total - 1, total),
    ]
    client = module.FeishuClient()
    client._open_download = Mock(side_effect=[(r, None) for r in responses])
    progress = []
    destination = tmp_path / "package.deb"
    client.download_file(
        "test", destination, lambda n, t: progress.append((n, t)), workers=1, chunk_size=total
    )
    assert destination.read_bytes() == payload
    assert client._open_download.call_args.args == ("test", f"bytes={offset}-{total - 1}")
    assert progress[-1] == (total, total)
    assert all(0 < n <= t for n, t in progress)
    assert [n for n, _ in progress] == sorted({n for n, _ in progress})
    assert all(r.closed for r in responses)
    assert not destination.with_suffix(".deb.part").exists()


@pytest.mark.parametrize("wrong_range", ["", "bytes 1-5242879/5242880", "bytes 0-5242879/9999999"])
def test_download_rejects_wrong_range_without_overwriting_target(project, tmp_path, wrong_range):
    _, load = project
    module = load("transfer_client", "backend/services/feishu_client.py")
    total = 5 * 1024 * 1024
    responses = [
        Response(headers={"Content-Length": str(total)}),
        Response(status=206),
        Response(b"bad", 206, {"Content-Range": wrong_range}),
    ]
    client = module.FeishuClient()
    client._open_download = Mock(side_effect=[(r, None) for r in responses])
    destination = tmp_path / "existing.deb"
    destination.write_bytes(b"keep")
    with pytest.raises(ValueError, match="Content-Range"):
        client.download_file("test", destination, workers=1, chunk_size=total)
    assert destination.read_bytes() == b"keep"
    assert not destination.with_suffix(".deb.part").exists()
    assert all(r.closed for r in responses)


def test_failed_download_closes_all_responses_and_stops_retrying(project, tmp_path, monkeypatch):
    _, load = project
    module = load("transfer_client", "backend/services/feishu_client.py")
    sleep = Mock()
    monkeypatch.setattr(module.time, "sleep", sleep)
    total = 5 * 1024 * 1024
    responses = [Response(headers={"Content-Length": str(total)}), Response(status=206)]
    responses += [range_response(b"", 0, total - 1, total) for _ in range(4)]
    client = module.FeishuClient()
    client._open_download = Mock(side_effect=[(r, None) for r in responses])
    destination = tmp_path / "failed.deb"
    with pytest.raises(RuntimeError, match="下载失败"):
        client.download_file("test", destination, workers=1, chunk_size=total)
    assert sleep.call_count == 3
    assert all(r.closed for r in responses)
    assert not destination.exists()
    assert not destination.with_suffix(".deb.part").exists()


@pytest.mark.parametrize(
    "name,method",
    [
        ("feishu_client", "_get_tenant_access_token"),
        ("feishu_notify", "_get_tenant_token"),
        ("feishu_bitable", "_get_tenant_token"),
    ],
)
def test_concurrent_token_refresh_is_coalesced(project, monkeypatch, name, method):
    _, load = project
    module = load("transfer_service", f"backend/services/{name}.py")
    cls = getattr(
        module,
        {
            "feishu_client": "FeishuClient",
            "feishu_notify": "FeishuNotifier",
            "feishu_bitable": "BitableWriter",
        }[name],
    )
    monkeypatch.setattr(cls, "app_id", "id")
    monkeypatch.setattr(cls, "app_secret", "secret")
    first_request = threading.Event()
    release = threading.Event()

    def token_request(*args, **kwargs):
        first_request.set()
        assert release.wait(5)
        return Response(
            json.dumps({"code": 0, "tenant_access_token": "token", "expire": 7200}).encode()
        )

    opener = Mock(side_effect=token_request)
    monkeypatch.setattr(module, "urlopen", opener)
    service = cls()
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(getattr(service, method)) for _ in range(4)]
        try:
            assert first_request.wait(5)
        finally:
            release.set()
        assert [f.result() for f in futures] == ["token"] * 4
    assert opener.call_count == 1


def test_notify_uploads_overlap_but_message_order_is_preserved(project, tmp_path, monkeypatch):
    _, load = project
    module = load("transfer_notify", "backend/services/feishu_notify.py")
    monkeypatch.setattr(module.FeishuNotifier, "mode", "app")
    notifier = module.FeishuNotifier()
    files = [tmp_path / "report.html", tmp_path / "log.txt"]
    for file in files:
        file.write_text("data")
    rendezvous = threading.Barrier(2)

    def upload(file):
        rendezvous.wait(timeout=5)  # 串行上传会超时。
        return file.name

    notifier._upload_im_file = upload
    notifier._app_send_message = Mock()
    assert notifier.notify_files("", files)
    assert [
        json.loads(c.args[1])["file_key"] for c in notifier._app_send_message.call_args_list
    ] == [f.name for f in files]


def test_schema_failure_does_not_write_record_and_can_retry(project, monkeypatch):
    _, load = project
    module = load("transfer_bitable", "backend/services/feishu_bitable.py")
    monkeypatch.setattr(module.BitableWriter, "ready", True)
    writer = module.BitableWriter()
    writer._resolve_table_url = Mock(return_value=("app", "table"))
    fields_response = {"data": {"items": module.BITABLE_FIELDS}}
    writer._request = Mock(side_effect=[{}, RuntimeError("offline")])
    assert not writer.write_record({"SN": "test"})
    assert all(c.args[0] == "GET" for c in writer._request.call_args_list)
    writer._request = Mock(side_effect=[{}, fields_response, {}, {}])
    assert writer.write_record({"SN": "test"})
    writer._request.reset_mock(side_effect=True)
    assert writer.write_record({"SN": "second"})
    assert writer._request.call_count == 1  # 热路径只写记录。


def test_concurrent_schema_preparation_only_runs_once(project):
    _, load = project
    module = load("transfer_bitable", "backend/services/feishu_bitable.py")
    writer = module.BitableWriter()
    entered = threading.Event()
    release = threading.Event()

    def request(method, path, payload=None):
        if path.endswith("/tables"):
            entered.set()
            assert release.wait(5)
        if path.endswith("/fields"):
            return {"data": {"items": module.BITABLE_FIELDS}}
        return {}

    writer._request = Mock(side_effect=request)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(writer._ensure_fields, "app", "table") for _ in range(2)]
        try:
            assert entered.wait(5)
        finally:
            release.set()
        for future in futures:
            future.result()
    assert writer._request.call_count == 3


def test_factory_push_channels_run_independently(project, monkeypatch):
    _, load = project
    notify_started = threading.Event()
    bitable_started = threading.Event()
    release = threading.Event()
    received = []

    def notify(session):
        received.append(session)
        notify_started.set()
        assert release.wait(5)
        raise RuntimeError("notification failed")

    def write(session):
        received.append(session)
        bitable_started.set()
        assert release.wait(5)

    stubs = {
        "schemas": {},
        "services": {},
        "services.factory_test": {},
        "schemas.factory_test": dict(
            TestItem=types.SimpleNamespace,
            TestSession=types.SimpleNamespace,
            TestSummary=types.SimpleNamespace,
        ),
        "services.factory_test.command_executor": dict(CommandRegistry=Mock),
        "services.factory_test.definition": dict(TestDefinition=Mock),
        "services.factory_test.report": dict(report_service=Mock()),
        "services.factory_test.result_compare": dict(
            ResultComparator=Mock, get_overall_status=lambda **_: "failed"
        ),
        "services.feishu_notify": dict(notify_test_report=notify),
        "services.feishu_bitable": dict(write_test_session=write),
    }
    for name, attrs in stubs.items():
        stub = types.ModuleType(name)
        stub.__path__ = []
        stub.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, stub)
    module = load("services.factory_test.runner", "backend/services/factory_test/runner.py")
    definition = Mock()
    definition.get_plan.return_value = types.SimpleNamespace(items=[], source="test")
    runner = module.TestRunner(definition, Mock())
    try:
        session = runner.run_once("SN", notify=True)
        assert notify_started.wait(5)
        assert bitable_started.wait(5)
        assert received == [session, session]
    finally:
        release.set()
        module._push_pool.shutdown(wait=True)
    module.logger.warning.assert_called_once()


def test_http_pool_reuses_connections_and_does_not_replay_posts(project, monkeypatch):
    http = sys.modules["feishu_http"]
    monkeypatch.setattr(http, "proxy_bypass", lambda _: True)
    peers = []
    requests = []
    authorizations = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            peers.append(self.client_address)
            requests.append((self.command, self.path))
            authorizations.append(self.headers.get("Authorization"))
            size = int(self.headers.get("Content-Length", 0))
            self.rfile.read(size)
            body = b"error" if self.path == "/error" else b"ok"
            self.send_response(
                302 if self.path == "/redirect" else 503 if self.path == "/error" else 200
            )
            if self.path == "/redirect":
                self.send_header("Location", f"http://localhost:{self.server.server_port}/arrived")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Retry-After", "0")
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET  # noqa: N815 - HTTP handler API

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        for _ in range(3):
            with http.urlopen(Request(base), timeout=2) as response:
                assert response.read() == b"ok"
        assert len(set(peers)) == 1
        with pytest.raises(HTTPError) as exc:
            http.urlopen(Request(base + "/error", data=b"record"), timeout=2)
        assert exc.value.code == 503
        assert exc.value.read() == b"error"
        assert requests.count(("POST", "/error")) == 1
        with http.urlopen(
            Request(base + "/redirect", headers={"Authorization": "Bearer private"}), timeout=2
        ) as response:
            assert response.read() == b"ok"
        assert authorizations[-2:] == ["Bearer private", None]
        # 放弃未读的响应超过池容量后，仍可获取新连接。
        for _ in range(12):
            http.urlopen(Request(base), timeout=2).close()
        with http.urlopen(Request(base), timeout=2) as response:
            assert response.read() == b"ok"
    finally:
        http.close_pools()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    "flag", ["enable_update", "enable_feishu_notify", "enable_feishu_bitable", None]
)
def test_transport_dependency_follows_feature_flags(tmp_path, flag):
    target = tmp_path / "app"
    TemplateEngine().render_project(
        target_dir=target, package_name="app", **({flag: True} if flag else {})
    )
    config = tomllib.loads((target / "pyproject.toml").read_text())
    assert any(d.startswith("urllib3") for d in config["project"]["dependencies"]) == bool(flag)
    assert (target / "backend/feishu_http.py").exists() == bool(flag)

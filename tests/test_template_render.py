"""模板渲染矩阵测试：terminal x update x logs 全组合 + csv_test 专项。

渲染到临时目录，校验：
- 条件文件按开关出现/缺席（防止模板改坏条件渲染）
- 所有生成的 .py 能通过 compile() 语法检查（防止模板产出非法 Python）
- polkit 三件套为标配（全组合生成），helper 的 install-update 分支随 --update
- CSV 测试引擎随 --csv-test 生成（产测专用参数）
"""

import ast
import asyncio
import itertools
import json
import re
import runpy
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from xb.utils.template_engine import TemplateEngine

COMBOS = list(itertools.product([False, True], repeat=3))


def _render(
    tmp_path,
    enable_terminal,
    enable_update,
    enable_logs=False,
    display_name=None,
    backend_port=None,
    enable_csv_test=False,
    enable_feishu_auth=False,
    enable_feishu_notify=False,
    enable_feishu_bitable=False,
):
    target = tmp_path / "demo"
    TemplateEngine().render_project(
        target_dir=target,
        package_name="demo",
        display_name=display_name,
        backend_port=backend_port,
        enable_terminal=enable_terminal,
        enable_update=enable_update,
        enable_logs=enable_logs,
        enable_csv_test=enable_csv_test,
        enable_feishu_auth=enable_feishu_auth,
        enable_feishu_notify=enable_feishu_notify,
        enable_feishu_bitable=enable_feishu_bitable,
    )
    return target


def test_icon_generates_png_and_ico(tmp_path):
    """--icon 项目 Windows 打包引用 resources/icon.ico，必须真实生成且进 files 白名单。"""
    from PIL import Image

    icon = tmp_path / "icon.png"
    Image.new("RGBA", (32, 32), (255, 0, 0, 255)).save(icon)
    target = tmp_path / "demo"
    TemplateEngine().render_project(
        target_dir=target,
        package_name="demo",
        display_name="Demo",
        icon_path=icon,
    )

    assert (target / "electron" / "resources" / "icon.png").exists()
    assert (target / "electron" / "resources" / "icon.ico").exists()
    pkg = json.loads((target / "electron" / "package.json").read_text(encoding="utf-8"))
    assert "resources/icon.ico" in pkg["build"]["files"]
    assert pkg["build"]["win"]["icon"] == "resources/icon.ico"

    # Linux DEB 需 hicolor 标准尺寸图标集，单张 PNG 安装后图标不显示
    assert pkg["build"]["linux"]["icon"] == "resources/icons"
    for size in (16, 32, 48, 64, 128, 256, 512):
        assert (target / "electron" / "resources" / "icons" / f"{size}x{size}.png").exists()

    # 运行窗口/任务栏图标（Linux 桌面环境需要）
    main_js = (target / "electron" / "main.js").read_text(encoding="utf-8")
    assert "icon: path.join(__dirname, 'resources', 'icon.png')" in main_js


def test_frontend_and_launcher_regressions(tmp_path):
    target = _render(tmp_path, False, True)
    app_vue = (target / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    assert "currentPage.value = 'settingsView'" in app_vue

    badge = (target / "frontend" / "src" / "components" / "GitVersionBadge.vue").read_text(
        encoding="utf-8"
    )
    assert "updatePanelRef.value?.handleCheckUpdate" in badge

    vite = (target / "frontend" / "vite.config.js").read_text(encoding="utf-8")
    assert "git log -10 --format=" in vite

    launcher = (target / "electron" / "launcher.js").read_text(encoding="utf-8")
    assert "function writeBackendPort" in launcher
    assert "yaml.dump(config" not in launcher
    assert "mainLoaded = false" in launcher

    electron_main = (target / "electron" / "main.js").read_text(encoding="utf-8")
    assert "后端进程运行中退出" in electron_main
    uninstaller = (target / "electron" / "resources" / "uninstaller.nsh").read_text(
        encoding="utf-8"
    )
    assert "[[ package_name]]-electron" not in uninstaller  # 渲染后应为真实包名
    assert "-electron" in uninstaller


def test_legacy_config_api_preserves_yaml_comments(tmp_path):
    target = _render(tmp_path, False, True)
    config_api = (target / "backend" / "api" / "config.py").read_text(encoding="utf-8")
    assert (
        "dump_yaml_with_labels(config, parse_yaml_labels(config_file), config_file)" in config_api
    )
    assert (
        "dump_yaml_with_labels(secrets, parse_yaml_labels(secrets_file), secrets_file)"
        in config_api
    )
    assert "yaml.safe_dump(config" not in config_api
    assert "obfuscate_file_plain_secrets" in config_api


def test_build_py_electron_eperm_fallback(tmp_path):
    """Windows 杀软锁定 Electron 骨架目录 EPERM 时，build.py 必须有复制模式兜底。"""
    target = _render(tmp_path, False, False)
    build_py = (target / "build.py").read_text(encoding="utf-8")
    assert "_run_electron_build(electron, electron_environment)" in build_py
    assert 'run([NPM, "run", "build"], electron, electron_environment)' not in build_py
    assert "win-unpacked.tmp" in build_py
    assert "-c.electronDist=dist/electron-skeleton" in build_py


def test_feishu_auth_template(tmp_path):
    """--feishu-auth：后端 auth 服务/路由/中间件、配置、前端登录墙按开关出现/缺席。"""
    target = _render(tmp_path, False, False, enable_feishu_auth=True)

    # 后端文件齐全（未开 update 时 services/ 包也应因 feishu_auth 存在）
    auth_svc = target / "backend" / "services" / "auth" / "__init__.py"
    assert auth_svc.exists()
    svc = auth_svc.read_text(encoding="utf-8")
    assert 'COOKIE_NAME = "demo_session"' in svc  # cookie 名随包名
    routes = (target / "backend" / "api" / "auth" / "routes.py").read_text(encoding="utf-8")
    assert "/feishu/callback" in routes

    main = (target / "backend" / "main.py").read_text(encoding="utf-8")
    assert "auth_required_middleware" in main
    assert 'app.include_router(auth_router, prefix="/api/auth")' in main

    # 配置：global_config 有 auth.required + 可配置的飞书域名（企业定制部署用）；
    # 无 update 时 secrets 仍含 feishu 凭证但不含更新专属的 update_folder_url
    global_cfg = (target / "configs" / "global_config.yaml").read_text(encoding="utf-8")
    assert "auth:" in global_cfg and "required: true" in global_cfg
    assert "feishu_base_url" in global_cfg
    assert "auth.feishu_base_url" in svc  # 服务端从配置读域名前缀
    secrets = (target / "configs" / "secrets.yaml.example").read_text(encoding="utf-8")
    assert "app_id" in secrets and "app_secret" in secrets
    assert "update_folder_url" not in secrets

    # 前端：useAuth + 登录墙 + 顶栏用户区 + 样式
    assert (target / "frontend" / "src" / "composables" / "useAuth.js").exists()
    app_vue = (target / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    assert "login-wall" in app_vue and "useAuth" in app_vue
    style = (target / "frontend" / "src" / "style.css").read_text(encoding="utf-8")
    assert ".login-wall" in style

    # dev 启动打开真实局域网 IP（所有项目）；后端生产监听仅飞书登录项目放开局域网
    vite = (target / "frontend" / "vite.config.js").read_text(encoding="utf-8")
    assert "host: '0.0.0.0'" in vite
    assert "getLocalIP()" in vite
    assert "open: `http://127.0.0.1" not in vite
    main = (target / "backend" / "main.py").read_text(encoding="utf-8")
    assert 'host="0.0.0.0"' in main

    # 部署文档恢复飞书白名单条目；前提条件文档随开关分发且端口已渲染
    doc = (target / "docs" / "服务器部署说明.md").read_text(encoding="utf-8")
    assert "/api/auth/feishu/callback" in doc
    feishu_doc = (target / "docs" / "飞书登录说明.md").read_text(encoding="utf-8")
    assert ":8000/api/auth/feishu/callback" in feishu_doc
    assert "[[" not in feishu_doc

    # 未启用时全部缺席
    plain = _render(tmp_path / "plain", False, False)
    assert not (plain / "backend" / "services" / "auth").exists()
    assert not (plain / "backend" / "api" / "auth").exists()
    assert not (plain / "frontend" / "src" / "composables" / "useAuth.js").exists()
    plain_main = (plain / "backend" / "main.py").read_text(encoding="utf-8")
    assert "auth_required_middleware" not in plain_main
    plain_cfg = (plain / "configs" / "global_config.yaml").read_text(encoding="utf-8")
    assert "auth:" not in plain_cfg
    plain_vue = (plain / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    assert "login-wall" not in plain_vue
    plain_style = (plain / "frontend" / "src" / "style.css").read_text(encoding="utf-8")
    assert ".login-wall" not in plain_style
    plain_doc = (plain / "docs" / "服务器部署说明.md").read_text(encoding="utf-8")
    assert "feishu" not in plain_doc
    assert not (plain / "docs" / "飞书登录说明.md").exists()

    # 未启用时：vite 与后端生产监听同样放开局域网（全项目一致）
    plain_vite = (plain / "frontend" / "vite.config.js").read_text(encoding="utf-8")
    assert "host: '0.0.0.0'" in plain_vite
    assert "getLocalIP()" in plain_vite
    assert 'host="0.0.0.0"' in plain_main


def test_version_manager_syncs_uv_lock(tmp_path):
    """版本 bump 同步根目录 uv.lock 的 editable 根包版本（不碰依赖/锁头），web/gui 提交清单含 uv.lock。"""
    target = _render(tmp_path, False, True)
    vm_path = target / "version" / "scripts" / "version_manager.py"
    assert "def update_uv_lock_version" in vm_path.read_text(encoding="utf-8")

    uv_lock = target / "uv.lock"
    uv_lock.write_text(
        "version = 1\n\n"
        '[[package]]\nname = "fastapi"\nversion = "0.100.0"\n'
        'source = { registry = "https://example.com" }\n\n'
        '[[package]]\nname = "demo"\nversion = "1.0.0"\n'
        'source = { editable = "." }\n',
        encoding="utf-8",
    )

    # 直接加载渲染出的脚本，验证真实行为而非仅字符串
    import importlib.util

    spec = importlib.util.spec_from_file_location("version_manager", vm_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manager = module.VersionManager(str(target))
    manager.update_uv_lock_version("2.0.0")

    content = uv_lock.read_text(encoding="utf-8")
    assert 'name = "demo"\nversion = "2.0.0"' in content
    assert 'name = "fastapi"\nversion = "0.100.0"' in content  # 依赖包不动
    assert content.startswith("version = 1")  # 锁文件格式头不动

    for name in ("web_version_manager.py", "gui_version_manager.py"):
        staged = (target / "version" / "scripts" / name).read_text(encoding="utf-8")
        assert '"uv.lock",' in staged, f"{name} 提交清单缺少 uv.lock"


def test_polkit_headless_server_support(tmp_path):
    """polkit 无头服务适配：rules 无 local/active 约束（systemd 服务不属 logind 会话）；
    helper 装完 DEB try-restart 服务 + server-service action（update 与非 update 项目都有）。"""
    target = _render(tmp_path, False, True)
    rules = (target / "electron" / "resources" / "polkit" / "privileged.rules").read_text(
        encoding="utf-8"
    )
    assert "subject.local &&" not in rules
    assert "subject.active &&" not in rules

    helper = (target / "electron" / "resources" / "polkit" / "privileged-helper.sh").read_text(
        encoding="utf-8"
    )
    assert 'try-restart "${APP}-server.service"' in helper
    assert "server-service)" in helper

    # 非 update 项目：无 install-update/try-restart，但 server-service 保留
    target2 = _render(tmp_path / "plain", False, False)
    helper2 = (target2 / "electron" / "resources" / "polkit" / "privileged-helper.sh").read_text(
        encoding="utf-8"
    )
    assert "install-update" not in helper2
    assert "try-restart" not in helper2
    assert "server-service)" in helper2


def test_build_py_safe_input_and_obfuscate_abort(tmp_path):
    """build.py 非交互环境 _safe_input 兜底 + 敏感键混淆失败必须中止（防明文进安装包）。"""
    target = _render(tmp_path, False, True)
    build_py = (target / "build.py").read_text(encoding="utf-8")
    assert "def _safe_input(" in build_py
    assert "sys.stdin.isatty()" in build_py
    assert 'input("\\n是否上传安装包到飞书云文档？(y/N): ")' not in build_py
    assert '\n        line = input("   > ")' not in build_py
    assert "敏感键混淆步骤失败，已中止构建" in build_py
    assert "继续构建，请人工检查" not in build_py


def test_update_windows_install_chain(tmp_path):
    """Windows 应用内更新：bat+一次性计划任务链路、任务名变量化、空格文件名放行。"""
    target = _render(tmp_path, False, True)  # updater 随 --update 生成

    updater = (target / "backend" / "services" / "updater.py").read_text(encoding="utf-8")
    # cmd /c 内联命令 + DETACHED_PROCESS 旧方案必须不存在
    assert "DETACHED_PROCESS" not in updater
    assert '"cmd", "/c"' not in updater
    assert "import os" in updater
    # bat + 计划任务链路
    assert "install_update.bat" in updater
    assert 'UPDATE_TASK_NAME = "DemoUpdateInstall"' in updater
    assert 'HEADLESS_TASK_NAME = "DemoServer"' in updater
    assert "schtasks" in updater
    # 含空格/括号的 NSIS 产物名放行
    assert 're.fullmatch(r"[A-Za-z0-9._ ()-]+", filename)' in updater

    pkg = json.loads((target / "electron" / "package.json").read_text(encoding="utf-8"))
    assert pkg["build"]["nsis"]["artifactName"] == "${productName}_Setup_${version}.${ext}"

    doc = (target / "docs" / "自动更新说明.md").read_text(encoding="utf-8")
    assert "UpdateInstall" in doc

    # 网页模式（无头服务）更新闭环：不关闭窗口，轮询服务恢复后自动刷新
    panel = (target / "frontend" / "src" / "components" / "version" / "UpdatePanel.vue").read_text(
        encoding="utf-8"
    )
    assert "window.desktopBridge" in panel
    assert "服务将自动重启" in panel
    assert "window.location.reload()" in panel


def test_server_deployment_template(tmp_path):
    """服务器部署：systemd 单元模板/postinst/postrm/extraResources/说明文档齐全且变量渲染。"""
    target = _render(tmp_path, False, False, backend_port=9000)

    unit = target / "electron" / "resources" / "systemd" / "demo-server@.service"
    assert unit.exists()
    content = unit.read_text(encoding="utf-8")
    assert "User=%i" in content  # 占位符由 postinst 替换，不应被提前渲染
    assert "ExecStart=/opt/Demo/resources/server-bin/server" in content

    postinst = (target / "electron" / "resources" / "postinst.py").read_text(encoding="utf-8")
    assert '"systemd" / f"{app}-server@.service"' in postinst
    assert 'systemctl", "daemon-reload"' in postinst

    postrm = (target / "electron" / "resources" / "postrm.py").read_text(encoding="utf-8")
    assert '"disable", "--now", f"{app}-server.service"' in postrm

    pkg = json.loads((target / "electron" / "package.json").read_text(encoding="utf-8"))
    assert any(e.get("from") == "resources/systemd" for e in pkg["build"]["extraResources"])

    # 说明文档按项目渲染：包名/端口已替换，不得残留模板占位符
    doc = (target / "docs" / "服务器部署说明.md").read_text(encoding="utf-8")
    assert "demo-server" in doc
    assert "DemoServer" in doc
    assert ":9000" in doc
    assert "[[" not in doc


@pytest.mark.parametrize(("enable_terminal", "enable_update", "enable_logs"), COMBOS)
def test_render_project_matrix(tmp_path, enable_terminal, enable_update, enable_logs):
    target = _render(tmp_path, enable_terminal, enable_update, enable_logs)

    # 基础骨架始终存在（含 polkit 三件套与特权客户端——标配）
    for rel in (
        "pyproject.toml",
        "dev.py",
        "build.py",
        "README.md",
        "LICENSE",
        "AGENTS.md",
        "backend/main.py",
        "backend/managers/path_manager.py",
        "backend/managers/yaml_comments.py",
        "backend/managers/privileged_manager.py",
        "electron/resources/polkit/privileged.policy",
        "electron/resources/polkit/privileged.rules",
        "electron/resources/polkit/privileged-helper.sh",
        "electron/resources/systemd/demo-server@.service",
        "docs/服务器部署说明.md",
        "frontend/src/App.vue",
        "electron/main.js",
        "configs/global_config.yaml",
        "configs/secrets.yaml.example",
        "configs/secrets.yaml",
        "version/scripts/version_manager.py",
    ):
        assert (target / rel).exists(), f"缺少基础文件 {rel}"

    # sudoers 已被 polkit 方案取代，任何组合都不应再生成
    assert not (target / "backend" / "managers" / "sudoers_manager.py").exists()

    # 条件文件按开关出现/缺席
    conditional = {
        "backend/api/terminal/routes.py": enable_terminal,
        "frontend/src/components/TerminalPanel.vue": enable_terminal,
        "frontend/src/composables/useTerminalSessions.js": enable_terminal,
        "backend/api/update/__init__.py": enable_update,
        "backend/services/updater.py": enable_update,
        "scripts/feishu_upload.py": enable_update,
        "frontend/src/composables/useUpdate.js": enable_update,
        "backend/api/logs.py": enable_logs,
        "frontend/src/components/LogViewer.vue": enable_logs,
    }
    for rel, should_exist in conditional.items():
        assert (target / rel).exists() is should_exist, f"{rel} 存在性与开关不符"

    # 生成的所有 Python 文件必须是合法语法（含带 jinja 条件的模板产物）
    for py in target.rglob("*.py"):
        source = py.read_text(encoding="utf-8")
        compile(source, str(py), "exec")

    # 所有 Vue 组件的 <script setup> 顶层不得有重复 const 声明，
    # 且 setTimeout 的赋值目标必须已声明（ESM 严格模式下未声明赋值会抛错）
    for vue in (target / "frontend" / "src").rglob("*.vue"):
        text = vue.read_text(encoding="utf-8")
        if "<script setup>" not in text:
            continue
        script = text.split("<script setup>")[1].split("</script>")[0]
        decls = re.findall(r"^const (\w+)", script, re.M)
        dupes = sorted(d for d in set(decls) if decls.count(d) > 1)
        assert not dupes, f"{vue.name} 重复声明: {dupes}"
        declared = set(decls) | set(re.findall(r"^let (\w+)", script, re.M))
        assigned = set(re.findall(r"(\w+) = setTimeout", script))
        undeclared = sorted(a for a in assigned if a not in declared)
        assert not undeclared, f"{vue.name} 未声明的 timer: {undeclared}"


def test_render_project_main_py_switches(tmp_path):
    """main.py 的路由注册随开关变化。"""
    plain = _render(tmp_path / "a", False, False)
    main_plain = (plain / "backend" / "main.py").read_text(encoding="utf-8")
    assert "terminal_router" not in main_plain
    assert "update_router" not in main_plain
    assert "logs_router" not in main_plain
    # 通用设置页是标配
    assert "settings_router" in main_plain
    assert "sudoers_manager" not in main_plain

    full = _render(tmp_path / "b", True, True, True)
    main_full = (full / "backend" / "main.py").read_text(encoding="utf-8")
    assert "terminal_router" in main_full
    assert "update_router" in main_full
    assert "logs_router" in main_full
    assert "attach_log_sink()" in main_full
    assert "settings_router" in main_full
    assert "sudoers_manager" not in main_full


def test_network_defaults_lan_ready(tmp_path):
    """前后端默认监听局域网（无头服务/多人协作入口即 局域网IP:端口）；
    安全防护靠 CORS 来源白名单与终端 WS origin 校验，而非绑定地址。"""
    target = _render(tmp_path, True, True)

    main_py = (target / "backend" / "main.py").read_text(encoding="utf-8")
    assert 'host="0.0.0.0"' in main_py
    assert "allow_origins=get_local_origins()" in main_py
    assert 'allow_origins=["*"]' not in main_py

    vite = (target / "frontend" / "vite.config.js").read_text(encoding="utf-8")
    assert "host: '0.0.0.0'" in vite
    assert "getLocalIP()" in vite
    assert "127.0.0.1:${VITE_DEV_PORT}" not in vite

    terminal = (target / "backend" / "api" / "terminal" / "routes.py").read_text(encoding="utf-8")
    assert 'is_local_origin(websocket.headers.get("origin"))' in terminal
    assert "code=1008" in terminal

    # 终端 WS origin 白名单必须放行业内网网段：页面经局域网 IP 打开时
    # origin 是 http://<内网IP>:<端口>，只认 127.0.0.1/localhost 会被 1008 拒连
    api_init = (target / "backend" / "api" / "__init__.py").read_text(encoding="utf-8")
    assert "_is_local_or_lan_host" in api_init
    assert "ip.is_loopback or ip.is_private or ip.is_link_local" in api_init


def test_terminal_ssh_mode(tmp_path):
    """终端双模式：本地 Shell 仅本机；SSH 模式任意设备输 用户名/IP/密码 连任意机器。"""
    target = _render(tmp_path, True, False)

    routes = (target / "backend" / "api" / "terminal" / "routes.py").read_text(encoding="utf-8")
    assert "_handle_ssh_terminal" in routes
    assert "paramiko" in routes
    assert "4403" in routes  # 远端设备连本地终端被拒
    assert "is_local_client" in routes
    assert '"/terminal/mode"' in routes  # 前端据此决定显示本地终端还是 SSH 表单

    reqs = (target / "pyproject.toml").read_text(encoding="utf-8")
    assert "paramiko" in reqs

    sessions = (target / "frontend" / "src" / "composables" / "useTerminalSessions.js").read_text(
        encoding="utf-8"
    )
    assert "type: 'connect'" in sessions and "mode: 'ssh'" in sessions

    panel = (target / "frontend" / "src" / "components" / "TerminalPanel.vue").read_text(
        encoding="utf-8"
    )
    assert "ssh-form" in panel
    assert "/api/terminal/mode" in panel

    # is_local_client：本机回环直连/经 vite 代理（XFF）判定
    api_init = (target / "backend" / "api" / "__init__.py").read_text(encoding="utf-8")
    assert "def is_local_client" in api_init

    # vite proxy 必须透传真实客户端 IP，否则 dev 态远端设备被误判本机
    vite = (target / "frontend" / "vite.config.js").read_text(encoding="utf-8")
    assert "xfwd: true" in vite


NETSTAT_SAMPLE = """
  TCP    127.0.0.1:80         0.0.0.0:0          LISTENING       111
  TCP    127.0.0.1:8000       0.0.0.0:0          LISTENING       222
  TCP    127.0.0.1:18080      0.0.0.0:0          LISTENING       333
  TCP    127.0.0.1:80         127.0.0.1:50000    ESTABLISHED     444
  TCP    [::]:80              [::]:0             LISTENING       555
"""


def test_dev_windows_port_parser_matches_exact_listener(tmp_path):
    target = _render(tmp_path, False, False)
    dev_path = target / "dev.py"
    tree = ast.parse(dev_path.read_text(encoding="utf-8"))
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "windows_pids_for_port"
    )
    namespace = {}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(dev_path), "exec"), namespace)
    parse = namespace["windows_pids_for_port"]
    assert parse(NETSTAT_SAMPLE, 80) == {"111", "555"}
    assert parse(NETSTAT_SAMPLE, 8000) == {"222"}
    assert parse(NETSTAT_SAMPLE, 8080) == set()


def test_electron_windows_port_parser_matches_exact_listener(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 Node.js")
    target = _render(tmp_path, False, False)
    script = r"""
const Module = require('module');
const originalLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === 'electron') return {};
  return originalLoad.call(this, request, parent, isMain);
};
const { pidsFromNetstat } = require(process.argv[1]);
const output = `
  TCP    127.0.0.1:80         0.0.0.0:0          LISTENING       111
  TCP    127.0.0.1:8000       0.0.0.0:0          LISTENING       222
  TCP    127.0.0.1:18080      0.0.0.0:0          LISTENING       333
  TCP    127.0.0.1:80         127.0.0.1:50000    ESTABLISHED     444
  TCP    [::]:80              [::]:0             LISTENING       555
`;
const actual = pidsFromNetstat(output, 80);
if (JSON.stringify(actual) !== JSON.stringify(['111', '555'])) {
  throw new Error(`unexpected pids: ${JSON.stringify(actual)}`);
}
"""
    result = subprocess.run(
        [node, "-e", script, str(target / "electron" / "port_diagnostics.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_logs_assets(tmp_path):
    """--logs 项目自带日志接口与面板，关闭时不生成。"""
    target = _render(tmp_path, False, False, True)

    logs_py = (target / "backend" / "api" / "logs.py").read_text(encoding="utf-8")
    compile(logs_py, "logs.py", "exec")
    assert "/logs/recent" in logs_py
    assert "/logs/stream" in logs_py
    # 日志功能零新增依赖：fastapi/loguru 本来就在 pyproject 里
    assert "loguru" in (target / "pyproject.toml").read_text(encoding="utf-8")

    app_vue = (target / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    assert "LogViewer" in app_vue
    assert "{ id: 'logs', label: '日志'" in app_vue

    # 前端不引入新 npm 依赖（SSE 用原生 EventSource）
    frontend_pkg = json.loads((target / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert "echarts" not in frontend_pkg["dependencies"]

    plain = _render(tmp_path / "plain", False, False, False)
    assert not (plain / "backend" / "api" / "logs.py").exists()
    assert not (plain / "frontend" / "src" / "components" / "LogViewer.vue").exists()


def test_log_viewer_aborts_initial_load_and_cleans_sse(tmp_path):
    target = _render(tmp_path, False, False, True)
    viewer = (target / "frontend" / "src" / "components" / "LogViewer.vue").read_text(
        encoding="utf-8"
    )
    assert "const API_BASE = import.meta.env.VITE_API_BASE || ''" in viewer
    assert "fetch(`${API_BASE}/api/logs/recent" in viewer
    assert "new EventSource(`${API_BASE}/api/logs/stream" in viewer
    assert "if (!res.ok) throw" in viewer
    assert "Array.isArray(data.logs)" in viewer
    assert "recentController?.abort()" in viewer
    assert "if (!unmounted) connect()" in viewer


def test_log_buffer_concurrent_writes_and_snapshots(monkeypatch, tmp_path):
    class Router:
        def __init__(self, *_args, **_kwargs):
            pass

        def get(self, *_args, **_kwargs):
            return lambda function: function

    fastapi = ModuleType("fastapi")
    fastapi.__path__ = []
    fastapi.APIRouter = Router
    fastapi.Request = object
    responses = ModuleType("fastapi.responses")
    responses.StreamingResponse = object
    loguru = ModuleType("loguru")
    loguru.logger = Mock()
    for name, module in {
        "fastapi": fastapi,
        "fastapi.responses": responses,
        "loguru": loguru,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)

    target = _render(tmp_path, False, False, True)
    namespace = runpy.run_path(str(target / "backend" / "api" / "logs.py"))

    def write_log(index):
        namespace["_log_sink"](
            SimpleNamespace(
                record={
                    "message": f"log-{index}",
                    "exception": None,
                    "time": SimpleNamespace(timestamp=lambda: 0.0),
                    "level": SimpleNamespace(name="INFO"),
                    "name": "test",
                    "function": "write",
                    "line": index,
                }
            )
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(write_log, index) for index in range(200)]
        for _ in range(20):
            snapshot = asyncio.run(namespace["logs_recent"]())
            assert snapshot["last_seq"] >= len(snapshot["logs"])
        for future in futures:
            future.result()

    final = asyncio.run(namespace["logs_recent"]())
    assert final["last_seq"] == 200
    assert [item["seq"] for item in final["logs"]] == list(range(1, 201))


def test_settings_assets(tmp_path):
    """设置页是标配：yaml 驱动 + schema 增强 + 密钥管理，无独立配置页。"""
    target = _render(tmp_path, False, False)

    settings_py = (target / "backend" / "api" / "settings.py").read_text(encoding="utf-8")
    compile(settings_py, "settings.py", "exec")
    pyproject = (target / "pyproject.toml").read_text(encoding="utf-8")
    assert "pytest>=7.0" in pyproject
    # 路径用 /app-settings（/settings 留给 config.py 的密钥接口）
    assert '"/app-settings"' in settings_py
    assert '"/settings"' not in settings_py
    # 混合模式：yaml 叶子推断 + schema 元数据增强，secrets.yaml 也进设置页
    assert "_effective_schema" in settings_py
    assert "_infer_field" in settings_py
    assert "_humanize_label" in settings_py
    assert "parse_yaml_labels" in settings_py
    assert "dump_yaml_with_labels" in settings_py
    assert "_load_fresh" in settings_py
    assert "ports.backend" in settings_py
    assert "requires_restart" in settings_py
    assert 'field["secret"] = True' in settings_py

    # FileManager 已被设置页取代：组件不再生成，导航只剩「设置」
    assert not (target / "frontend" / "src" / "components" / "FileManager.vue").exists()
    app_vue = (target / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    assert "FileManager" not in app_vue
    assert "{ id: 'settingsView', label: '设置'" in app_vue
    assert "{ id: 'settings'," not in app_vue

    # 密钥 key 自动渲染为密码框（等长圆点掩码）；不再有手动新建密钥的卡片
    settings_vue = (target / "frontend" / "src" / "components" / "SettingsView.vue").read_text(
        encoding="utf-8"
    )
    assert "field.secret ? 'password'" not in settings_vue  # 已改为 secret-wrap 分支
    assert "secret-wrap" in settings_vue
    assert "saveSecret" not in settings_vue

    # 密钥掩码等长且真实值不出后端；小眼睛按需单条取明文
    assert "_secret_mask" in settings_py
    assert '"·" * len(text)' in settings_py
    assert '"/app-settings/reveal"' in settings_py
    assert "toggleReveal" in settings_vue
    assert "eye-btn" in settings_vue


def test_display_name_defaults_to_capitalized_package(tmp_path):
    target = _render(tmp_path, False, False)
    assert "<title>Demo</title>" in (target / "frontend" / "index.html").read_text(encoding="utf-8")


def test_ports_written_to_global_config(tmp_path):
    """--port 指定后端端口时，前端端口自动 +1；不传时用默认值。"""
    target = _render(tmp_path, False, False, backend_port=9100)
    config = (target / "configs" / "global_config.yaml").read_text(encoding="utf-8")
    assert "backend: 9100" in config
    assert "frontend: 9101" in config

    default = _render(tmp_path / "d", False, False)
    default_config = (default / "configs" / "global_config.yaml").read_text(encoding="utf-8")
    assert "backend: 8000" in default_config
    assert "frontend: 5173" in default_config


def test_display_name_with_quotes_and_chinese(tmp_path):
    """显示名含引号/中文/空格时，各产物文件必须仍然合法。"""
    display_name = '我的 "Cool" App'
    target = _render(tmp_path, False, True, display_name=display_name)

    # HTML 文案直接使用显示名
    assert f"<title>{display_name}</title>" in (target / "frontend" / "index.html").read_text(
        encoding="utf-8"
    )

    # electron/package.json 必须是合法 JSON 且 description 正确
    pkg = json.loads((target / "electron" / "package.json").read_text(encoding="utf-8"))
    assert pkg["description"] == display_name
    # 技术标识不被显示名污染
    assert pkg["name"] == "demo"
    assert pkg["build"]["productName"] == "Demo"

    # Python 产物可编译且标题正确（tojson 转义后的字面量）
    main_py = (target / "backend" / "main.py").read_text(encoding="utf-8")
    compile(main_py, "main.py", "exec")
    assert f"title={json.dumps(display_name, ensure_ascii=False)}" in main_py

    # pyproject 的 TOML description 合法（TOML basic string 与 JSON 转义兼容）
    pyproject = (target / "pyproject.toml").read_text(encoding="utf-8")
    assert 'description = "我的 \\"Cool\\" App' in pyproject

    # README 标题使用显示名
    assert f"# {display_name}" in (target / "README.md").read_text(encoding="utf-8")


def test_web_version_manager_requires_session_token(tmp_path):
    target = _render(tmp_path, False, False)
    script_path = target / "version" / "scripts" / "web_version_manager.py"
    namespace = runpy.run_path(str(script_path))
    token = namespace["ACCESS_TOKEN"]
    assert namespace["is_valid_token"](token)
    assert not namespace["is_valid_token"]("wrong")
    assert not namespace["is_valid_token"](None)

    server = namespace["HTTPServer"](("127.0.0.1", 0), namespace["Handler"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        with pytest.raises(urllib.error.HTTPError) as missing:
            urllib.request.urlopen(base_url, timeout=5)
        assert missing.value.code == 403

        with urllib.request.urlopen(f"{base_url}/?token={token}", timeout=5) as response:
            html = response.read().decode("utf-8")
            assert response.status == 200
            assert response.headers["Cache-Control"] == "no-store"
            assert "token:ACCESS_TOKEN" in html

        def post(payload):
            return urllib.request.Request(
                f"{base_url}/action",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )

        with pytest.raises(urllib.error.HTTPError) as wrong:
            urllib.request.urlopen(post({"action": "skip", "token": "wrong"}), timeout=5)
        assert wrong.value.code == 403
        with urllib.request.urlopen(
            post({"action": "noop", "token": token}), timeout=5
        ) as response:
            assert json.loads(response.read()) == {"ok": True}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    source = script_path.read_text(encoding="utf-8")
    assert 'bind_host = "0.0.0.0" if is_ssh_session() else "127.0.0.1"' in source


def test_postinst_never_chowns_symlink_targets(tmp_path):
    target = _render(tmp_path, False, True)
    postinst_path = target / "electron" / "resources" / "postinst.py"
    source = postinst_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "chown_tree"
    )
    lchown = Mock()
    namespace = {
        "os": SimpleNamespace(lchown=lchown),
        "pwd": SimpleNamespace(getpwnam=lambda _user: SimpleNamespace(pw_uid=123, pw_gid=456)),
    }
    exec(
        compile(ast.Module(body=[function], type_ignores=[]), str(postinst_path), "exec"), namespace
    )

    config = tmp_path / "config"
    config.mkdir()
    regular = config / "regular.yaml"
    regular.write_text("value: 1", encoding="utf-8")
    external = tmp_path / "external.yaml"
    external.write_text("do-not-touch", encoding="utf-8")
    link = config / "linked.yaml"
    try:
        link.symlink_to(external)
    except OSError as exc:
        pytest.skip(f"当前平台无法创建文件符号链接: {exc}")

    namespace["chown_tree"](config, "demo")
    changed = [call.args[0] for call in lchown.call_args_list]
    assert config in changed and regular in changed
    assert link not in changed and external not in changed
    assert "secret.exists() and not secret.is_symlink()" in source
    assert "not target.exists() and not target.is_symlink()" in source


def test_polkit_assets_with_update(tmp_path):
    """--update 项目的 polkit 三件套：内容合法，helper 内置 install-update 分支。"""
    target = _render(tmp_path, False, True)
    polkit_dir = target / "electron" / "resources" / "polkit"

    # policy 是合法 XML，action id 与包名绑定（仅作声明文档，
    # pkexec 判定固定走 org.freedesktop.policykit.exec）
    policy = ET.parse(polkit_dir / "privileged.policy").getroot()
    action = policy.find("action")
    assert action.get("id") == "com.demo.privileged"

    # helper 是白名单执行器：case 分支 + realpath 防路径逃逸
    helper = (polkit_dir / "privileged-helper.sh").read_text(encoding="utf-8")
    assert "case" in helper
    assert "install-update" in helper
    assert "realpath" in helper
    assert "/home/" in helper
    assert "datas/updates" in helper
    assert helper.count("dpkg") == 1

    # rules 免密放行必须写在 pkexec 固定的 exec action 上，
    # 并用 program 白名单限定只对 privileged-helper 生效
    rules = (polkit_dir / "privileged.rules").read_text(encoding="utf-8")
    assert 'action.id == "org.freedesktop.policykit.exec"' in rules
    assert 'action.lookup("program") == "/usr/local/share/demo/privileged-helper"' in rules
    assert "isInGroup" in rules
    assert "com.demo.privileged" not in rules

    # managers 导出统一特权入口
    init = (target / "backend" / "managers" / "__init__.py").read_text(encoding="utf-8")
    assert "privileged_manager" in init
    mgr = (target / "backend" / "managers" / "privileged_manager.py").read_text(encoding="utf-8")
    compile(mgr, "privileged_manager.py", "exec")
    assert 'HELPER = Path("/usr/local/share/demo/privileged-helper")' in mgr

    # postinst 部署三件套，postrm 卸载即撤销授权
    postinst = (target / "electron" / "resources" / "postinst.py").read_text(encoding="utf-8")
    postrm = (target / "electron" / "resources" / "postrm.py").read_text(encoding="utf-8")
    assert "polkit-1/actions" in postinst
    assert "privileged-helper" in postinst
    assert "polkit-1/actions" in postrm
    # helper 目录 /usr/local/share/<app> 卸载时整个移除
    assert "usr/local/share" in postrm

    # updater 走 pkexec + 白名单 action，不再有 sudo 安装命令
    updater = (target / "backend" / "services" / "updater.py").read_text(encoding="utf-8")
    assert "pkexec" in updater
    assert "install-update" in updater
    assert "sudo -n" not in updater

    # DEB 打包把 polkit 目录带进安装包
    pkg = json.loads((target / "electron" / "package.json").read_text(encoding="utf-8"))
    polkit_resource = next(
        (r for r in pkg["build"]["extraResources"] if r.get("from") == "resources/polkit"),
        None,
    )
    assert polkit_resource is not None

    # secrets 模板不再有 sudo_password
    example = (target / "configs" / "secrets.yaml.example").read_text(encoding="utf-8")
    assert "sudo_password" not in example


def test_polkit_assets_standard_without_update(tmp_path):
    """polkit 是标配：未启用 --update 也生成三件套与特权客户端，
    但 helper 无 install-update 分支（更新专属），更新链路文件不生成。"""
    target = _render(tmp_path, False, False)
    polkit_dir = target / "electron" / "resources" / "polkit"

    # 三件套齐全且合法
    policy = ET.parse(polkit_dir / "privileged.policy").getroot()
    assert policy.find("action").get("id") == "com.demo.privileged"
    rules = (polkit_dir / "privileged.rules").read_text(encoding="utf-8")
    assert 'action.lookup("program") == "/usr/local/share/demo/privileged-helper"' in rules
    helper = (polkit_dir / "privileged-helper.sh").read_text(encoding="utf-8")
    assert "install-update" not in helper and "dpkg" not in helper
    compile(
        (target / "backend" / "managers" / "privileged_manager.py").read_text(encoding="utf-8"),
        "privileged_manager.py",
        "exec",
    )
    # managers 统一导出特权入口
    init = (target / "backend" / "managers" / "__init__.py").read_text(encoding="utf-8")
    assert "privileged_manager" in init

    # 部署/清理脚本同样标配
    postinst = (target / "electron" / "resources" / "postinst.py").read_text(encoding="utf-8")
    postrm = (target / "electron" / "resources" / "postrm.py").read_text(encoding="utf-8")
    assert "polkit-1/actions" in postinst and "polkit-1/actions" in postrm

    # DEB 打包仍带 polkit 目录
    pkg = json.loads((target / "electron" / "package.json").read_text(encoding="utf-8"))
    assert any(r.get("from") == "resources/polkit" for r in pkg["build"]["extraResources"])

    # 更新链路不生成，dev.py 的 polkit 管理命令可用
    assert not (target / "backend" / "services" / "updater.py").exists()
    dev_py = (target / "dev.py").read_text(encoding="utf-8")
    assert "polkit" in dev_py


def test_docs_distribution(tmp_path):
    """打包路径/版本管理/polkit 说明随所有项目分发；功能文档按开关分发。"""
    plain = _render(tmp_path / "plain", False, False)
    assert (plain / "docs" / "打包与运行路径说明.md").exists()
    assert (plain / "docs" / "版本管理说明.md").exists()
    assert (plain / "docs" / "polkit免密提权说明.md").exists()
    assert not (plain / "docs" / "自动更新说明.md").exists()
    assert not (plain / "docs" / "csv测试引擎说明.md").exists()
    assert (plain / "docs" / "images").exists()  # 截图参考资料全项目分发

    full = _render(tmp_path / "full", False, True)
    for name in (
        "打包与运行路径说明.md",
        "版本管理说明.md",
        "polkit免密提权说明.md",
        "自动更新说明.md",
    ):
        assert (full / "docs" / name).exists(), f"缺少文档 {name}"
    assert (full / "docs" / "images").is_dir()


def test_csv_test_assets(tmp_path):
    """--csv-test 生成 CSV 测试引擎全套：后端引擎 + 前端页面 + demo CSV + 文档。"""
    target = _render(tmp_path, False, False, enable_csv_test=True)

    # 后端：引擎十件（含看板聚合） + schemas + api
    for rel in (
        "backend/schemas/factory_test.py",
        "backend/services/__init__.py",
        "backend/services/factory_test/__init__.py",
        "backend/services/factory_test/command_executor.py",
        "backend/services/factory_test/commands.py",
        "backend/services/factory_test/dashboard.py",
        "backend/services/factory_test/definition.py",
        "backend/services/factory_test/report.py",
        "backend/services/factory_test/result_compare.py",
        "backend/services/factory_test/runner.py",
        "backend/services/factory_test/test_control.py",
        "backend/services/factory_test/test_data.py",
        "backend/api/factory_test/__init__.py",
        "backend/api/factory_test/routes.py",
    ):
        assert (target / rel).exists(), f"缺少文件 {rel}"

    # 数据看板：归档写结构化 result.json + 聚合路由
    report = (target / "backend" / "services" / "factory_test" / "report.py").read_text(
        encoding="utf-8"
    )
    assert "result.json" in report
    routes = (target / "backend" / "api" / "factory_test" / "routes.py").read_text(encoding="utf-8")
    assert '"/dashboard"' in routes

    # main.py 注册路由；backend_build 收录隐式导入
    main_py = (target / "backend" / "main.py").read_text(encoding="utf-8")
    assert "factory_test_router" in main_py
    build_py = (target / "backend" / "backend_build.py").read_text(encoding="utf-8")
    assert "services.factory_test" in build_py and "schemas.factory_test" in build_py

    # 引擎不绑硬件：无 pyserial、无烧录/飞书残留
    runner = (target / "backend" / "services" / "factory_test" / "runner.py").read_text(
        encoding="utf-8"
    )
    assert "serial_channel" not in runner and "upload_queue" not in runner
    assert "pyserial" not in (target / "pyproject.toml").read_text(encoding="utf-8")

    # demo CSV：列齐全、能被 definition 的表头约定解析
    csv_text = (target / "configs" / "test_plan.csv").read_text(encoding="utf-8")
    assert csv_text.splitlines()[0].startswith("分组,测试功能,测试方法,判断PASS标准,指令键")
    assert "demo_echo" in csv_text and "delay:2" in csv_text

    # commands.py 注册了 demo_echo 示例指令
    commands = (target / "backend" / "services" / "factory_test" / "commands.py").read_text(
        encoding="utf-8"
    )
    assert 'command_registry.register("demo_echo"' in commands

    # 前端：主页 + 6 组件（含看板面板） + API 客户端 + 导航
    for rel in (
        "frontend/src/views/FactoryTestView.vue",
        "frontend/src/services/factoryTestApi.js",
        "frontend/src/components/factory_test/CsvEditor.vue",
        "frontend/src/views/DashboardView.vue",
        "frontend/src/components/dashboard/PassRateTrend.vue",
        "frontend/src/components/dashboard/ItemPassRates.vue",
        "frontend/src/components/dashboard/rate-charts.css",
        "frontend/src/composables/useTrendWindow.js",
        "frontend/src/components/factory_test/ManualConfirmBanner.vue",
        "frontend/src/components/factory_test/TestGroupTable.vue",
        "frontend/src/components/factory_test/TestLogPanel.vue",
    ):
        assert (target / rel).exists(), f"缺少文件 {rel}"
    api_js = (target / "frontend" / "src" / "services" / "factoryTestApi.js").read_text(
        encoding="utf-8"
    )
    assert "getDashboard" in api_js
    view = (target / "frontend" / "src" / "views" / "FactoryTestView.vue").read_text(
        encoding="utf-8"
    )
    assert "TestDataViewer" not in view  # 历史报告并入看板页，产测页不再有入口
    assert not (
        target / "frontend" / "src" / "components" / "factory_test" / "TestDataViewer.vue"
    ).exists()
    dash = (target / "frontend" / "src" / "views" / "DashboardView.vue").read_text(encoding="utf-8")
    assert "openViewer" in dash and "sandbox=" in dash  # 记录行内报告/日志直看
    app_vue = (target / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    assert "{ id: 'dashboard', label: '看板'" in app_vue

    # csv-test 项目无首页：看板即首页（导航置顶、默认页），DashboardHome 不生成
    assert not (target / "frontend" / "src" / "components" / "DashboardHome.vue").exists()
    assert "'home'" not in app_vue
    assert "const currentPage = ref('dashboard')" in app_vue
    assert app_vue.index("'dashboard'") < app_vue.index("'csvTest'")  # 看板导航在产测之前

    # 非 csv-test 项目保持原样：首页在、无看板
    plain = _render(tmp_path / "plain", False, False)
    assert (plain / "frontend" / "src" / "components" / "DashboardHome.vue").exists()
    assert not (plain / "frontend/src/components/dashboard").exists()
    assert not (plain / "frontend/src/composables/useTrendWindow.js").exists()
    plain_app = (plain / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    assert "'home'" in plain_app and "'dashboard'" not in plain_app
    app_vue = (target / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    assert "FactoryTestView" in app_vue and "产测" in app_vue
    api_js = (target / "frontend" / "src" / "services" / "factoryTestApi.js").read_text(
        encoding="utf-8"
    )
    assert "feishu" not in api_js

    # report.py 的板卡名用显示名渲染
    report_py = (target / "backend" / "services" / "factory_test" / "report.py").read_text(
        encoding="utf-8"
    )
    assert 'BOARD_NAME = "Demo"' in report_py

    # 文档随开关分发
    assert (target / "docs" / "csv测试引擎说明.md").exists()

    # AGENTS.md 有产测约定
    agents = (target / "AGENTS.md").read_text(encoding="utf-8")
    assert "CSV 测试引擎纪律" in agents

    # 人工确认弹窗：开始测试按钮必须无条件显示（准备确认 autoCheck 模式
    # 只有这一个按钮，被门控会让弹窗无按钮且无法关闭，测试卡死）
    banner = (
        target / "frontend" / "src" / "components" / "factory_test" / "ManualConfirmBanner.vue"
    ).read_text(encoding="utf-8")
    assert 'class="btn btn-start"' in banner
    assert "isKeyTest" not in banner
    assert not re.search(r'<button[^>]*v-if="!autoCheck"[^>]*class="btn btn-start"', banner)

    # demo CSV 可被生成的 definition 表头解析（用 pandas-free 手工断言）
    import csv as csv_module

    with open(target / "configs" / "test_plan.csv", encoding="utf-8") as f:
        rows = list(csv_module.DictReader(f))
    assert len(rows) >= 4
    assert all(row.get("是否测试") == "是" for row in rows)

    # 产测组件同样遵守 Vue 约定：无重复 const、setTimeout 目标已声明
    for vue in (target / "frontend" / "src").rglob("*.vue"):
        text = vue.read_text(encoding="utf-8")
        if "<script setup>" not in text:
            continue
        script = text.split("<script setup>")[1].split("</script>")[0]
        decls = re.findall(r"^const (\w+)", script, re.M)
        dupes = sorted(d for d in set(decls) if decls.count(d) > 1)
        assert not dupes, f"{vue.name} 重复声明: {dupes}"
        declared = set(decls) | set(re.findall(r"^let (\w+)", script, re.M))
        for timer_target in re.findall(r"(\w+) = setTimeout", script):
            assert timer_target in declared, f"{vue.name} 未声明的 timer: {timer_target}"
        for timer_target in re.findall(r"(\w+) = setInterval", script):
            assert timer_target in declared, f"{vue.name} 未声明的 interval: {timer_target}"


def test_factory_polling_is_serial_and_cancelable(tmp_path):
    target = _render(tmp_path, False, False, enable_csv_test=True)
    view = (target / "frontend" / "src" / "views" / "FactoryTestView.vue").read_text(
        encoding="utf-8"
    )
    assert "setInterval" not in view
    assert "new AbortController()" in view
    assert "generation !== pollGeneration" in view
    assert "setTimeout(() => poll(generation), 500)" in view
    assert "unmounted = true" in view

    api = (target / "frontend" / "src" / "services" / "factoryTestApi.js").read_text(
        encoding="utf-8"
    )
    assert "getCurrentSession: (options = {})" in api


def test_history_report_preview_is_sandboxed(tmp_path):
    target = _render(tmp_path, False, False, enable_csv_test=True)
    # 报告预览在看板页的查看器里（TestDataViewer 已并入 DashboardView）
    viewer = (target / "frontend" / "src" / "views" / "DashboardView.vue").read_text(
        encoding="utf-8"
    )
    assert 'sandbox="allow-scripts"' in viewer
    assert "allow-same-origin" not in viewer
    assert 'referrerpolicy="no-referrer"' in viewer

    report = (target / "backend" / "services" / "factory_test" / "report.py").read_text(
        encoding="utf-8"
    )
    assert "Content-Security-Policy" in report
    assert "default-src 'none'" in report


def test_csv_overall_status_fails_closed(tmp_path):
    target = _render(tmp_path, False, False, enable_csv_test=True)
    namespace = runpy.run_path(
        str(target / "backend" / "services" / "factory_test" / "result_compare.py")
    )
    overall_status = namespace["get_overall_status"]

    def status(**overrides):
        values = {
            "total": 2,
            "passed": 2,
            "failed": 0,
            "skipped": 0,
            "stopped": False,
            "aborted": False,
        }
        values.update(overrides)
        return overall_status(**values)

    assert status() == "passed"
    assert status(total=0, passed=0) == "failed"
    assert status(total=2, passed=0, skipped=2) == "failed"
    assert status(total=2, passed=1, skipped=1) == "failed"
    assert status(total=2, passed=1, failed=1) == "failed"
    assert status(stopped=True) == "stopped"
    assert status(aborted=True) == "stopped"

    definition = (target / "backend" / "services" / "factory_test" / "definition.py").read_text(
        encoding="utf-8"
    )
    assert "测试项 CSV 缺少必需列" in definition
    assert "测试项 CSV 存在重复列" in definition


def test_csv_test_assets_absent_by_default(tmp_path):
    """不开 --csv-test 时引擎文件、路由、导航、文档都不生成。"""
    target = _render(tmp_path, False, False)
    assert not (target / "backend" / "schemas").exists()
    assert not (target / "backend" / "services" / "factory_test").exists()
    assert not (target / "backend" / "api" / "factory_test").exists()
    assert not (target / "configs" / "test_plan.csv").exists()
    assert not (target / "frontend" / "src" / "views" / "FactoryTestView.vue").exists()
    assert not (target / "frontend" / "src" / "services" / "factoryTestApi.js").exists()
    assert not (target / "docs" / "csv测试引擎说明.md").exists()
    main_py = (target / "backend" / "main.py").read_text(encoding="utf-8")
    assert "factory_test" not in main_py
    app_vue = (target / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    assert "FactoryTestView" not in app_vue
    # services/__init__.py 仅在 update/csv_test 任一启用时生成
    assert not (target / "backend" / "services").exists()


def test_feishu_notify_template(tmp_path):
    """--feishu-notify：通用通知服务（webhook/app 双模式），产测归档后自动推送。"""
    target = _render(tmp_path, False, False, enable_csv_test=True, enable_feishu_notify=True)

    svc = (target / "backend" / "services" / "feishu_notify.py").read_text(encoding="utf-8")
    compile(svc, "feishu_notify.py", "exec")
    assert "def notify_files" in svc and "_webhook_send" in svc and "_upload_im_file" in svc
    assert "notify_webhook" in svc and "receive_id" in svc

    # csv 引擎归档后自动通知（runner 挂钩，前端勾选「飞书通知」才发）
    runner = (target / "backend" / "services" / "factory_test" / "runner.py").read_text(
        encoding="utf-8"
    )
    assert "notify_test_report" in runner
    assert "if notify:" in runner
    view = (target / "frontend" / "src" / "views" / "FactoryTestView.vue").read_text(
        encoding="utf-8"
    )
    assert "notifyFeishu" in view
    schemas = (target / "backend" / "schemas" / "factory_test.py").read_text(encoding="utf-8")
    assert "notify: bool = False" in schemas

    # secrets 声明 + 文档
    secrets = (target / "configs" / "secrets.yaml.example").read_text(encoding="utf-8")
    assert "notify_webhook" in secrets and "receive_id" in secrets
    assert (target / "docs" / "飞书通知说明.md").exists()

    # 通知自测接口 + 顶栏测试按钮（无 csv 项目也能验证通道）
    notify_api = (target / "backend" / "api" / "notify.py").read_text(encoding="utf-8")
    compile(notify_api, "notify.py", "exec")
    assert '"/notify/test"' in notify_api
    main_py = (target / "backend" / "main.py").read_text(encoding="utf-8")
    assert "notify_router" in main_py
    app_vue = (target / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    assert "testNotify" in app_vue

    # 未启用：服务/挂钩/文档全部缺席（secrets 里也没有 webhook 字段）
    plain = _render(tmp_path / "plain", False, False, enable_csv_test=True)
    assert not (plain / "backend" / "services" / "feishu_notify.py").exists()
    assert not (plain / "docs" / "飞书通知说明.md").exists()
    plain_runner = (plain / "backend" / "services" / "factory_test" / "runner.py").read_text(
        encoding="utf-8"
    )
    assert "notify_test_report" not in plain_runner
    plain_view = (plain / "frontend" / "src" / "views" / "FactoryTestView.vue").read_text(
        encoding="utf-8"
    )
    assert "notifyFeishu" not in plain_view  # 无通知功能的项目不显示勾选框
    assert "notify_webhook" not in (plain / "configs" / "secrets.yaml.example").read_text(
        encoding="utf-8"
    )
    assert not (plain / "backend" / "api" / "notify.py").exists()
    plain_app = (plain / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    assert "testNotify" not in plain_app


def test_feishu_bitable_template(tmp_path):
    """--feishu-bitable：多维表格写入服务（URL 解析/自动建字段/清空白行/附件上传），
    与群通知共用产测勾选开关。"""
    target = _render(tmp_path, False, False, enable_csv_test=True, enable_feishu_bitable=True)

    svc = (target / "backend" / "services" / "feishu_bitable.py").read_text(encoding="utf-8")
    compile(svc, "feishu_bitable.py", "exec")
    assert "parse_bitable_url" in svc
    assert "重命名" in svc and "空白行" in svc  # 默认主字段改名 + 空白行清理
    assert "bitable_file" in svc  # 附件上传
    runner = (target / "backend" / "services" / "factory_test" / "runner.py").read_text(
        encoding="utf-8"
    )
    assert "write_test_session" in runner and "if notify:" in runner
    secrets = (target / "configs" / "secrets.yaml.example").read_text(encoding="utf-8")
    assert "bitable_url" in secrets
    assert (target / "docs" / "飞书多维表格说明.md").exists()

    # 未启用：全部缺席
    plain = _render(tmp_path / "plain", False, False, enable_csv_test=True)
    assert not (plain / "backend" / "services" / "feishu_bitable.py").exists()
    assert "bitable_url" not in (plain / "configs" / "secrets.yaml.example").read_text(
        encoding="utf-8"
    )
    assert not (plain / "docs" / "飞书多维表格说明.md").exists()

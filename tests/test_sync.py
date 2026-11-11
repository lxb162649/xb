"""xb sync 测试：模板升级（base=首个 commit 或 .xb/cache，theirs=当前模板同特性渲染）。

真实模板在同一版本内不会自我演进，所以"模板变化"用合成目录
（compute_sync_actions 直接注入 base/theirs）与伪造旧版首个 commit 两种方式模拟。
"""

import shutil
import tempfile
from pathlib import Path

import pytest

from tests.test_add import _git, _make_project
from xb.utils.feature_adder import (
    AddError,
    AddResult,
    _apply_actions,
    compute_sync_actions,
    run_sync,
)
from xb.utils.manifest import load_manifest, load_or_infer, save_manifest
from xb.utils.template_engine import TemplateEngine


@pytest.fixture(autouse=True)
def _fake_ai_cli(monkeypatch):
    """默认本机有 AI CLI（无 AI 拒绝执行的场景自行覆盖）。"""
    monkeypatch.setattr("xb.utils.feature_adder.detect_ai_clis", lambda: [("opencode", "opencode")])


def _sync(project: Path, **kwargs) -> AddResult:
    manifest, _ = load_or_infer(project)
    return run_sync(project, manifest, install=False, **kwargs)


def _synthetic_project(tmp_path: Path, files: dict[str, str]) -> Path:
    """造一个小项目骨架 + git 首个 commit。"""
    project = tmp_path / "demo"
    for relpath, content in files.items():
        path = project / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(project, "init", "-q")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "chore: xb init")
    return project


def _compute(project, theirs_files: dict[str, str], tmp_path, base_is_template=True):
    """直接驱动 sync 差分：theirs 用合成目录（base_is_template 默认 True，
    合成场景里首个 commit 就是纯模板）。"""
    import tempfile

    from xb.utils.feature_adder import _first_commit

    work = Path(tempfile.mkdtemp(dir=tmp_path))
    theirs = work / "theirs"
    for relpath, content in theirs_files.items():
        path = theirs / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    base_files, read_base = _first_commit(project)
    return (
        compute_sync_actions(
            project, theirs, work, base_files, read_base, base_is_template=base_is_template
        ),
        work,
    )


# ---------------------------------------------------------------- 真实模板：无演进 noop


def test_sync_noop_when_template_unchanged(tmp_path):
    """首个 commit 就是当前模板渲染结果时，sync 无事发生。"""
    project = _make_project(tmp_path)
    result = _sync(project)
    assert not result.added and not result.merged_clean and not result.conflicts
    assert not result.deleted and not result.yaml_appended
    # 清单版本被记录为当前 xb
    assert load_manifest(project)["xb_version"] is not None


def test_sync_preserves_user_code_when_template_unchanged(tmp_path):
    """模板未演进时用户改动的文件原样保留。"""
    project = _make_project(tmp_path)
    main_py = project / "backend/main.py"
    main_py.write_text(main_py.read_text(encoding="utf-8") + "\n# 业务\n", encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "业务")
    result = _sync(project)
    assert not result.merged_clean and not result.conflicts
    assert "# 业务" in main_py.read_text(encoding="utf-8")


# ---------------------------------------------------------------- 合成差分：演进语义


def test_sync_fast_forwards_untouched_file(tmp_path):
    project = _synthetic_project(tmp_path, {"a.py": "old line\n", "keep.py": "same\n"})
    actions, work = _compute(project, {"a.py": "new line\n", "keep.py": "same\n"}, tmp_path)
    kinds = {a.relpath: a.kind for a in actions}
    assert kinds == {"a.py": "ff"}

    result = AddResult(feature="sync")
    _apply_actions(project, actions, work, result)
    assert (project / "a.py").read_text(encoding="utf-8") == "new line\n"
    assert "a.py" in result.merged_clean


def test_sync_merges_user_and_template_changes(tmp_path):
    """用户改了开头、模板改了结尾 → 干净合并，两边都保留。"""
    project = _synthetic_project(tmp_path, {"a.py": "line1\nline2\nline3\n"})
    (project / "a.py").write_text("USER\nline2\nline3\n", encoding="utf-8")
    actions, work = _compute(project, {"a.py": "line1\nline2\nTEMPLATE\n"}, tmp_path)
    assert [a.kind for a in actions] == ["merge"]

    result = AddResult(feature="sync")
    _apply_actions(project, actions, work, result)
    merged = (project / "a.py").read_text(encoding="utf-8")
    assert not result.conflicts
    assert "USER" in merged and "TEMPLATE" in merged


def test_sync_conflict_writes_markers(tmp_path):
    project = _synthetic_project(tmp_path, {"a.py": "line1\n"})
    (project / "a.py").write_text("USER\n", encoding="utf-8")
    actions, work = _compute(project, {"a.py": "TEMPLATE\n"}, tmp_path)
    result = AddResult(feature="sync")
    _apply_actions(project, actions, work, result)
    assert result.conflicts == ["a.py"]
    text = (project / "a.py").read_text(encoding="utf-8")
    assert "||||||| 原模板" in text  # diff3 三段标记供 AI 裁决


def test_sync_adds_new_template_file(tmp_path):
    project = _synthetic_project(tmp_path, {"a.py": "x\n"})
    actions, work = _compute(project, {"a.py": "x\n", "b/new.py": "new\n"}, tmp_path)
    assert [(a.relpath, a.kind) for a in actions] == [("b/new.py", "new")]
    result = AddResult(feature="sync")
    _apply_actions(project, actions, work, result)
    assert (project / "b/new.py").exists()


def test_sync_deletes_template_removed_file_only_if_untouched(tmp_path):
    project = _synthetic_project(tmp_path, {"a.py": "x\n", "gone.py": "y\n", "mine.py": "z\n"})
    (project / "mine.py").write_text("z\n# 用户改过\n", encoding="utf-8")
    # theirs 里只剩 a.py —— gone.py/mine.py 被模板移除
    actions, work = _compute(project, {"a.py": "x\n"}, tmp_path)
    result = AddResult(feature="sync")
    _apply_actions(project, actions, work, result)
    assert not (project / "gone.py").exists()  # 未碰过 → 删除
    assert (project / "mine.py").exists()  # 碰过 → 跳过
    assert any(s.relpath == "mine.py" for s in result.skipped)


def test_sync_yaml_new_keys_appended(tmp_path):
    """模板给配置加了新键 → 两级补齐，用户值不动。"""
    project = _synthetic_project(
        tmp_path,
        {"configs/global_config.yaml": "ports:\n  backend: 8866  # 后端端口\n"},
    )
    theirs = {"configs/global_config.yaml": "ports:\n  backend: 8000\n\nauth:\n  required: true\n"}
    actions, work = _compute(project, theirs, tmp_path)
    assert [a.kind for a in actions] == ["yaml_append"]
    result = AddResult(feature="sync")
    _apply_actions(project, actions, work, result)
    text = (project / "configs/global_config.yaml").read_text(encoding="utf-8")
    assert "8866" in text and "auth:" in text


def test_sync_end_to_end_template_evolved(tmp_path):
    """端到端：首个 commit 是"旧版模板"（缺 health 端点），用户在其上加了业务行。

    sync 应把模板演进（health 端点回归）合并进来，且用户业务行保留。
    """
    project = tmp_path / "demo"
    TemplateEngine().render_project(target_dir=project, package_name="demo")

    # 伪造旧版模板：删掉 health 端点（模拟项目创建时模板还没有它）
    main_py = project / "backend/main.py"
    health_block = (
        '@app.get("/api/health")\nasync def health():\n    return {"status": "healthy"}\n'
    )
    content = main_py.read_text(encoding="utf-8")
    assert health_block in content
    main_py.write_text(content.replace(health_block, ""), encoding="utf-8")
    save_manifest(
        project,
        {
            "xb_version": "9.9.9",
            "package_name": "demo",
            "display_name": None,
            "backend_port": None,
            "features": [],
        },
    )
    _git(project, "init", "-q")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "chore: xb init（旧版）")

    # 用户在文件尾部加了业务代码
    main_py.write_text(main_py.read_text(encoding="utf-8") + "\n# 我的业务\n", encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "feat: 业务")

    result = _sync(project)

    assert result.synced_from == "9.9.9" and result.synced_to != "9.9.9"
    assert not result.conflicts
    merged = main_py.read_text(encoding="utf-8")
    assert health_block.strip() in merged  # 模板演进进入
    assert "# 我的业务" in merged  # 用户业务保留
    compile(merged, "main.py", "exec")
    # 清单版本写回当前 xb
    assert load_manifest(project)["xb_version"] == result.synced_to


def test_sync_never_touches_user_icons(tmp_path):
    """图标是 init --icon 定制的用户资产，sync 永不覆盖成模板默认图标。"""
    project = _synthetic_project(tmp_path, {"electron/resources/icon.png": "CUSTOM"})
    theirs = {
        "electron/resources/icon.png": "DEFAULT",
        "electron/resources/icons/16x16.png": "DEFAULT",
        "frontend/public/app-icon.ico": "DEFAULT",
    }
    actions, work = _compute(project, theirs, tmp_path)
    assert actions == []  # 全部静默排除
    result = AddResult(feature="sync")
    _apply_actions(project, actions, work, result)
    assert (project / "electron/resources/icon.png").read_text() == "CUSTOM"


def test_sync_refuses_without_ai_when_conflicts(tmp_path, monkeypatch):
    """sync 预测到冲突且无 AI CLI → 拒绝执行，一个文件都不改。"""
    monkeypatch.setattr("xb.utils.feature_adder.detect_ai_clis", list)

    project = tmp_path / "demo"
    TemplateEngine().render_project(target_dir=project, package_name="demo")
    main_py = project / "backend/main.py"
    content = main_py.read_text(encoding="utf-8")

    # 伪造旧版模板：root 端点文案不同（模拟模板后来改了这一行）。
    # 注意必须用"同一行双方改得不一样"来制造冲突——git 对"同位置双方
    # 插入不同内容"会直接拼接不冲突（实测），不能依赖
    marker_new = 'return {"message": "Hello from " + "Demo" + " Backend"}'
    marker_old = 'return {"message": "Hi from " + "Demo" + " Backend"}'
    assert marker_new in content
    old = content.replace(marker_new, marker_old)
    main_py.write_text(old, encoding="utf-8")
    save_manifest(
        project,
        {
            "xb_version": "9.9.9",
            "package_name": "demo",
            "display_name": None,
            "backend_port": None,
            "features": [],
        },
    )
    _git(project, "init", "-q")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "chore: xb init（旧版）")

    # 用户也改了同一行 → 与模板演进必冲突
    ours = old.replace(marker_old, 'return {"message": "我的根路由"}')
    assert ours != old
    main_py.write_text(ours, encoding="utf-8")
    before = main_py.read_bytes()
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "用户改动")

    with pytest.raises(AddError, match="未找到可用的 AI CLI"):
        _sync(project)
    assert main_py.read_bytes() == before  # 一个文件都没改


def test_sync_second_run_is_noop(tmp_path):
    """sync 后再 sync 必须零动作（用户真实抱怨的场景）。

    第一次 sync 有真实增量（伪造旧模板：无 health 端点）；完成后基准缓存
    落盘，第二次 sync 的 base == 当前渲染，天然零动作。
    """
    project = tmp_path / "demo"
    TemplateEngine().render_project(target_dir=project, package_name="demo")
    main_py = project / "backend/main.py"
    health_block = (
        '@app.get("/api/health")\nasync def health():\n    return {"status": "healthy"}\n'
    )
    content = main_py.read_text(encoding="utf-8")
    main_py.write_text(content.replace(health_block, ""), encoding="utf-8")
    save_manifest(
        project,
        {
            "xb_version": "9.9.9",
            "package_name": "demo",
            "display_name": None,
            "backend_port": None,
            "features": [],
        },
    )
    _git(project, "init", "-q")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "chore: xb init（旧版）")
    main_py.write_text(main_py.read_text(encoding="utf-8") + "\n# 业务\n", encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "业务")

    first = _sync(project)
    assert first.merged_clean or first.conflicts  # 第一次确有动作（health 回归）
    assert (project / ".xb/cache/backend/main.py").exists()  # 基准缓存已写
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "sync")

    second = _sync(project)
    assert not (
        second.added
        or second.merged_clean
        or second.conflicts
        or second.deleted
        or second.yaml_appended
    ), "第二次 sync 不应有任何动作"


def _project_with_logs_resolution(tmp_path, *, complete: bool) -> Path:
    """构造场景：基准缓存=无 logs 模板；清单开了 logs（本次 theirs 有增量）；
    用户 main.py 已含部分/全部 logs 缝合行 + 业务行（AI 裁决过的状态）。"""
    project = _make_project(tmp_path)  # features=[]，文件无 logs

    # 缓存 = 无 logs 的模板（上次同步的基准）
    with tempfile.TemporaryDirectory(dir=tmp_path) as tmp:
        tpl = Path(tmp) / "cache"
        TemplateEngine().render_project(target_dir=tpl, package_name="demo")
        for f in tpl.rglob("*"):
            if f.is_file():
                dest = project / ".xb/cache" / f.relative_to(tpl)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)

    manifest = load_manifest(project)
    manifest["features"] = ["logs"]
    save_manifest(project, manifest)

    main_py = project / "backend/main.py"
    resolved = main_py.read_text(encoding="utf-8").replace(
        "from api.settings import router as settings_router",
        "from api.logs import attach_log_sink, router as logs_router\n"
        "from api.settings import router as settings_router\n"
        "from api.mybiz import router as mybiz_router  # 用户业务",
    )
    if complete:
        resolved = resolved.replace(
            'app.include_router(settings_router, prefix="/api")',
            'app.include_router(logs_router, prefix="/api")\n'
            "attach_log_sink()\n"
            'app.include_router(settings_router, prefix="/api")',
        )
    main_py.write_text(resolved, encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "准备场景")
    return project


def test_sync_skips_fully_integrated_file(tmp_path):
    """AI 裁决完整（增量全在）→ 该文件完全跳过，一个字节都不动。"""
    project = _project_with_logs_resolution(tmp_path, complete=True)
    main_py = project / "backend/main.py"
    before = main_py.read_bytes()

    result = _sync(project)

    assert main_py.read_bytes() == before
    assert "backend/main.py" not in result.conflicts
    assert "backend/main.py" not in result.merged_clean
    assert (project / "backend/api/logs.py").exists()  # logs 新文件正常落地


def test_sync_partially_integrated_merges_without_duplication(tmp_path):
    """AI 裁决不完整（只有 import 缺路由注册）→ 干净合并补齐，不重复拼接。"""
    project = _project_with_logs_resolution(tmp_path, complete=False)

    _sync(project)

    text = (project / "backend/main.py").read_text(encoding="utf-8")
    assert "<<<<<<<" not in text
    assert text.count("from api.logs import") == 1  # 已有行不重复
    assert 'app.include_router(logs_router, prefix="/api")' in text  # 缺口补上
    assert "mybiz_router" in text  # 业务保留
    compile(text, "main.py", "exec")


def test_sync_never_deletes_with_first_commit_base(tmp_path):
    """首个 commit 可能混入用户自己的文件（如 .markdown-collab 工具配置），
    不能当模板删除依据——只有缓存基准（纯模板渲染）才允许删除。"""
    project = _synthetic_project(tmp_path, {"a.py": "x\n", ".markdown-collab/mcp.json": "{}\n"})
    # 模板从没有过这个文件（theirs 里没有），但它在首个 commit 里
    actions, _ = _compute(project, {"a.py": "x\n"}, tmp_path, base_is_template=False)
    assert not actions  # 不删、不提示，静默保留
    assert (project / ".markdown-collab/mcp.json").exists()


def test_first_commit_chinese_filenames_recognized(tmp_path):
    """regression：git ls-tree 默认把中文文件名转义成 \\351 形式，导致
    docs/飞书登录说明.md 被误判"不在首个 commit"而无基准跳过。
    必须 core.quotepath=false。"""
    project = _make_project(tmp_path, enable_feishu_auth=True)  # 生成中文文档
    doc = "docs/飞书登录说明.md"
    assert (project / doc).exists()
    from xb.utils.feature_adder import _first_commit

    base_files, read_base = _first_commit(project)
    assert doc in base_files  # 不加 quotepath=false 这里就匹配不上
    assert read_base(doc) is not None


def test_unresolved_files_lifecycle(tmp_path):
    """无基准文件：记入清单持续提示 → 对齐后自动消除。"""
    project = _make_project(tmp_path)  # 无 auth → 首个 commit 没有飞书登录文档
    doc = project / "docs/飞书登录说明.md"
    doc.parent.mkdir(exist_ok=True)
    doc.write_text("# 我自己写的旧版\n", encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "后加的文档")

    # 清单打开 feishu-auth → 本次 theirs 含该文档，首个 commit 没有 → 无基准跳过
    manifest = load_manifest(project)
    manifest["features"] = ["feishu-auth"]
    save_manifest(project, manifest)
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "开 auth")
    first = _sync(project)
    assert any(s.relpath == "docs/飞书登录说明.md" for s in first.skipped)
    assert "docs/飞书登录说明.md" in load_manifest(project)["unresolved_files"]
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "sync")

    # 次轮：仍未对齐 → 继续提示（不会静默吞掉）
    second = _sync(project)
    assert any(s.relpath == "docs/飞书登录说明.md" for s in second.skipped)

    # 用户对齐（与模板一致）后 → 提示消除
    doc.write_text(
        (project / ".xb/cache/docs/飞书登录说明.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "对齐")
    third = _sync(project)
    assert not any(s.relpath == "docs/飞书登录说明.md" for s in third.skipped)
    assert "docs/飞书登录说明.md" not in load_manifest(project)["unresolved_files"]


def test_increment_integrated_replace_semantics():
    """修改类增量：新版行在用户文件里 → 已集成跳过；不在 → 走合并。"""
    from xb.utils.feature_adder import _increment_integrated

    base = "a\nb\nc\n"
    theirs = "a\nB2\nc\n"  # 模板把 b 改成 B2
    assert _increment_integrated("a\nB2\nUSER\nc\n", base, theirs)  # 裁决采用了新版
    assert not _increment_integrated("a\nUSER\nc\n", base, theirs)  # 用户没有 B2
    # 删除类增量无法判定 → 不视为已集成
    assert not _increment_integrated("a\nc\n", base, "a\nc\n")
    assert not _increment_integrated("a\nb\nc\n", base, "a\nc\n")


def test_sync_dry_run_writes_nothing(tmp_path):
    project = _make_project(tmp_path)
    before = (project / "backend/main.py").read_bytes()
    result = _sync(project, dry_run=True)
    assert result.dry_run
    assert (project / "backend/main.py").read_bytes() == before

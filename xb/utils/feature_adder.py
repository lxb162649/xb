"""xb add 核心引擎：树差分 + git 三方合并。

原理：
- base   = 按清单上下文渲染"未启用该特性"的纯净模板
- theirs = 同上下文渲染"启用该特性"的纯净模板
- 两者做文件树差分：
  - 新增的文件直接落地
  - 内容变化的文本文件与用户当前代码做 git merge-file 三方合并
    （干净合并直接落盘；语义冲突保留 diff3 三段标记，生成 AI 裁决任务文件）
  - YAML 配置（global_config/secrets）做顶层键追加，只补缺失键不动用户值
  - 特性删除的文件仅在与 base 逐字节一致（用户未碰过）时才删，否则交人工
  - 收尾可按 --verify 启动开发环境探测后端健康端点与特性路由
"""

import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .ai_cli import detect_ai_clis
from .manifest import render_flags, save_manifest
from .merge3 import LABEL_BASE, LABEL_OURS, LABEL_THEIRS, merge3
from .template_engine import TemplateEngine


class AddError(Exception):
    """前置检查失败（非项目目录/非 git 仓库/工作区不干净等）。"""


@dataclass(frozen=True)
class FeatureSpec:
    name: str
    flag: str  # 渲染上下文开关变量
    description: str
    needs_uv_sync: bool = False  # pyproject.toml 变化，需要 uv sync
    needs_npm_install: bool = False  # frontend/package.json 变化，需要 npm install
    # 新特性代码依赖的基础设施符号（文件, 符号）：老项目基础设施版本过旧时
    # 树差分发现不了（该文件模板侧无特性增量），需显式检查并提示补齐
    required_symbols: tuple[tuple[str, str], ...] = ()
    # --verify 时探测的特性端点（任何非 404 响应即视为路由已注册，
    # 401=登录墙拦截、405=方法不对但都证明路由存在）
    health_endpoint: str | None = None


FEATURE_REGISTRY: dict[str, FeatureSpec] = {
    "logs": FeatureSpec(
        name="logs",
        flag="enable_logs",
        description="日志中心（后端日志 SSE 实时推送 + 级别/关键词过滤）",
        health_endpoint="/api/logs/recent",
    ),
    "terminal": FeatureSpec(
        name="terminal",
        flag="enable_terminal",
        description="内置 Web 终端（本地 Shell / SSH 双模式）",
        needs_uv_sync=True,
        needs_npm_install=True,
        required_symbols=(
            ("backend/api/__init__.py", "is_local_client"),
            ("backend/api/__init__.py", "is_local_origin"),
        ),
        health_endpoint="/api/terminal/mode",
    ),
    "update": FeatureSpec(
        name="update",
        flag="enable_update",
        description="应用内自动更新（飞书云盘发布 + 版本检查 + 下载安装）",
        needs_uv_sync=True,
        required_symbols=(
            ("backend/managers/privileged_manager.py", "def run("),
            ("backend/managers/secret_obfuscator.py", "obfuscate_file_plain_secrets"),
            ("backend/managers/yaml_comments.py", "dump_yaml_with_labels"),
        ),
        health_endpoint="/api/update/check",
    ),
    "csv-test": FeatureSpec(
        name="csv-test",
        flag="enable_csv_test",
        description="CSV 测试引擎（产测：测试项 CSV + 人工确认 + HTML 报告）",
        health_endpoint="/api/factory-test/plan",
    ),
    "feishu-auth": FeatureSpec(
        name="feishu-auth",
        flag="enable_feishu_auth",
        description="飞书登录（OAuth 扫码 + 单会话制 + 可开关强制登录墙）",
        health_endpoint="/api/auth/me",
    ),
    "feishu-notify": FeatureSpec(
        name="feishu-notify",
        flag="enable_feishu_notify",
        description="飞书群通知（webhook 发文字 / 自建应用发文件附件）",
        needs_uv_sync=True,
        health_endpoint="/api/notify/test",
    ),
    "feishu-bitable": FeatureSpec(
        name="feishu-bitable",
        flag="enable_feishu_bitable",
        description="飞书多维表格上传（自动建字段 / 附件上传 / wiki 链接解析）",
        needs_uv_sync=True,
        health_endpoint="/api/notify/test",
    ),
}

# 可再生文件：即使模板侧有变化也绝不合并，跳过并提示
NEVER_MERGE = {
    "uv.lock",
    "frontend/package-lock.json",
    "electron/package-lock.json",
}

# YAML 配置文件走顶层键追加（只补缺失键，用户已填的值和注释原样保留）
YAML_APPEND_FILES = {
    "configs/global_config.yaml",
    "configs/secrets.yaml.example",
    "configs/secrets.yaml",
}

# sync 永不触碰的用户资产：图标是 init 时按 --icon 定制的，
# 清单不记录图标来源，同步会把用户图标覆盖成模板默认图标
SYNC_EXCLUDE_FILES = {
    "electron/resources/icon.png",
    "electron/resources/icon.ico",
    "frontend/public/app-icon.png",
    "frontend/public/app-icon.ico",
}
SYNC_EXCLUDE_PREFIXES = ("electron/resources/icons/",)

# 上次同步到的纯净模板缓存：sync/add 完成后把 theirs 渲染树快照到这里，
# 作为下次 sync 的基准（base）。没有它才退回首个 commit——基准固定在过去
# 会导致模板增量被反复重放（重复合并噪音、已裁决文件被重新打上冲突标记）
SYNC_CACHE_DIR = ".xb/cache"

_TOP_KEY_RE = re.compile(r"^[A-Za-z_][\w\-]*:")


@dataclass
class FileAction:
    relpath: str
    kind: str  # "new" | "merge" | "yaml_append" | "delete" | "skip"
    note: str = ""


@dataclass
class AddResult:
    feature: str
    dry_run: bool = False
    added: list[str] = field(default_factory=list)
    merged_clean: list[str] = field(default_factory=list)
    yaml_appended: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    skipped: list[FileAction] = field(default_factory=list)
    backed_up: list[str] = field(default_factory=list)
    brief_path: Path | None = None  # 冲突裁决任务文件（有冲突时生成）
    missing_infra: list[tuple[str, str]] = field(default_factory=list)  # (文件, 符号)
    verified: bool | None = None  # --verify 启动验证结果（None=未执行）
    verify_note: str = ""
    synced_from: str | None = None  # sync：升级前 xb 版本
    synced_to: str | None = None  # sync：升级后 xb 版本


def _tree_files(root: Path) -> dict[str, Path]:
    return {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file()}


def _render_tree(target: Path, manifest: dict, extra_flag: str | None) -> None:
    flags = render_flags(manifest)
    if extra_flag:
        flags[extra_flag] = True
    TemplateEngine().render_project(
        target_dir=target,
        package_name=manifest.get("package_name") or target.name,
        display_name=manifest.get("display_name"),
        backend_port=manifest.get("backend_port"),
        **flags,
    )


def _check_preflight(project_dir: Path, force: bool) -> None:
    if not (project_dir / "pyproject.toml").exists() or not (project_dir / "backend").exists():
        raise AddError("当前目录不是 xb 生成的项目（缺少 pyproject.toml 或 backend/）")
    if shutil.which("git") is None:
        raise AddError("未检测到 git 命令，xb add 依赖 git 做三方合并")
    if not (project_dir / ".git").exists():
        raise AddError(
            "项目不是 git 仓库。xb add 需要 git 兜底（出错可 git checkout . 回滚），"
            "请先 git init 并提交现有代码"
        )
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=project_dir,
        capture_output=True,
        text=True,
    )
    # .xb/（模板缓存）是 xb 自产的可再生文件，未跟踪不算脏
    dirty = [
        line
        for line in proc.stdout.splitlines()
        if line.strip() and not line.startswith(f"?? {SYNC_CACHE_DIR.split('/')[0]}/")
    ]
    if proc.returncode == 0 and dirty and not force:
        raise AddError(
            "工作区有未提交的改动。请先 commit 或 stash，"
            "确认合并结果前保持工作区干净（或用 --force 跳过检查）"
        )


# ---------------------------------------------------------------- YAML 键级补齐（两级）


def _yaml_top_sections(text: str) -> dict[str, tuple[int, int]]:
    """顶层段切分：{键: (起始行, 结束行)}，结束行为下一顶层键或 EOF。"""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if _TOP_KEY_RE.match(line)]
    sections = {}
    for idx, start in enumerate(starts):
        key = lines[start].split(":", 1)[0].strip()
        end = starts[idx + 1] if idx + 1 < len(starts) else len(lines)
        sections[key] = (start, end)
    return sections


def _yaml_sub_keys(section_lines: list[str]) -> set[str]:
    """段内二级键（缩进一级的 `key:` 行）。"""
    keys = set()
    for line in section_lines:
        match = re.match(r"^\s+([\w\-]+):", line)
        if match:
            keys.add(match.group(1))
    return keys


def yaml_merge_missing_keys(ours_text: str, theirs_text: str) -> tuple[str, list[str]]:
    """两级键补齐：整段缺失 → 追加 theirs 原文块；段内缺子键 → 补子键行。

    用户已填的值和注释一律不动。返回 (新文本, 追加描述如 ['feishu', 'auth.required'])。
    """
    ours_lines = ours_text.splitlines()
    theirs_lines = theirs_text.splitlines()
    ours_sections = _yaml_top_sections(ours_text)
    theirs_sections = _yaml_top_sections(theirs_text)

    appended: list[str] = []
    tail_blocks: list[str] = []  # 整段缺失，追加到文末
    inline_inserts: list[tuple[int, list[str]]] = []  # (用户段结束行, 子键行)

    for key, (t_start, t_end) in theirs_sections.items():
        theirs_block = theirs_lines[t_start:t_end]
        if key not in ours_sections:
            # 向上吃掉紧挨的注释行（如 # 分组说明）
            block = list(theirs_block)
            start = t_start
            while start > 0 and theirs_lines[start - 1].lstrip().startswith("#"):
                start -= 1
                block.insert(0, theirs_lines[start])
            tail_blocks.append("\n".join(block).rstrip())
            appended.append(key)
            continue
        # 段内补缺失子键
        o_start, o_end = ours_sections[key]
        ours_subs = _yaml_sub_keys(ours_lines[o_start:o_end])
        missing_subs = []
        for line in theirs_block:
            match = re.match(r"^\s+([\w\-]+):", line)
            if match and match.group(1) not in ours_subs:
                missing_subs.append(line)
                appended.append(f"{key}.{match.group(1)}")
        if missing_subs:
            inline_inserts.append((o_end, missing_subs))

    if not appended:
        return ours_text, []

    # 段内插入按行号从大到小执行，避免行号位移
    for end, lines in sorted(inline_inserts, key=lambda item: item[0], reverse=True):
        ours_lines[end:end] = lines
    text = "\n".join(ours_lines)
    if ours_text.endswith("\n"):
        text += "\n"
    for block in tail_blocks:
        if text and not text.endswith("\n"):
            text += "\n"
        text += "\n" + block + "\n"
    return text, appended


# ---------------------------------------------------------------- 文件树差分


def compute_actions(
    project_dir: Path, manifest: dict, spec: FeatureSpec, work: Path
) -> list[FileAction]:
    """渲染 base/theirs 双份模板并做树差分，得出文件动作清单（不落盘）。"""
    base_dir = work / "base"
    theirs_dir = work / "theirs"
    _render_tree(base_dir, manifest, extra_flag=None)
    _render_tree(theirs_dir, manifest, extra_flag=spec.flag)

    base_files = _tree_files(base_dir)
    theirs_files = _tree_files(theirs_dir)

    actions: list[FileAction] = []
    for relpath, theirs_path in sorted(theirs_files.items()):
        if relpath == ".xb.json":  # 清单由引擎自身维护
            continue
        base_path = base_files.get(relpath)
        if base_path is not None and base_path.read_bytes() == theirs_path.read_bytes():
            continue  # 特性不影响该文件

        if relpath in NEVER_MERGE:
            actions.append(FileAction(relpath, "skip", "可再生文件，装依赖时自动更新"))
            continue

        dest = project_dir / relpath
        if base_path is None:
            if dest.exists():
                if dest.read_bytes() == theirs_path.read_bytes():
                    continue  # 内容一致，幂等跳过
                actions.append(FileAction(relpath, "new", "目标已存在，将备份为 .xb-backup"))
            else:
                actions.append(FileAction(relpath, "new"))
            continue

        if not dest.exists():
            actions.append(FileAction(relpath, "new", "用户已删除原文件，按新模板重建"))
            continue

        # YAML 配置：两级键补齐（用户已填的值和注释一律不动），不参与文本合并
        if relpath in YAML_APPEND_FILES:
            _merged, added_keys = yaml_merge_missing_keys(
                dest.read_text(encoding="utf-8", errors="ignore"),
                theirs_path.read_text(encoding="utf-8"),
            )
            if added_keys:
                actions.append(
                    FileAction(relpath, "yaml_append", f"追加键: {', '.join(added_keys)}")
                )
            continue

        if dest.read_bytes() == theirs_path.read_bytes():
            continue  # 用户文件已是新模板内容，幂等跳过
        actions.append(FileAction(relpath, "merge"))

    # 特性删除的文件（如 csv-test 项目不生成首页 DashboardHome）
    for relpath, base_path in sorted(base_files.items()):
        if relpath in theirs_files or relpath in NEVER_MERGE or relpath in YAML_APPEND_FILES:
            continue
        dest = project_dir / relpath
        if not dest.exists():
            continue
        if dest.read_bytes() == base_path.read_bytes():
            actions.append(FileAction(relpath, "delete"))
        else:
            actions.append(
                FileAction(relpath, "skip", "该特性会移除此文件，但你已修改过，请人工确认后删除")
            )

    return actions


def _predict_conflicts(project_dir: Path, actions: list[FileAction], work: Path) -> list[str]:
    """只读预测：对 merge 动作跑三方合并（不落盘），返回将产生冲突的文件。"""
    conflicts = []
    for action in actions:
        if action.kind != "merge":
            continue
        _, conflict_count = merge3(
            ours=project_dir / action.relpath,
            base=work / "base" / action.relpath,
            theirs=work / "theirs" / action.relpath,
        )
        if conflict_count:
            conflicts.append(action.relpath)
    return conflicts


def _require_ai_if_needed(conflicts: list[str], missing_infra: list[tuple[str, str]]) -> None:
    """需要 AI 语义裁决但本机没有可用 AI CLI 时，拒绝执行（一个文件都不改）。

    xb 不做规则猜测：冲突/基建缺失只能由大模型理解语义后处理，
    没有 AI 助手就先装好再来，避免留下一堆没人会解的冲突标记。
    """
    if not (conflicts or missing_infra):
        return
    if detect_ai_clis():
        return
    parts = []
    if conflicts:
        parts.append(f"{len(conflicts)} 个文件冲突")
    if missing_infra:
        parts.append(f"{len(missing_infra)} 个基建符号缺失")
    raise AddError(
        f"本次操作需要 AI 语义裁决（{'、'.join(parts)}），"
        "但本机未找到可用的 AI CLI（opencode / Claude Code / Codex）。\n"
        "已拒绝执行，未改动任何文件。请先安装任一 AI 编码助手再重试。"
    )


def _apply_actions(
    project_dir: Path, actions: list[FileAction], work: Path, result: AddResult
) -> None:
    theirs_dir = work / "theirs"
    base_dir = work / "base"

    for action in actions:
        relpath = action.relpath
        dest = project_dir / relpath
        theirs_path = theirs_dir / relpath
        base_path = base_dir / relpath

        if action.kind == "skip":
            result.skipped.append(action)
            continue

        if action.kind == "new":
            if dest.exists():
                backup = dest.with_name(dest.name + ".xb-backup")
                shutil.copy2(dest, backup)
                result.backed_up.append(relpath)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(theirs_path, dest)  # copy2 保留模板脚本的可执行位
            result.added.append(relpath)
            continue

        if action.kind == "delete":
            dest.unlink()
            result.deleted.append(relpath)
            continue

        if action.kind == "ff":
            # fast-forward：用户从未碰过该文件（与 base 一致），直接升级到新模板
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(theirs_path, dest)
            result.merged_clean.append(relpath)
            continue

        if action.kind == "yaml_append":
            merged_text, _keys = yaml_merge_missing_keys(
                dest.read_text(encoding="utf-8"), theirs_path.read_text(encoding="utf-8")
            )
            dest.write_text(merged_text, encoding="utf-8", newline="")
            result.yaml_appended.append(relpath)
            continue

        # merge：三方合并。冲突块保留 diff3 三段标记，交给 AI 助手做语义裁决
        try:
            merged_text, conflict_count = merge3(ours=dest, base=base_path, theirs=theirs_path)
        except UnicodeDecodeError:
            result.skipped.append(FileAction(relpath, "skip", "二进制文件无法合并，请手工对齐"))
            continue
        dest.write_text(merged_text, encoding="utf-8", newline="")
        if conflict_count:
            result.conflicts.append(relpath)
        else:
            result.merged_clean.append(relpath)


def _check_required_symbols(project_dir: Path, spec: FeatureSpec) -> list[tuple[str, str]]:
    """检查新特性代码依赖的基础设施符号在老项目里是否存在。

    树差分发现不了这类漂移（基础设施文件本身没有特性增量，不参与合并），
    老项目（旧版 xb 生成）可能缺新模板才有的 helper，不补齐会 ImportError。
    """
    missing = []
    for relpath, symbol in spec.required_symbols:
        target = project_dir / relpath
        if not target.exists() or symbol not in target.read_text(encoding="utf-8", errors="ignore"):
            missing.append((relpath, symbol))
    return missing


def _write_merge_brief(
    project_dir: Path, result: AddResult, *, slug: str, title: str, description: str
) -> Path:
    """生成 AI 裁决任务文件：用户的 AI 编码助手读它完成冲突合并。"""
    brief = project_dir / f"xb-{slug}-conflicts.md"
    files = "\n".join(f"- [ ] `{path}`" for path in result.conflicts)
    conflicts_section = f"""
## 冲突文件

{files}
"""
    if not result.conflicts:
        conflicts_section = ""
    infra_section = ""
    if result.missing_infra:
        items = "\n".join(
            f"- [ ] `{path}` 缺少 `{symbol}`" for path, symbol in result.missing_infra
        )
        infra_section = f"""
## 基础设施版本过旧（必须补齐，否则启动 ImportError）

新特性代码依赖以下符号，但项目的旧版基础设施文件里没有：

{items}

请参照最新版 xb 模板（`pip show xb-init` 查看安装位置下的
`xb/templates/` 对应文件），把缺失的 helper 移植到项目里——只加不删，
保持对现有代码的向后兼容。
"""
    brief.write_text(
        f"""# {title} — 合并冲突裁决任务（写给 AI 编码助手）

本项目刚执行了 `{description}`，
以下事项需要你理解语义后完成。

## 冲突标记格式（diff3）

```
<<<<<<< {LABEL_OURS}      ← 项目当前的代码（用户业务，可能已大幅改动，必须保留）
||||||| {LABEL_BASE}      ← 变更前的纯净模板（裁决的基准参照）
=======                   ← 分隔线，下方是新模板
>>>>>>> {LABEL_THEIRS}    ← 变更后的纯净模板（含本次模板增量）
```

## 裁决原则

1. 对比「{LABEL_BASE}」与「{LABEL_THEIRS}」，先识别本次变更带来的**增量**
   （import、路由注册、导航项、依赖、文档行、基建 helper 等）
2. 把模板增量融入「{LABEL_OURS}」——**用户的业务改动必须全部保留**，
   用户删掉的模板内容不要复活（删除是刻意的）
3. 依赖条目重复时保留用户版本（如用户的 `websockets>=x` 优先于模板的 `websockets==x`）
4. 删除全部冲突标记，保证 Python/Vue/JSON/TOML 语法合法
5. 全部完成后：删除本文件，`uv sync --all-extras` 和
   `cd frontend && npm install` 同步依赖，`./dev.py start` 验证启动正常
{conflicts_section}{infra_section}""",
        encoding="utf-8",
    )
    return brief


def _post_install(project_dir: Path, *, uv_sync: bool, npm_dirs: list[str], console) -> None:
    """依赖文件变化时自动同步依赖；失败仅提示，不中断。"""
    if uv_sync and shutil.which("uv"):
        console.print("[green]→[/green] pyproject.toml 已更新，执行 uv sync --all-extras ...")
        # --all-extras：模板把 pyinstaller 等构建工具放在 optional-dependencies，
        # 裸 uv sync 会把它们从虚拟环境里清掉，导致 build.py 打包失败
        proc = subprocess.run(
            ["uv", "sync", "--all-extras"],
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if proc.returncode != 0:
            console.print(
                "[yellow]⚠[/yellow]  uv sync 失败，请稍后手动执行 [cyan]uv sync --all-extras[/cyan]"
            )
    if npm_dirs and shutil.which("npm"):
        import os

        npm_command = "npm.cmd" if os.name == "nt" and shutil.which("npm.cmd") else "npm"
        for sub in npm_dirs:
            console.print(f"[green]→[/green] {sub}/package.json 已更新，执行 npm install ...")
            proc = subprocess.run(
                [npm_command, "install", "--no-audit", "--no-fund"],
                cwd=project_dir / sub,
                capture_output=True,
                text=True,
                timeout=600,
            )
            if proc.returncode != 0:
                console.print(
                    f"[yellow]⚠[/yellow]  {sub} npm install 失败，请稍后手动执行 "
                    f"[cyan]cd {sub} && npm install[/cyan]"
                )


# ---------------------------------------------------------------- --verify 启动验证


def _http_status(url: str, timeout: float = 5) -> int | None:
    """GET 探测：有 HTTP 响应返回状态码（含 401/405），连不上返回 None。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError):
        return None


def _poll_status(url: str, timeout_s: float = 60) -> int | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        status = _http_status(url)
        if status is not None:
            return status
        time.sleep(1)
    return None


def _backend_port(project_dir: Path) -> int:
    config = project_dir / "configs" / "global_config.yaml"
    try:
        data = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
        port = (data.get("ports") or {}).get("backend")
        if isinstance(port, int):
            return port
    except (OSError, yaml.YAMLError):
        pass
    return 8000


def verify_startup(project_dir: Path, health_endpoint: str | None, console) -> tuple[bool, str]:
    """启动开发环境，探测后端健康端点与特性路由，最后恢复停止。

    判定：/api/health 有任何 HTTP 响应 = 后端活着（401 是登录墙正常行为）；
    特性端点响应非 404 = 路由已注册（405=只接受其他方法，同样证明已挂载）。
    """
    port = _backend_port(project_dir)
    base = f"http://127.0.0.1:{port}"
    console.print("[green]→[/green] 启动开发环境做验证（完成后自动停止）...")
    start = subprocess.run(
        [sys.executable, "dev.py", "start"],
        cwd=project_dir,
        capture_output=True,
        text=True,
        timeout=300,
    )
    try:
        if start.returncode != 0:
            tail = (start.stdout or "").strip().splitlines()[-3:]
            return False, "dev.py start 失败: " + " / ".join(tail)
        if _poll_status(f"{base}/api/health", timeout_s=60) is None:
            return False, "后端 /api/health 60s 无响应（查 datas/logs/backend.log）"
        if health_endpoint:
            status = _poll_status(f"{base}{health_endpoint}", timeout_s=20)
            if status is None:
                return False, f"{health_endpoint} 无响应"
            if status == 404:
                return False, f"{health_endpoint} 返回 404，特性路由未注册"
            return True, f"后端正常，{health_endpoint} 已注册（HTTP {status}）"
        return True, "后端正常"
    finally:
        subprocess.run(
            [sys.executable, "dev.py", "stop"],
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=60,
        )


def _say(console, message: str) -> None:
    """console 为 None（测试/脚本）时退化为 print。"""
    (console.print if console else print)(message)


def auto_commit(project_dir: Path, result: AddResult, message: str, console) -> bool:
    """--commit：确认合并产物完整后自动 git 提交。

    提交门槛（任一不满足则放弃提交，交用户处理）：
    - 冲突文件的 <<<<<<< 标记必须清零（AI 裁决完毕）
    - 基建缺失符号必须已补齐
    - --verify 跑过的必须是通过（未跑不拦）
    AI 忘删的裁决任务文件由这里代为清理。
    """
    for relpath in result.conflicts:
        text = (project_dir / relpath).read_text(encoding="utf-8", errors="ignore")
        if "<<<<<<<" in text or ">>>>>>>" in text:
            _say(console, f"[yellow]⚠[/yellow]  {relpath} 仍有冲突标记，裁决未完成，跳过自动提交")
            return False
    still_missing = [
        (p, s)
        for p, s in result.missing_infra
        if not (project_dir / p).exists()
        or s not in (project_dir / p).read_text(encoding="utf-8", errors="ignore")
    ]
    if still_missing:
        _say(console, "[yellow]⚠[/yellow]  基建符号未补齐，跳过自动提交")
        return False
    if result.verified is False:
        _say(console, "[yellow]⚠[/yellow]  启动验证未通过，跳过自动提交")
        return False
    if result.brief_path and result.brief_path.exists():
        result.brief_path.unlink()  # AI 干完活忘删的任务文件，代为清理

    add = subprocess.run(["git", "add", "-A"], cwd=project_dir, capture_output=True)
    if add.returncode != 0:
        _say(console, "[yellow]⚠[/yellow]  git add 失败，跳过自动提交")
        return False
    commit = subprocess.run(
        ["git", "commit", "-m", message], cwd=project_dir, capture_output=True, text=True
    )
    if commit.returncode != 0:
        _say(console, f"[yellow]⚠[/yellow]  git commit 失败: {commit.stderr.strip()[:200]}")
        return False
    _say(console, f"[green]✓[/green] 已自动提交: {message}")
    return True


def run_add(
    project_dir: Path,
    feature_name: str,
    manifest: dict,
    *,
    dry_run: bool = False,
    force: bool = False,
    install: bool = True,
    verify: bool = False,
    console=None,
) -> AddResult:
    """执行特性添加。前置失败抛 AddError；结果通过 AddResult 返回。"""
    spec = FEATURE_REGISTRY.get(feature_name)
    if spec is None:
        raise AddError(f"未知特性: {feature_name}（可用: {', '.join(FEATURE_REGISTRY)}）")

    flags = render_flags(manifest)
    if flags.get(spec.flag):
        raise AddError(f"特性 {feature_name} 已启用，无需重复添加")

    _check_preflight(project_dir, force)

    result = AddResult(feature=feature_name, dry_run=dry_run)
    with tempfile.TemporaryDirectory(prefix="xb-add-") as tmp:
        work = Path(tmp)
        actions = compute_actions(project_dir, manifest, spec, work)

        if dry_run:
            predicted = set(_predict_conflicts(project_dir, actions, work))
            for action in actions:
                if action.kind == "new":
                    result.added.append(action.relpath)
                elif action.kind == "merge":
                    (
                        result.conflicts if action.relpath in predicted else result.merged_clean
                    ).append(action.relpath)
                elif action.kind == "yaml_append":
                    result.yaml_appended.append(action.relpath)
                elif action.kind == "delete":
                    result.deleted.append(action.relpath)
                else:
                    result.skipped.append(action)
                if "备份" in action.note:
                    result.backed_up.append(action.relpath)
            return result

        # 无 AI 不执行：预测冲突与基建缺失（被本次合并覆盖的文件不算缺失）
        touched = {a.relpath for a in actions}
        predicted_conflicts = _predict_conflicts(project_dir, actions, work)
        predicted_missing = [
            (p, s) for p, s in _check_required_symbols(project_dir, spec) if p not in touched
        ]
        _require_ai_if_needed(predicted_conflicts, predicted_missing)

        _apply_actions(project_dir, actions, work, result)
        _write_template_cache(project_dir, work / "theirs")  # 下次 sync 的精确基准

    result.missing_infra = _check_required_symbols(project_dir, spec)

    if result.conflicts or result.missing_infra:
        # 有冲突：TOML/JSON 里带标记，装依赖必失败，留给裁决后手动执行
        result.brief_path = _write_merge_brief(
            project_dir,
            result,
            slug=f"add-{spec.name}",
            title=f"xb add {spec.name}",
            description=f"xb add {spec.name}（{spec.description}）",
        )
    else:
        if install:
            applied = set(result.added) | set(result.merged_clean) | set(result.yaml_appended)
            _post_install(
                project_dir,
                uv_sync=spec.needs_uv_sync and "pyproject.toml" in applied,
                npm_dirs=(
                    ["frontend"]
                    if spec.needs_npm_install and "frontend/package.json" in applied
                    else []
                ),
                console=console,
            )
        if verify:
            ok, note = verify_startup(project_dir, spec.health_endpoint, console)
            result.verified, result.verify_note = ok, note

    # 更新清单：标记特性已启用（老项目推断出的清单也在此一并补写落盘）
    features = list(dict.fromkeys([*manifest.get("features", []), feature_name]))
    manifest["features"] = features
    save_manifest(project_dir, manifest)
    return result


# ---------------------------------------------------------------- xb sync 模板升级


def _first_commit(project_dir: Path):
    """首个 commit（= init 时旧版 xb 渲染的纯净模板）的文件清单与内容读取器。

    这是 sync 的基准面：base 取首个 commit 而非当前模板重渲染，
    这样 theirs − base 恰好是"模板自项目创建以来的全部演进"。
    """
    proc = subprocess.run(
        ["git", "rev-list", "--max-parents=0", "HEAD"],
        cwd=project_dir,
        capture_output=True,
        text=True,
    )
    roots = proc.stdout.split()
    if proc.returncode != 0 or not roots:
        raise AddError("仓库没有任何 commit，无法确定 init 时的模板基准")
    root = roots[-1]  # 多个 root 时取最老的
    # core.quotepath=false：默认 ls-tree 把中文等非 ASCII 文件名转义成
    # "docs/\351\243\236..." 的引用形式，永远匹配不上真实路径，会被误判为
    # "不在首个 commit"（docs/飞书登录说明.md 就是这样被冤枉的）
    files = set(
        subprocess.run(
            ["git", "-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", root],
            cwd=project_dir,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
    )

    def read(relpath: str) -> bytes | None:
        proc = subprocess.run(
            ["git", "show", f"{root}:{relpath}"],
            cwd=project_dir,
            capture_output=True,
        )
        return proc.stdout if proc.returncode == 0 else None

    return files, read


def _increment_integrated(ours_text: str, base_text: str, theirs_text: str) -> bool:
    """模板增量（theirs 相对 base 的纯新增行）是否已全部存在于用户文件中。

    这是"AI 已裁决过"的标志：上轮 sync 的冲突文件经裁决后既含用户业务
    又含模板增量，若不加此护栏，本轮 sync 会把冲突标记重新写回去。
    模板改动含修改/删除行时无法安全判定 → 返回 False 走正常合并。
    """
    import difflib

    base_lines = base_text.splitlines()
    theirs_lines = theirs_text.splitlines()
    ours_lines = {line.strip() for line in ours_text.splitlines() if line.strip()}
    matcher = difflib.SequenceMatcher(a=base_lines, b=theirs_lines, autojunk=False)
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag == "insert":
            for line in theirs_lines[j1:j2]:
                if line.strip() and line.strip() not in ours_lines:
                    return False
        elif tag == "replace":
            # 模板改行：新版行都已在用户文件里 → 视为已集成（裁决采用了新版本）
            for line in theirs_lines[j1:j2]:
                if line.strip() and line.strip() not in ours_lines:
                    return False
        elif tag == "delete":
            return False  # 删除行无法安全判定（用户可能刻意保留），走正常合并
    return True


def _cache_base(project_dir: Path):
    """上次同步的模板缓存作为基准；没有缓存返回 None（调用方退回首个 commit）。"""
    cache_dir = project_dir / SYNC_CACHE_DIR
    if not cache_dir.is_dir():
        return None
    files = _tree_files(cache_dir)
    if not files:
        return None

    def read(relpath: str) -> bytes | None:
        path = files.get(relpath)
        return path.read_bytes() if path else None

    return set(files), read


def _write_template_cache(
    project_dir: Path, theirs_dir: Path, exclude: set[str] | None = None
) -> None:
    """把本次 theirs 渲染树快照为下次 sync 的基准（git 忽略，丢了退回首个 commit）。

    exclude：本次被跳过的文件（无基准/二进制等未实际落地的）不进缓存——
    进了缓存等于宣称"已同步到新模板"，跳过就会变成永久跳过。
    """
    cache_dir = project_dir / SYNC_CACHE_DIR
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
    for relpath, src in _tree_files(theirs_dir).items():
        if exclude and relpath in exclude:
            continue
        dest = cache_dir / relpath
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)


def compute_sync_actions(
    project_dir: Path,
    theirs_dir: Path,
    work: Path,
    base_files: set[str],
    read_base,
    *,
    base_is_template: bool = False,
) -> list[FileAction]:
    """sync 差分：base=上次同步缓存或首个 commit，theirs=当前 xb 同特性渲染。

    - 模板未演进的文件（theirs == base）一律不碰，用户改动天然保留
    - 用户从未碰过的文件（ours == base）直接快进升级（ff）
    - 模板新增文件直接落地
    - 模板删除的文件仅在基准是纯模板渲染（缓存）且用户未碰过时才删——
      首个 commit 可能混入用户自己的文件（init 时一并提交的工具/文档），
      不能当模板删除依据（误删过 .markdown-collab/.mcp-server.json）
    """
    actions: list[FileAction] = []
    theirs_files = _tree_files(theirs_dir)
    base_dir = work / "base"

    for relpath, theirs_path in sorted(theirs_files.items()):
        if (
            relpath == ".xb.json"
            or relpath in NEVER_MERGE
            or relpath in SYNC_EXCLUDE_FILES
            or relpath.startswith(SYNC_EXCLUDE_PREFIXES)
        ):
            continue
        theirs_bytes = theirs_path.read_bytes()
        dest = project_dir / relpath

        # YAML 配置合并不需要 base（两级键补齐只认缺失键），最先处理
        if relpath in YAML_APPEND_FILES:
            if not dest.exists():
                actions.append(FileAction(relpath, "new", "项目里缺失，按新模板补齐"))
                continue
            _merged, added_keys = yaml_merge_missing_keys(
                dest.read_text(encoding="utf-8", errors="ignore"),
                theirs_path.read_text(encoding="utf-8"),
            )
            if added_keys:
                actions.append(
                    FileAction(relpath, "yaml_append", f"追加键: {', '.join(added_keys)}")
                )
            continue

        base_bytes = read_base(relpath) if relpath in base_files else None

        if base_bytes is None:
            # 首个 commit 里没有：模板新增文件，或项目是 pull 上游模板过来的
            # （老项目无基准可比对，不猜）
            if not dest.exists():
                actions.append(FileAction(relpath, "new", "模板新增"))
            elif dest.read_bytes() != theirs_bytes:
                actions.append(
                    FileAction(relpath, "skip", "无模板基准（不在首个 commit），请人工比对")
                )
            continue

        if theirs_bytes == base_bytes:
            continue  # 模板未演进，用户改动天然保留

        # 模板有演进
        if not dest.exists():
            actions.append(FileAction(relpath, "new", "项目里缺失，按新模板补齐"))
        elif dest.read_bytes() == base_bytes:
            actions.append(FileAction(relpath, "ff"))  # 用户未碰过，直接升级
        elif dest.read_bytes() == theirs_bytes:
            continue  # 已是新模板内容
        else:
            dest_text = dest.read_text(encoding="utf-8", errors="ignore")
            base_text = base_bytes.decode("utf-8", errors="ignore")
            theirs_text = theirs_path.read_text(encoding="utf-8", errors="ignore")
            # 护栏 1：模板增量已集成（含 AI 裁决过的文件）→ 不动。
            # 必须先于重放合并：git 对"双方同位置插入不同内容"会静默拼接，
            # 重放已集成的合并会产出重复 import/路由定义
            if _increment_integrated(dest_text, base_text, theirs_text):
                continue
            base_path = base_dir / relpath
            base_path.parent.mkdir(parents=True, exist_ok=True)
            base_path.write_bytes(base_bytes)
            try:
                merged_text, _conflicts = merge3(ours=dest, base=base_path, theirs=theirs_path)
            except UnicodeDecodeError:
                actions.append(FileAction(relpath, "merge"))  # 二进制交给 apply 报跳过
                continue
            # 护栏 2：重放结果与现状逐字节一致 → 静默跳过（消除重复合并噪音）
            if merged_text.encode("utf-8") == dest.read_bytes():
                continue
            actions.append(FileAction(relpath, "merge"))

    # 模板删除的文件：仅基准是纯模板渲染（缓存）时可信
    for relpath in sorted(base_files - set(theirs_files)):
        if (
            relpath == ".xb.json"
            or relpath in NEVER_MERGE
            or relpath in YAML_APPEND_FILES
            or relpath in SYNC_EXCLUDE_FILES
            or relpath.startswith(SYNC_EXCLUDE_PREFIXES)
        ):
            continue
        dest = project_dir / relpath
        if not dest.exists():
            continue
        if not base_is_template:
            continue  # 首个 commit 可能混入用户文件，保守不删
        base_bytes = read_base(relpath)
        if base_bytes is not None and dest.read_bytes() == base_bytes:
            actions.append(FileAction(relpath, "delete"))
        else:
            actions.append(
                FileAction(relpath, "skip", "新模板已移除此文件，但你已修改过，请人工确认后删除")
            )

    return actions


def run_sync(
    project_dir: Path,
    manifest: dict,
    *,
    dry_run: bool = False,
    force: bool = False,
    install: bool = True,
    verify: bool = False,
    console=None,
) -> AddResult:
    """把项目的模板/基建升级到当前 xb 版本（特性开关不变）。"""
    from .. import __version__

    _check_preflight(project_dir, force)
    # 基准选择：优先上次同步的模板缓存（精确反映"上次同步到哪个模板"，含
    # 历次 add 带入的特性文件）；没有缓存才退回首个 commit（旧版 xb 的渲染）
    cached = _cache_base(project_dir)
    if cached is not None:
        base_files, read_base = cached
        base_is_template = True  # 缓存是纯模板渲染快照，删除判定可信
    else:
        base_files, read_base = _first_commit(project_dir)
        base_is_template = False  # 首个 commit 可能混入用户文件，不可作删除依据

    result = AddResult(feature="sync", dry_run=dry_run)
    result.synced_from = manifest.get("xb_version")
    result.synced_to = __version__

    with tempfile.TemporaryDirectory(prefix="xb-sync-") as tmp:
        work = Path(tmp)
        theirs_dir = work / "theirs"
        _render_tree(theirs_dir, manifest, extra_flag=None)
        actions = compute_sync_actions(
            project_dir, theirs_dir, work, base_files, read_base, base_is_template=base_is_template
        )

        # 未对齐文件跟踪：无基准跳过的文件记入清单，每次 sync 持续提示；
        # 用户/AI 对齐（内容与模板一致）或被正常合并后自动消除
        unresolved = set(manifest.get("unresolved_files") or [])
        actioned = {a.relpath for a in actions}
        theirs_files = _tree_files(theirs_dir)
        for action in actions:
            if action.kind == "skip" and "无模板基准" in action.note:
                unresolved.add(action.relpath)
        for relpath in sorted(unresolved):
            if relpath in actioned and any(
                a.relpath == relpath and a.kind != "skip" for a in actions
            ):
                unresolved.discard(relpath)  # 已有基准并参与合并，进入正常轨道
                continue
            dest = project_dir / relpath
            theirs_path = theirs_files.get(relpath)
            if dest.exists() and theirs_path and dest.read_bytes() == theirs_path.read_bytes():
                unresolved.discard(relpath)  # 已对齐（人工/AI 比对完成）
            elif relpath not in actioned:
                actions.append(
                    FileAction(
                        relpath, "skip", "历史无基准文件，仍未与模板对齐（可让 AI 比对合并）"
                    )
                )
        manifest["unresolved_files"] = sorted(unresolved)

        if dry_run:
            predicted = set(_predict_conflicts(project_dir, actions, work))
            for action in actions:
                if action.kind == "new":
                    result.added.append(action.relpath)
                elif action.kind == "ff":
                    result.merged_clean.append(action.relpath)
                elif action.kind == "merge":
                    (
                        result.conflicts if action.relpath in predicted else result.merged_clean
                    ).append(action.relpath)
                elif action.kind == "yaml_append":
                    result.yaml_appended.append(action.relpath)
                elif action.kind == "delete":
                    result.deleted.append(action.relpath)
                else:
                    result.skipped.append(action)
            return result

        # 无 AI 不执行：预测到冲突先拒绝，一个文件都不改
        _require_ai_if_needed(_predict_conflicts(project_dir, actions, work), [])

        _apply_actions(project_dir, actions, work, result)
        # 下次 sync 的精确基准
        _write_template_cache(project_dir, theirs_dir)

    if result.conflicts:
        result.brief_path = _write_merge_brief(
            project_dir,
            result,
            slug="sync",
            title="xb sync",
            description=f"xb sync（模板基建升级到 xb {__version__}）",
        )
    else:
        if install:
            applied = set(result.added) | set(result.merged_clean) | set(result.yaml_appended)
            _post_install(
                project_dir,
                uv_sync="pyproject.toml" in applied,
                npm_dirs=[d for d in ("frontend", "electron") if f"{d}/package.json" in applied],
                console=console,
            )
        if verify:
            ok, note = verify_startup(project_dir, None, console)
            result.verified, result.verify_note = ok, note

    # 记录同步后的 xb 版本（下次 sync 的演进参照）
    manifest["xb_version"] = __version__
    save_manifest(project_dir, manifest)
    return result

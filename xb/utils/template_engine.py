"""
模板引擎 - 负责生成项目文件
"""

import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

from jinja2 import Environment, PackageLoader, select_autoescape


class TemplateEngine:
    def __init__(self):
        self.env = Environment(
            loader=PackageLoader("xb", "templates"),
            autoescape=select_autoescape(),
            keep_trailing_newline=True,
            trim_blocks=True,
            lstrip_blocks=True,
            variable_start_string="[[",
            variable_end_string="]]",
            block_start_string="[%",
            block_end_string="%]",
            comment_start_string="[#",
            comment_end_string="#]",
        )
        # 输出带引号的 JSON 字符串字面量，用于 JS/JSON/Python/TOML 字符串上下文，
        # 保证显示名含引号、反斜杠时产物仍合法；中文保持原样不转 \u。
        self.env.filters["tojson"] = lambda value: json.dumps(value, ensure_ascii=False)

    def render_project(
        self,
        target_dir: Path,
        package_name: str,
        display_name: str | None = None,
        backend_port: int | None = None,
        enable_terminal: bool = False,
        enable_update: bool = False,
        enable_logs: bool = False,
        enable_csv_test: bool = False,
        enable_feishu_auth: bool = False,
        enable_feishu_notify: bool = False,
        enable_feishu_bitable: bool = False,
        icon_path: Path | None = None,
    ):
        target_dir.mkdir(parents=True, exist_ok=True)

        # 显示名只用于窗口标题、README 等 UI 文案；包名/安装路径等技术标识
        # 一律保持 ASCII 包名，不受显示名影响。
        safe_display_name = (display_name or "").strip() or package_name.capitalize()

        # 端口：显式指定后端端口时，前端开发端口取 +1，避免多个生成项目
        # 同时 dev 时都抢默认 5173（Vite strictPort 会直接启动失败）。
        # 后端最大 65534：前端取 +1 后仍不能超过 65535。
        if backend_port is not None and not 1 <= backend_port <= 65534:
            raise ValueError("后端端口必须在 1-65534 之间（前端端口会自动 +1）")
        # 图标：未指定时用模板自带默认图标（紫青渐变 >_ 终端符），保证所有项目
        # 都有 favicon/窗口图标/安装包图标，不再退回 Electron 默认图标
        if icon_path is None:
            icon_path = (
                Path(__file__).resolve().parent.parent / "templates" / "assets" / "app-icon.png"
            )
        context = {
            "package_name": package_name,
            "package_name_upper": package_name.upper(),
            "package_name_capitalized": package_name.capitalize(),
            "display_name": safe_display_name,
            "backend_port": backend_port if backend_port else 8000,
            "frontend_port": (backend_port + 1) if backend_port else 5173,
            "enable_terminal": enable_terminal,
            "enable_update": enable_update,
            "enable_logs": enable_logs,
            "enable_csv_test": enable_csv_test,
            "enable_feishu_auth": enable_feishu_auth,
            "enable_feishu_notify": enable_feishu_notify,
            "enable_feishu_bitable": enable_feishu_bitable,
            "icon_path": icon_path,
            "current_year": datetime.now().year,
        }

        self._create_backend(target_dir, context)
        self._create_frontend(target_dir, context)
        self._create_electron(target_dir, context)
        self._create_configs(target_dir, context)
        self._create_scripts(target_dir, context)
        self._create_version(target_dir, context)
        self._create_root_files(target_dir, context)

    def _create_backend(self, target_dir: Path, context: Dict[str, Any]):
        backend_dir = target_dir / "backend"
        backend_dir.mkdir(exist_ok=True)

        (backend_dir / "api").mkdir(exist_ok=True)
        (backend_dir / "managers").mkdir(exist_ok=True)

        self._render_template("backend/main.py.j2", backend_dir / "main.py", context)
        self._render_template(
            "backend/backend_build.py.j2", backend_dir / "backend_build.py", context
        )

        self._render_template(
            "backend/api/__init__.py.j2", backend_dir / "api" / "__init__.py", context
        )
        self._render_template(
            "backend/api/config.py.j2", backend_dir / "api" / "config.py", context
        )
        self._render_template("backend/api/ports.py.j2", backend_dir / "api" / "ports.py", context)

        if context["enable_terminal"]:
            terminal_dir = backend_dir / "api" / "terminal"
            terminal_dir.mkdir(exist_ok=True)
            self._render_template(
                "backend/api/terminal/__init__.py.j2",
                terminal_dir / "__init__.py",
                context,
            )
            self._render_template(
                "backend/api/terminal/routes.py.j2",
                terminal_dir / "routes.py",
                context,
            )

        if (
            context["enable_update"]
            or context["enable_feishu_notify"]
            or context["enable_feishu_bitable"]
        ):
            self._render_template(
                "backend/feishu_http.py.j2", backend_dir / "feishu_http.py", context
            )

        if context["enable_update"]:
            update_dir = backend_dir / "api" / "update"
            update_dir.mkdir(exist_ok=True)
            self._render_template(
                "backend/api/update/__init__.py.j2",
                update_dir / "__init__.py",
                context,
            )

        if context["enable_logs"]:
            self._render_template(
                "backend/api/logs.py.j2", backend_dir / "api" / "logs.py", context
            )

        # 通用设置页是标配：yaml 驱动 + schema 元数据增强
        self._render_template(
            "backend/api/settings.py.j2", backend_dir / "api" / "settings.py", context
        )

        self._render_template(
            "backend/managers/__init__.py.j2", backend_dir / "managers" / "__init__.py", context
        )
        self._render_template(
            "backend/managers/path_manager.py.j2",
            backend_dir / "managers" / "path_manager.py",
            context,
        )
        self._render_template(
            "backend/managers/yaml_comments.py.j2",
            backend_dir / "managers" / "yaml_comments.py",
            context,
        )
        self._render_template(
            "backend/managers/logger_manager.py.j2",
            backend_dir / "managers" / "logger_manager.py",
            context,
        )

        # privileged_manager 是标配（polkit 免密提权基础设施），不随 --update 门控
        self._render_template(
            "backend/managers/privileged_manager.py.j2",
            backend_dir / "managers" / "privileged_manager.py",
            context,
        )

        # services/ 包：自动更新、CSV 测试引擎、飞书登录、飞书通知任一启用都需要
        if (
            context["enable_update"]
            or context["enable_csv_test"]
            or context["enable_feishu_auth"]
            or context["enable_feishu_notify"]
            or context["enable_feishu_bitable"]
        ):
            services_dir = backend_dir / "services"
            services_dir.mkdir(exist_ok=True)
            self._render_template(
                "backend/services/__init__.py.j2",
                services_dir / "__init__.py",
                context,
            )

        # secret_obfuscator 是标配（secrets.yaml 明文敏感键落盘混淆，防围观）
        self._render_template(
            "backend/managers/secret_obfuscator.py.j2",
            backend_dir / "managers" / "secret_obfuscator.py",
            context,
        )

        if context["enable_update"]:
            self._render_template(
                "backend/app_version.py.j2", backend_dir / "app_version.py", context
            )
            self._render_template(
                "backend/services/updater.py.j2",
                services_dir / "updater.py",
                context,
            )
            self._render_template(
                "backend/services/feishu_client.py.j2",
                services_dir / "feishu_client.py",
                context,
            )

        if context["enable_feishu_notify"]:
            # 飞书群通知：通用通知服务（webhook / 自建应用双模式）
            self._render_template(
                "backend/services/feishu_notify.py.j2",
                services_dir / "feishu_notify.py",
                context,
            )
        if context["enable_feishu_notify"] or context["enable_feishu_bitable"]:
            # 飞书自测接口（群通知/多维表格共用一个面板）
            self._render_template(
                "backend/api/notify.py.j2",
                backend_dir / "api" / "notify.py",
                context,
            )
        if context["enable_feishu_bitable"]:
            # 飞书多维表格：通用写入服务（自动建字段/附件上传/wiki 链接解析）
            self._render_template(
                "backend/services/feishu_bitable.py.j2",
                services_dir / "feishu_bitable.py",
                context,
            )

        if context["enable_feishu_auth"]:
            # 飞书 OAuth 登录：services/auth 会话与令牌 + api/auth 路由
            auth_api_dir = backend_dir / "api" / "auth"
            auth_api_dir.mkdir(exist_ok=True)
            self._render_template(
                "backend/api/auth/__init__.py.j2",
                auth_api_dir / "__init__.py",
                context,
            )
            self._render_template(
                "backend/api/auth/routes.py.j2",
                auth_api_dir / "routes.py",
                context,
            )
            auth_svc_dir = services_dir / "auth"
            auth_svc_dir.mkdir(exist_ok=True)
            self._render_template(
                "backend/services/auth/__init__.py.j2",
                auth_svc_dir / "__init__.py",
                context,
            )

        if context["enable_csv_test"]:
            # CSV 测试引擎（产测专用）：CSV 定义测试项 + 指令注册表执行 +
            # HTML 报告归档 + 历史报告浏览
            schemas_dir = backend_dir / "schemas"
            schemas_dir.mkdir(exist_ok=True)
            self._render_template(
                "backend/schemas/__init__.py.j2", schemas_dir / "__init__.py", context
            )
            self._render_template(
                "backend/schemas/factory_test.py.j2",
                schemas_dir / "factory_test.py",
                context,
            )
            factory_test_dir = backend_dir / "services" / "factory_test"
            factory_test_dir.mkdir(parents=True, exist_ok=True)
            for name in (
                "__init__",
                "command_executor",
                "commands",
                "dashboard",
                "definition",
                "report",
                "result_compare",
                "runner",
                "test_control",
                "test_data",
            ):
                self._render_template(
                    f"backend/services/factory_test/{name}.py.j2",
                    factory_test_dir / f"{name}.py",
                    context,
                )
            factory_test_api_dir = backend_dir / "api" / "factory_test"
            factory_test_api_dir.mkdir(parents=True, exist_ok=True)
            self._render_template(
                "backend/api/factory_test/__init__.py.j2",
                factory_test_api_dir / "__init__.py",
                context,
            )
            self._render_template(
                "backend/api/factory_test/routes.py.j2",
                factory_test_api_dir / "routes.py",
                context,
            )

    def _create_frontend(self, target_dir: Path, context: Dict[str, Any]):
        frontend_dir = target_dir / "frontend"
        frontend_dir.mkdir(exist_ok=True)

        src_dir = frontend_dir / "src"
        src_dir.mkdir(exist_ok=True)

        components_dir = src_dir / "components"
        components_dir.mkdir(exist_ok=True)

        composables_dir = src_dir / "composables"
        composables_dir.mkdir(exist_ok=True)

        self._render_template("frontend/package.json.j2", frontend_dir / "package.json", context)
        self._render_template(
            "frontend/vite.config.js.j2", frontend_dir / "vite.config.js", context
        )
        self._render_template("frontend/index.html.j2", frontend_dir / "index.html", context)

        public_dir = frontend_dir / "public"
        public_dir.mkdir(exist_ok=True)
        self._copy_app_icon(public_dir / "app-icon.png", context)

        self._render_template("frontend/src/main.js.j2", src_dir / "main.js", context)
        self._render_template("frontend/src/App.vue.j2", src_dir / "App.vue", context)
        self._render_template("frontend/src/style.css.j2", src_dir / "style.css", context)

        # csv-test 项目没有首页（看板即首页），DashboardHome 不生成
        if not context["enable_csv_test"]:
            self._render_template(
                "frontend/src/components/DashboardHome.vue.j2",
                components_dir / "DashboardHome.vue",
                context,
            )
        self._render_template(
            "frontend/src/components/ThemeToggle.vue.j2",
            components_dir / "ThemeToggle.vue",
            context,
        )
        self._render_template(
            "frontend/src/components/RefreshButton.vue.j2",
            components_dir / "RefreshButton.vue",
            context,
        )
        self._render_template(
            "frontend/src/components/GitVersionBadge.vue.j2",
            components_dir / "GitVersionBadge.vue",
            context,
        )
        if context["enable_terminal"]:
            self._render_template(
                "frontend/src/components/TerminalView.vue.j2",
                components_dir / "TerminalView.vue",
                context,
            )
            self._render_template(
                "frontend/src/components/TerminalPanel.vue.j2",
                components_dir / "TerminalPanel.vue",
                context,
            )
            self._render_template(
                "frontend/src/composables/useTerminalSessions.js.j2",
                composables_dir / "useTerminalSessions.js",
                context,
            )
        # 通用设置页是标配（yaml 驱动 + schema 增强），密钥管理也集成在内
        self._render_template(
            "frontend/src/components/SettingsView.vue.j2",
            components_dir / "SettingsView.vue",
            context,
        )
        if context["enable_logs"]:
            self._render_template(
                "frontend/src/components/LogViewer.vue.j2",
                components_dir / "LogViewer.vue",
                context,
            )
        # 提交记录弹窗是标配；自动更新面板才随 enable_update 条件生成。
        version_dir = components_dir / "version"
        version_dir.mkdir(exist_ok=True)
        self._render_template(
            "frontend/src/components/version/CommitHistoryPanel.vue.j2",
            version_dir / "CommitHistoryPanel.vue",
            context,
        )
        if context["enable_update"]:
            self._render_template(
                "frontend/src/components/version/UpdatePanel.vue.j2",
                version_dir / "UpdatePanel.vue",
                context,
            )
            self._render_template(
                "frontend/src/composables/useUpdate.js.j2",
                composables_dir / "useUpdate.js",
                context,
            )
        if context["enable_feishu_auth"]:
            self._render_template(
                "frontend/src/composables/useAuth.js.j2",
                composables_dir / "useAuth.js",
                context,
            )
        if context["enable_csv_test"]:
            # CSV 测试引擎前端：产测主页 + 编辑器/表格/日志/人工确认/历史报告
            factory_components_dir = components_dir / "factory_test"
            factory_components_dir.mkdir(exist_ok=True)
            views_dir = src_dir / "views"
            views_dir.mkdir(exist_ok=True)
            services_dir = src_dir / "services"
            services_dir.mkdir(exist_ok=True)
            self._render_template(
                "frontend/src/services/factoryTestApi.js.j2",
                services_dir / "factoryTestApi.js",
                context,
            )
            self._render_template(
                "frontend/src/views/FactoryTestView.vue.j2",
                views_dir / "FactoryTestView.vue",
                context,
            )
            self._render_template(
                "frontend/src/views/DashboardView.vue.j2",
                views_dir / "DashboardView.vue",
                context,
            )
            dashboard_dir = components_dir / "dashboard"
            dashboard_dir.mkdir(exist_ok=True)
            for name in ("PassRateTrend.vue", "ItemPassRates.vue", "rate-charts.css"):
                self._render_template(
                    f"frontend/src/components/dashboard/{name}.j2", dashboard_dir / name, context
                )
            self._render_template(
                "frontend/src/composables/useTrendWindow.js.j2",
                composables_dir / "useTrendWindow.js",
                context,
            )
            for name in (
                "CsvEditor",
                "ManualConfirmBanner",
                "TestGroupTable",
                "TestLogPanel",
            ):
                self._render_template(
                    f"frontend/src/components/factory_test/{name}.vue.j2",
                    factory_components_dir / f"{name}.vue",
                    context,
                )

    def _create_electron(self, target_dir: Path, context: Dict[str, Any]):
        electron_dir = target_dir / "electron"
        electron_dir.mkdir(exist_ok=True)

        resources_dir = electron_dir / "resources"
        resources_dir.mkdir(exist_ok=True)

        self._render_template("electron/main.js.j2", electron_dir / "main.js", context)
        self._render_template("electron/preload.js.j2", electron_dir / "preload.js", context)
        self._render_template("electron/launcher.js.j2", electron_dir / "launcher.js", context)
        self._render_template("electron/prepare.js.j2", electron_dir / "prepare.js", context)
        self._render_template(
            "electron/port_diagnostics.js.j2", electron_dir / "port_diagnostics.js", context
        )
        self._render_template("electron/package.json.j2", electron_dir / "package.json", context)

        self._render_template(
            "electron/resources/postinst.py.j2",
            resources_dir / "postinst.py",
            context,
            executable=True,
        )
        self._render_template(
            "electron/resources/postrm.py.j2", resources_dir / "postrm.py", context, executable=True
        )
        self._render_template(
            "electron/resources/uninstaller.nsh.j2",
            resources_dir / "uninstaller.nsh",
            context,
        )

        self._copy_app_icon(resources_dir / "icon.png", context)
        self._copy_app_icons_set(resources_dir / "icons", context)

        # polkit 特权执行器三件套是标配：随安装包进 resources/polkit，
        # 由 postinst（root 身份）部署到系统路径，postrm 卸载时清理；
        # helper 的 install-update 分支仅 --update 项目生成
        polkit_dir = resources_dir / "polkit"
        polkit_dir.mkdir(exist_ok=True)
        self._render_template(
            "electron/resources/polkit/privileged.policy.j2",
            polkit_dir / "privileged.policy",
            context,
        )
        self._render_template(
            "electron/resources/polkit/privileged.rules.j2",
            polkit_dir / "privileged.rules",
            context,
        )
        self._render_template(
            "electron/resources/polkit/privileged-helper.sh.j2",
            polkit_dir / "privileged-helper.sh",
            context,
            executable=True,
        )

        # 无头后端 systemd 单元模板：postinst 安装时渲染成具体用户版放到位，
        # 服务器部署只需 sudo systemctl enable --now <包名>-server
        systemd_dir = resources_dir / "systemd"
        systemd_dir.mkdir(exist_ok=True)
        self._render_template(
            "electron/resources/systemd/server.service.j2",
            systemd_dir / f"{context['package_name']}-server@.service",
            context,
        )

    def _copy_app_icon(self, output_path: Path, context: Dict[str, Any]):
        icon_path = context.get("icon_path")
        if icon_path:
            icon_path = Path(icon_path).expanduser().resolve()
            if not icon_path.exists():
                raise FileNotFoundError(f"图标文件不存在: {icon_path}")
            self._resize_icon(icon_path, output_path)
            # Windows NSIS 的 package.json 引用 resources/icon.ico，必须同步生成。
            self._resize_icon(icon_path, output_path.with_suffix(".ico"), fmt="ICO")
            return

        # 兜底（正常到不了这里）：render_project 已把 icon_path 兜底为模板默认图标

    def _copy_app_icons_set(self, output_dir: Path, context: Dict[str, Any]):
        """生成 hicolor 标准尺寸图标集（Linux DEB 用）。

        package.json 的 linux.icon 指向目录时 electron-builder 按标准尺寸名匹配；
        单张 PNG 不是 hicolor 标准目录尺寸，DEB 安装后桌面图标不显示。
        """
        icon_path = context.get("icon_path")
        if not icon_path:
            return
        icon_path = Path(icon_path).expanduser().resolve()
        output_dir.mkdir(exist_ok=True)
        for size in (16, 32, 48, 64, 128, 256, 512):
            self._resize_icon(icon_path, output_dir / f"{size}x{size}.png", size=size)

    @staticmethod
    def _resize_icon(src: Path, dst: Path, size: int = 256, fmt: str = "PNG"):
        """将任意图片转换为 size x size 的 PNG/ICO 图标。

        非正方形图片居中裁剪后再缩放，避免直接 resize 导致的拉伸变形。
        """
        from PIL import Image

        with Image.open(src) as img:
            img = img.convert("RGBA")
            width, height = img.size
            side = min(width, height)
            left = (width - side) // 2
            top = (height - side) // 2
            img = img.crop((left, top, left + side, top + side))
            img = img.resize((size, size), Image.LANCZOS)
            if fmt == "ICO":
                img.save(dst, "ICO", sizes=[(size, size)])
            else:
                img.save(dst, "PNG")

    def _create_configs(self, target_dir: Path, context: Dict[str, Any]):
        configs_dir = target_dir / "configs"
        configs_dir.mkdir(exist_ok=True)

        self._render_template(
            "configs/global_config.yaml.j2", configs_dir / "global_config.yaml", context
        )
        self._render_template(
            "configs/secrets.yaml.example.j2", configs_dir / "secrets.yaml.example", context
        )
        # 同步生成一份 secrets.yaml：dev 模式设置页立即出现密钥框，build 的
        # example 同步也不再缺文件；该文件在 .gitignore 中，不会进仓库
        shutil.copy2(configs_dir / "secrets.yaml.example", configs_dir / "secrets.yaml")
        if context["enable_update"]:
            self._render_template(
                "configs/config_changes.json.j2",
                configs_dir / "config_changes.json",
                context,
            )
        if context["enable_csv_test"]:
            self._render_template(
                "configs/test_plan.csv.j2",
                configs_dir / "test_plan.csv",
                context,
            )

    def _create_scripts(self, target_dir: Path, context: Dict[str, Any]):
        scripts_dir = target_dir / "scripts"
        scripts_dir.mkdir(exist_ok=True)
        self._render_template(
            "scripts/example.py.j2", scripts_dir / "example.py", context, executable=True
        )
        if context["enable_update"]:
            self._render_template(
                "scripts/feishu_upload.py.j2",
                scripts_dir / "feishu_upload.py",
                context,
                executable=True,
            )

    def _create_version(self, target_dir: Path, context: Dict[str, Any]):
        version_dir = target_dir / "version"
        version_dir.mkdir(exist_ok=True)

        hooks_dir = version_dir / "hooks"
        hooks_dir.mkdir(exist_ok=True)

        scripts_dir = version_dir / "scripts"
        scripts_dir.mkdir(exist_ok=True)
        self._render_template(
            "version/hooks/pre-commit.py.j2", hooks_dir / "pre-commit.py", context, executable=True
        )
        self._render_template(
            "version/scripts/install_hooks.py.j2",
            scripts_dir / "install_hooks.py",
            context,
            executable=True,
        )

        self._render_template(
            "version/scripts/version_manager.py.j2",
            scripts_dir / "version_manager.py",
            context,
            executable=True,
        )
        self._render_template(
            "version/scripts/gui_version_manager.py.j2",
            scripts_dir / "gui_version_manager.py",
            context,
            executable=True,
        )
        self._render_template(
            "version/scripts/web_version_manager.py.j2",
            scripts_dir / "web_version_manager.py",
            context,
            executable=True,
        )

    def _create_root_files(self, target_dir: Path, context: Dict[str, Any]):
        self._render_template("root/pyproject.toml.j2", target_dir / "pyproject.toml", context)
        self._render_template("root/dev.py.j2", target_dir / "dev.py", context, executable=True)
        self._render_template("root/build.py.j2", target_dir / "build.py", context, executable=True)
        self._render_template("root/README.md.j2", target_dir / "README.md", context)
        self._render_template("root/LICENSE.j2", target_dir / "LICENSE", context)
        self._render_template("root/.gitignore.j2", target_dir / ".gitignore", context)
        # AGENTS.md：AI 编码助手项目级约定（opencode / Claude Code / Cursor 等会自动读取）
        self._render_template("root/AGENTS.md.j2", target_dir / "AGENTS.md", context)

        # docs/：随模板分发的说明文档。.md 原样拷贝；.md.j2 渲染变量后去掉后缀输出
        # （含包名/端口等服务名命令的文档必须按项目渲染，如 服务器部署说明.md）。
        # 打包路径/版本管理/polkit/服务器部署说明面向全部项目；功能文档按开关分发。
        docs_src = Path(__file__).resolve().parent.parent / "templates" / "root" / "docs"
        if docs_src.exists():
            gated_docs = {
                "自动更新说明.md": "enable_update",
                "csv测试引擎说明.md": "enable_csv_test",
                "飞书登录说明.md": "enable_feishu_auth",
                "飞书通知说明.md": "enable_feishu_notify",
                "飞书多维表格说明.md": "enable_feishu_bitable",
            }
            docs_dst = target_dir / "docs"
            docs_dst.mkdir(exist_ok=True)
            for item in docs_src.iterdir():
                base_name = item.name[:-3] if item.name.endswith(".j2") else item.name
                gate = gated_docs.get(base_name)
                if gate and not context[gate]:
                    continue
                dest = docs_dst / base_name
                if item.is_dir():
                    shutil.copytree(item, dest, dirs_exist_ok=True)
                elif item.name.endswith(".j2"):
                    self._render_template(f"root/docs/{item.name}", dest, context)
                else:
                    shutil.copy2(item, dest)

        (target_dir / "datas" / "logs").mkdir(parents=True, exist_ok=True)
        (target_dir / "datas" / "pids").mkdir(parents=True, exist_ok=True)
        (target_dir / "datas" / "reports").mkdir(parents=True, exist_ok=True)

    def _render_template(
        self,
        template_name: str,
        output_path: Path,
        context: Dict[str, Any],
        executable: bool = False,
    ):
        template = self.env.get_template(template_name)
        content = template.render(**context)
        # 带 shebang 的脚本必须是 LF 换行，CRLF 会让 Linux 的 execve 找不到解释器。
        with output_path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        if executable:
            self._make_executable(output_path)

    @staticmethod
    def _make_executable(path: Path):
        """给脚本加可执行位，使其能以 ./script.py 直接运行；Windows 无此概念，靠文件关联。"""
        if os.name == "nt":
            return
        path.chmod(path.stat().st_mode | 0o111)

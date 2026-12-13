"""基础指令模块 — 内置的 help、ping 等命令。"""

from src.context import AppContext
from src.router import CommandHandler, RouteRegistry
from src.utils.logger import get_logger

logger = get_logger("module.base")

_bot = None


def set_bot(bot) -> None:
    global _bot
    _bot = bot


# ── 模块显示配置 ─────────────────────────────────

_MODULE_EMOJIS = {
    "base": "⚙️",
    "成绩查询": "📊",
    "第二课堂": "📡",
    "场馆运动": "🏟️",
    "选课辅助": "📚",
}

_MODULE_ORDER = [
    "base",
    "成绩查询",
    "第二课堂",
    "场馆运动",
    "选课辅助",
]


def _parse_sub_commands(usage: str, mother_cmd: str = "") -> tuple[list[tuple[str, str, list[str]]], str, list[str], str]:
    """将 get_usage() 的多行文本解析为 (子命令列表, header_params, 游离注释, header_desc)。

    返回值:
    - [(子命令, 说明, [注释]), ...]
    - header_params — 母命令后的参数文本（如 "[用户名] [密码]"）
    - orphan_notes — 不属于子命令的注释（如示例行）
    - header_desc — 纯说明（如 /ping - 连通性测试 中的 "连通性测试"）
    """
    result: list[tuple[str, str, list[str]]] = []
    header_params = ""
    header_desc = ""
    orphan_notes: list[str] = []

    for raw in usage.split("\n"):
        line = raw.strip()
        if not line:
            continue

        # 跳过配置说明行
        if "🔔" in line or "后台自动" in line or "config.yaml" in line or "不输入学号密码则使用" in line:
            continue

        if line.startswith("/"):
            # 检查是否以母命令开头
            is_header_line = False
            if mother_cmd and mother_cmd.startswith("/") and line.startswith(mother_cmd):
                rest = line[len(mother_cmd):].strip()
                if rest:
                    if rest[0].islower():
                        # 母命令 + 小写字母 → 子命令（如 /course_report start）
                        is_header_line = False
                    elif rest.startswith("-") or rest.startswith("—"):
                        # 母命令 + 说明 → header 纯说明（如 /ping - 连通性测试）
                        header_desc = rest.lstrip("-— ").strip()
                        is_header_line = True
                    else:
                        # 母命令 + 参数（如 /get_grade [用户名] [密码]）
                        sep = " — " if " — " in rest else (" - " if " - " in rest else None)
                        if sep:
                            cmd_part = rest[:rest.find(sep)].strip()
                            if cmd_part:
                                header_params = cmd_part
                            header_desc = rest[rest.find(sep) + len(sep):].strip()
                        else:
                            header_params = rest
                        is_header_line = True
                else:
                    # 纯母命令无任何后缀
                    is_header_line = True

                if is_header_line:
                    continue

            # 普通子命令
            idx = line.find(" — ") if " — " in line else line.find(" - ")
            if idx != -1:
                cmd_line = line[:idx].strip()
                desc = line[idx + 3:].strip()
                if cmd_line:
                    result.append((cmd_line, desc, []))
            else:
                result.append((line, "", []))
        else:
            # 注释：追加到上一个子命令，如果没有子命令则作为游离注释
            if result:
                prev = result[-1]
                result[-1] = (prev[0], prev[1], prev[2] + [line])
            else:
                orphan_notes.append(line)

    return result, header_params, orphan_notes, header_desc


def _build_help_card(registry: RouteRegistry, simple: bool = True) -> dict:
    """构建帮助卡片（collapsible_panel 折叠布局）。

    simple=True:  精简版 — 只显示主要命令，用 get_usage_simple()，跳过 low_level
    simple=False: 详细版 — 显示全部命令和子命令
    """
    by_module = registry.get_commands_by_module()

    sorted_modules = sorted(
        by_module.keys(),
        key=lambda m: _MODULE_ORDER.index(m) if m in _MODULE_ORDER else 999,
    )

    if simple:
        intro = "发送 `/help all` 查看完整指令列表"
    else:
        intro = "发送 `/help` 查看精简指令列表"

    elements: list[dict] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"发送 `/ping` 检查连接。\n{intro}",
            },
        },
    ]

    for module_name in sorted_modules:
        entries = by_module[module_name]
        emoji = _MODULE_EMOJIS.get(module_name, "📦")

        # 过滤：精简版跳过 low_level handler
        if simple:
            entries = [e for e in entries if not e.handler.is_low_level]
            if not entries:
                continue

        # 模块头（灰色背景行，始终可见）
        elements.append({"tag": "hr"})
        elements.append({
            "tag": "column_set",
            "flex_mode": "none",
            "background_style": "grey",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "vertical_align": "center",
                    "elements": [
                        {
                            "tag": "div",
                            "text": {
                                "tag": "lark_md",
                                "content": f"**{emoji} {module_name}**",
                            },
                        }
                    ],
                }
            ],
        })

        shown = set()
        for entry in entries:
            if simple:
                usage = entry.handler.get_usage_simple() or entry.handler.get_usage() or f"/{entry.short_cmd}"
            else:
                usage = entry.handler.get_usage() or f"/{entry.short_cmd}"
            if usage in shown:
                continue
            shown.add(usage)

            # 母命令名（如 /sport, /course_report）
            mother_cmd = f"/{entry.short_cmd}"

            # 解析 get_usage() 成子命令组
            sub_commands, header_params, orphan_notes, header_desc = _parse_sub_commands(usage, mother_cmd)
            if not sub_commands and not header_params and not orphan_notes and not header_desc:
                continue

            # header: /命令 [参数]
            header_text = mother_cmd
            if header_params:
                header_text += f" {header_params}"

            desc = header_desc  # 从 _parse_sub_commands 获取的说明

            if not sub_commands and not orphan_notes:
                # 纯单行命令（如 /ping），用 column_set 显示
                if desc:
                    elements.append({
                        "tag": "column_set",
                        "flex_mode": "none",
                        "columns": [
                            _cmd_column(header_text),
                            _desc_column(desc),
                        ],
                    })
                else:
                    elements.append({
                        "tag": "column_set",
                        "flex_mode": "none",
                        "columns": [
                            _single_column(header_text),
                        ],
                    })
            elif not sub_commands and orphan_notes:
                # 单命令但有游离注释（如 /course_fit 带示例）→ 折叠
                detail_elements = []
                for n in orphan_notes:
                    detail_elements.append({
                        "tag": "column_set",
                        "flex_mode": "none",
                        "columns": [
                            _single_column(f"　📎 {n}"),
                        ],
                    })
                elements.append({
                    "tag": "collapsible_panel",
                    "expanded": False,
                    "background_color": "grey",
                    "header": {
                        "title": {"tag": "plain_text", "content": header_text},
                    },
                    "elements": detail_elements,
                })
            elif (
                len(sub_commands) == 1
                and not sub_commands[0][2]
                and not header_desc
                and not header_params
            ):
                # 只有一行子命令且无注释、也没有母命令说明 → 直接显示为 column_set
                # （有 header_desc 时不能走这里，否则 /help 的标题会被丢掉）
                cmd_line, desc, _ = sub_commands[0]
                if desc:
                    elements.append({
                        "tag": "column_set",
                        "flex_mode": "none",
                        "columns": [
                            _cmd_column(cmd_line),
                            _desc_column(desc),
                        ],
                    })
                else:
                    elements.append({
                        "tag": "column_set",
                        "flex_mode": "none",
                        "columns": [
                            _single_column(cmd_line),
                        ],
                    })
            else:
                # 多行 → collapsible_panel
                detail_elements = []
                for cmd_line, sub_desc, notes in sub_commands:
                    # 子命令行
                    if sub_desc:
                        detail_elements.append({
                            "tag": "column_set",
                            "flex_mode": "none",
                            "columns": [
                                _cmd_column(cmd_line),
                                _desc_column(sub_desc),
                            ],
                        })
                    else:
                        detail_elements.append({
                            "tag": "column_set",
                            "flex_mode": "none",
                            "columns": [
                                _single_column(cmd_line),
                            ],
                        })

                    # 子命令的注释（折叠在该子命令下）
                    if notes:
                        note_elements = []
                        for n in notes:
                            note_elements.append({
                                "tag": "column_set",
                                "flex_mode": "none",
                                "columns": [
                                    _single_column(f"　📎 {n}"),
                                ],
                            })
                        detail_elements.append({
                            "tag": "collapsible_panel",
                            "expanded": False,
                            "background_color": "grey",
                            "header": {
                                "title": {"tag": "plain_text", "content": f"📎 {cmd_line}"},
                            },
                            "elements": note_elements,
                        })

                panel_title = f"{header_text} — {desc}" if desc else header_text
                elements.append({
                    "tag": "collapsible_panel",
                    "expanded": False,
                    "background_color": "grey",
                    "header": {
                        "title": {"tag": "plain_text", "content": panel_title},
                    },
                    "elements": detail_elements,
                })

    elements.append({
        "tag": "note",
        "elements": [{"tag": "plain_text", "content": "💡 命令冲突时请用「/模块名:命令」格式"}],
    })
    elements.append({
        "tag": "note",
        "elements": [{"tag": "plain_text", "content": "💡 可用空格代替下划线，如 /course_search 等价于 /course search"}],
    })

    title = "📖 USTC_bot 使用指南（精简）" if simple else "📖 USTC_bot 使用指南（完整）"
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": title}, "template": "blue"},
        "elements": elements,
    }


# ── 辅助函数 ──

def _cmd_column(text: str) -> dict:
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 2,
        "vertical_align": "center",
        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": text}}],
    }

def _desc_column(text: str) -> dict:
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 3,
        "vertical_align": "center",
        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": text}}],
    }

def _single_column(text: str) -> dict:
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "center",
        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": text}}],
    }


class HelpHandler(CommandHandler):
    def __init__(self, registry: RouteRegistry | None = None):
        self._registry = registry

    async def handle(self, args: list[str]) -> str:
        if not self._registry:
            return "帮助系统未就绪"

        simple = True
        if args and args[0] in ("all", "全部", "详细", "完整"):
            simple = False

        if _bot:
            card = _build_help_card(self._registry, simple=simple)
            await _bot.send_card(card)
            return ""
        else:
            return self._text_help(simple)

    def _text_help(self, simple: bool = True) -> str:
        lines = ["USTC_bot 可用指令：", ""]
        by_module = self._registry.get_commands_by_module()
        for module_name, entries in by_module.items():
            if simple:
                entries = [e for e in entries if not e.handler.is_low_level]
                if not entries:
                    continue
            lines.append(f"【{module_name}】")
            shown = set()
            for entry in entries:
                usage = (entry.handler.get_usage_simple() if simple else entry.handler.get_usage()) or f"/{entry.short_cmd}"
                if usage not in shown:
                    shown.add(usage)
                    for uline in usage.split("\n"):
                        lines.append(f"  {uline}")
            lines.append("")
        lines.append("发送 /ping 检查连接。")
        lines.append("💡 可用空格代替下划线，如 /course_search 等价于 /course search")
        if simple:
            lines.append("💡 发送 `/help all` 查看完整指令列表")
        return "\n".join(lines)

    def get_usage(self) -> str:
        return "/help - 显示此帮助\n/help all - 显示完整帮助"


class PingHandler(CommandHandler):
    async def handle(self, args: list[str]) -> str:
        return "pong! 🏓"

    def get_usage(self) -> str:
        return "/ping - 连通性测试"


class AccountHandler(CommandHandler):
    """列出 config.yaml 中配置的账号（只显示学号，不显示密码）。"""

    async def handle(self, args: list[str]) -> str:
        from src.accounts import accounts_text

        return accounts_text()

    def get_usage(self) -> str:
        return "/account - 查看已配置账号（默认账号带 *，不显示密码）"


class HealthHandler(CommandHandler):
    """运行状态自检：后台任务是否还活着、各模块状态、存储占用。

    回答的是「为什么最近没推送」这类问题 —— 以前只能靠翻日志猜。
    """

    def __init__(self, ctx: AppContext):
        self._ctx = ctx

    async def handle(self, args: list[str]) -> str:
        from src.health import health

        connected = None
        if self._ctx.bot is not None:
            try:
                connected = bool(self._ctx.bot.is_connected())
            except Exception:  # noqa: BLE001 — 连接状态取不到不影响报告
                connected = None

        return health.build_report(
            project_root=self._ctx.project_root,
            bot_connected=connected,
        )

    def get_usage(self) -> str:
        return "/health - 运行状态自检（后台任务/模块状态/存储）"


def register(ctx: AppContext) -> None:
    registry = ctx.registry
    registry.register("help", HelpHandler(registry), module_name="base")
    registry.register("health", HealthHandler(ctx), module_name="base")
    registry.register("ping", PingHandler(), module_name="base")
    registry.register("account", AccountHandler(), module_name="base")
    logger.info("基础指令模块已注册")

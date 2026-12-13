"""消息路由与命令处理器基类。"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from src.utils.logger import get_logger

logger = get_logger("router")


class CommandHandler(ABC):
    """模块命令处理器的基类。"""

    @abstractmethod
    async def handle(self, args: list[str]) -> str:
        ...

    def get_usage(self) -> str:
        """详细用法说明（显示在 /help all 中）。"""
        return ""

    def get_usage_simple(self) -> str:
        """精简用法说明（显示在 /help 中）。默认回退到 get_usage()。"""
        return self.get_usage()

    @property
    def is_low_level(self) -> bool:
        """是否为核心功能（否则被卡片回调替代），True 则仅在 /help all 中显示。"""
        return False

    def check_dependencies(self) -> bool:
        return True


@dataclass
class CommandEntry:
    """注册表中一条命令的完整信息。"""
    handler: CommandHandler
    module_name: str
    short_cmd: str  # 短命令（如 ping）
    has_conflict: bool = False


class RouteRegistry:
    """命令注册表 — 支持模块命名空间和冲突检测。"""

    def __init__(self):
        self._entries: dict[str, CommandEntry] = {}  # short_cmd / module:cmd → entry
        self._modules: dict[str, dict[str, CommandEntry]] = {}  # module → {cmd → entry}

    def register(
        self,
        command: str,
        handler: CommandHandler,
        module_name: str = "core",
        aliases: tuple[str, ...] | list[str] = (),
    ) -> None:
        """注册一个命令，自动注册命名空间版本 module:command，并检测冲突。

        aliases 是该命令的别名（如 help 的「帮助」「?」「？」）。别名共享同一个
        CommandEntry：仍可正常触发，但帮助里只显示一次，且标题固定用 command，
        避免按字典序把「?」当成母命令。
        """
        normalized = command.strip().lower()
        ns_cmd = f"{module_name}:{normalized}"

        # 始终注册命名空间版本（不会冲突）
        entry = CommandEntry(handler=handler, module_name=module_name, short_cmd=normalized)
        self._entries[ns_cmd] = entry

        # 记录到模块索引
        self._modules.setdefault(module_name, {})[normalized] = entry

        # 短命令注册 — 检测冲突
        if normalized in self._entries:
            self._register_conflict(normalized, entry, ns_cmd)
        else:
            self._entries[normalized] = entry

        for alias in aliases:
            alias_norm = alias.strip().lower()
            if not alias_norm or alias_norm == normalized:
                continue
            self._entries[f"{module_name}:{alias_norm}"] = entry
            self._modules.setdefault(module_name, {})[alias_norm] = entry
            if alias_norm in self._entries:
                self._register_conflict(alias_norm, entry, f"{module_name}:{alias_norm}")
            else:
                self._entries[alias_norm] = entry

    def _register_conflict(
        self, name: str, entry: CommandEntry, ns_cmd: str
    ) -> None:
        """短命令已被占用时标记冲突（同一个 entry 的别名不重复登记）。"""
        existing = self._entries[name]
        if existing is entry:
            return
        if existing.module_name != entry.module_name:
            entry.has_conflict = True
            existing.has_conflict = True
            for e in self._entries.values():
                if e.short_cmd == name:
                    e.has_conflict = True
            logger.warning(
                f"命令 '{name}' 冲突: "
                f"[{existing.module_name}] 和 [{entry.module_name}] 都注册了此命令。"
                f"请使用 /{ns_cmd} 来明确调用"
            )

    def get_handler(self, raw_input: str) -> CommandHandler | None:
        """根据用户输入查找处理器。支持短命令和 module:命令 两种格式。"""
        entry = self._entries.get(raw_input.strip().lower())
        return entry.handler if entry else None

    def list_commands(self) -> list[str]:
        """返回所有可用的短命令列表。"""
        seen: set[str] = set()
        result = []
        for cmd, entry in sorted(self._entries.items()):
            # 只返回短命令（不含 :）
            if ":" not in cmd and cmd not in seen:
                result.append(cmd)
                seen.add(cmd)
        return result

    def get_module_names(self) -> list[str]:
        """已注册的模块名列表。"""
        return sorted(self._modules.keys())

    def get_commands_by_module(self) -> dict[str, list[CommandEntry]]:
        """按模块分组返回命令条目。"""
        result: dict[str, list[CommandEntry]] = {}
        seen_pairs: set[tuple[str, str]] = set()
        for cmd, entry in sorted(self._entries.items()):
            if ":" in cmd:
                continue  # 只处理短命令
            pair = (entry.module_name, entry.short_cmd)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            result.setdefault(entry.module_name, []).append(entry)
        return result

    def command_count(self) -> int:
        """返回去重后的短命令数。"""
        return len(self.list_commands())


class Router:
    """消息路由器 — 解析文本指令，分发给对应模块的 Handler。"""

    def __init__(self):
        self.registry = RouteRegistry()

    async def route(self, text: str) -> str:
        parts = text.strip().split()
        if not parts:
            return "请输入指令"

        raw_cmd = parts[0].lower().lstrip("/")
        args = parts[1:]

        # 先试原始命令
        handler = self.registry.get_handler(raw_cmd)

        # 没找到且还有第二个词 → 拼成下划线再试
        # 例如 /grade monitor → 查 grade_monitor
        if handler is None and len(parts) >= 2:
            combined = f"{raw_cmd}_{parts[1].lower()}"
            handler = self.registry.get_handler(combined)
            if handler:
                args = parts[2:]

        if handler is None:
            return self._unknown_command(raw_cmd)

        if not handler.check_dependencies():
            return f"服务未就绪，请稍后再试"

        try:
            return await handler.handle(args)
        except Exception as e:
            logger.error(f"命令 /{raw_cmd} 执行失败: {e}", exc_info=True)
            return f"执行失败: {e}"

    def _unknown_command(self, cmd: str) -> str:
        commands = self.registry.list_commands()
        if not commands:
            return f"未知指令: /{cmd}，当前未注册任何模块"

        suggestions = [c for c in commands if cmd in c or c in cmd]
        if suggestions:
            tip = "、".join(f"/{s}" for s in suggestions[:5])
            return f"未知指令: /{cmd}\n你是否想找: {tip}"

        return f"未知指令: /{cmd}\n可用指令: {', '.join(f'/{c}' for c in commands[:20])}"

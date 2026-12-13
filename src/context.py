"""Application Context — 显式依赖注入容器。

替代模块级全局变量（_bot, _auth 等）模式。
每个模块通过 register(ctx) 接收 AppContext。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Coroutine, Optional

if TYPE_CHECKING:
    from src.auth import AuthService
    from src.bot.client import BotClient
    from src.config.settings import Settings
    from src.router import RouteRegistry
    from src.scheduler import SchedulerService


@dataclass
class AppContext:
    """应用上下文 — 持有所有运行时依赖。"""

    settings: Optional["Settings"] = None
    auth: Optional["AuthService"] = None
    bot: Optional["BotClient"] = None
    scheduler: Optional["SchedulerService"] = None
    registry: Optional["RouteRegistry"] = None

    # 卡片交互处理器注册表: action_name -> handler_fn
    # handler_fn 签名: (action_value, open_message_id, operator_open_id) -> dict
    card_action_handlers: dict[str, Callable[[dict, str, str], Any]] = field(default_factory=dict)

    # 项目根目录
    project_root: Optional[Path] = None

    def register_card_handler(
        self,
        action: str,
        handler: Callable[[dict, str, str], Any],
    ) -> None:
        self.card_action_handlers[action] = handler

    def register_card_handlers(
        self,
        actions: list[str],
        handler: Callable[[dict, str, str], Any],
    ) -> None:
        for action in actions:
            self.card_action_handlers[action] = handler

    @property
    def auth_service(self) -> "AuthService":
        if self.auth is None:
            raise RuntimeError("AuthService 未就绪")
        return self.auth

    @property
    def bot_client(self) -> "BotClient":
        if self.bot is None:
            raise RuntimeError("BotClient 未就绪")
        return self.bot


# 模块级全局单例（过渡用，后续逐步移除）
_ctx: Optional[AppContext] = None


def init_context(ctx: AppContext) -> None:
    global _ctx
    _ctx = ctx


def get_context() -> AppContext:
    if _ctx is None:
        raise RuntimeError("AppContext 未初始化")
    return _ctx

"""会话门面 — 平行双登录后端的分派层。

两条登录路线地位相同：

  路线① 缓存 token 会话（`src/auth.AuthService`）：
      默认账号的 CAS/TGC 会话。

  路线② 账号密码登录（`src/credential_auth` 包）：
      CAS 账密登录 + TGC 票据缓存 + 分类重试。
      如果未安装该包，门面捕获 ImportError 自动降级为
      DisabledBackend，带参请求收到优雅提示，路线①功能零影响。

调用方不 import credential_auth 包本身，只依赖本模块的类型与门面：
  - SessionContext / SessionAuthError / FeatureNotAvailable 均定义在本模块，
    精简安装删除 credential_auth 后这些类型依然存在。
  - credential_auth 内部反向依赖本模块的错误类型，形成单向依赖：
    modules → src.sessions → src.auth / src.credential_auth → src.sessions
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

from src.utils.logger import get_logger

if TYPE_CHECKING:
    from src.auth import AuthService

logger = get_logger("sessions")

# 带参请求在精简安装（无 credential_auth 包）收到的提示文案
CREDENTIAL_DISABLED_MESSAGE = "本版本不支持账号密码登录，请使用已配置的默认会话"

# 账密登录默认重试参数（20 次 × 3s，约 1 分钟窗口）
DEFAULT_LOGIN_MAX_ATTEMPTS = 20
DEFAULT_LOGIN_RETRY_DELAY = 3.0


class FeatureNotAvailable(RuntimeError):
    """账密登录能力不可用（精简安装未打包 src/credential_auth 或配置关闭）。"""


class SessionAuthError(RuntimeError):
    """会话认证失败，携带稳定错误分类。

    category 取值：
      antibot_params / invalid_credentials / cas_network /
      eams_sso / eams_session / unknown
    """

    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category


@dataclass
class SessionContext:
    """一次会话获取的结果：仅含异步上下文管理器。"""

    cm: Any


class _DisabledBackend:
    """精简安装降级后端：所有账密入口统一抛 FeatureNotAvailable。"""

    async def create_eams_session(self, *args, **kwargs):
        raise FeatureNotAvailable(CREDENTIAL_DISABLED_MESSAGE)

    async def get_ticket(self, *args, **kwargs):
        raise FeatureNotAvailable(CREDENTIAL_DISABLED_MESSAGE)


class SessionFacade:
    """按"有无账号密码参数"分派到两条登录路线。

    用法：
        facade = SessionFacade(auth)      # auth 为路线①后端
        sctx = await facade.eams_session()                  # 路线①
        sctx = await facade.eams_session(
            username="PB25...", password="...",             # 路线②
            status_callback=send_text)
        async with sctx.cm as eams:
            ...
        ticket = await facade.get_ticket_by_credentials(    # 路线②换票
            username, password, "https://.../caslogin")
    """

    def __init__(self, auth: Optional["AuthService"] = None):
        self._auth = auth
        self._pwd_backend = None  # 路线②后端，延迟加载

    def attach_auth(self, auth: "AuthService") -> None:
        """绑定路线①后端（main.py 在 AuthService 创建后调用）。"""
        self._auth = auth

    # ── 路线②后端加载与降级 ──────────────────────────
    # 本项目默认提供 src/credential_auth；如果不可用，
    # 门面捕获 ImportError 自动降级，无需任何配置开关。

    def _credential_backend(self):
        if self._pwd_backend is None:
            try:
                from src.credential_auth import CredentialAuthBackend
                self._pwd_backend = CredentialAuthBackend()
                logger.debug("账号密码登录后端已加载")
            except ImportError:
                logger.info(
                    "未打包账号密码登录后端（src/credential_auth），"
                    "带参请求将提示不可用"
                )
                self._pwd_backend = _DisabledBackend()
        return self._pwd_backend

    # ── EAMS 会话 ──────────────────────────────────

    async def eams_session(
        self,
        *,
        username: Optional[str] = None,
        password: Optional[str] = None,
        status_callback: Optional[Callable[[str], Awaitable[None]]] = None,
        max_attempts: int = DEFAULT_LOGIN_MAX_ATTEMPTS,
        retry_delay: float = DEFAULT_LOGIN_RETRY_DELAY,
    ) -> SessionContext:
        """获取 EAMS 会话上下文。

        无 username → 路线①（缓存 token 会话）。
        有 username → 路线②账密登录（成功后在会话语义内完成，
        无 cookie 文件导出；需要复用请直接注入用户名与密码，
        凭据只在内存中随进程生命周期存在）。
        """
        if username is None:
            if self._auth is None:
                raise RuntimeError("SessionFacade 未初始化：缺少 AuthService")
            return SessionContext(cm=await self._auth.create_eams())

        backend = self._credential_backend()
        handle = await backend.create_eams_session(
            username, password, status_callback,
            max_attempts=max_attempts, retry_delay=retry_delay,
        )
        return SessionContext(cm=handle)

    # ── CAS 换票（路线②）───────────────────────────

    async def get_ticket_by_credentials(
        self,
        username: str,
        password: str,
        service: str,
        *,
        status_callback: Optional[Callable[[str], Awaitable[None]]] = None,
        max_attempts: int = 3,
        retry_delay: float = 5.0,
    ) -> str:
        """账密登录并换取 service 的 ST ticket（场馆等服务使用）。

        默认重试 3 次 × 5s（原 venue 语义；grade 的 EAMS 路径用 20 × 3s）。
        """
        backend = self._credential_backend()
        return await backend.get_ticket(
            username, password, service,
            status_callback=status_callback,
            max_attempts=max_attempts, retry_delay=retry_delay,
        )


# 模块级全局单例；main.py 初始化时 attach_auth
_facade: Optional[SessionFacade] = None


def init_facade(auth: "AuthService") -> SessionFacade:
    """初始化全局门面并绑定路线①后端。"""
    global _facade
    _facade = SessionFacade(auth)
    return _facade


def get_facade() -> SessionFacade:
    """获取全局门面；未初始化时惰性创建（auth 可稍后 attach）。"""
    global _facade
    if _facade is None:
        _facade = SessionFacade()
    return _facade

"""账号密码登录后端（发布版可整体删除本包）。

与 `src/auth.AuthService`（缓存 token 会话路线）地位平行：
  - CAS 账密登录 + TGC 票据缓存（约 1 天存活，命中则跳过登录页）；
  - 按 username 分锁，不同账号互不排队；
  - 错误分类 + 差异化重试（antibot_params / eams_sso 概率可恢复；
    invalid_credentials 立即拒绝）；
  - 脱敏日志（账号掩码，不记录密码/票据/token/cookie 明文）。

依赖关系：本包依赖 `src.sessions` 的错误类型（SessionAuthError），
不反向依赖任何 modules。发布版删除本包后，src/sessions.py 的门面
自动降级，调用方收到 FeatureNotAvailable 提示。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional

import httpx
from pyustc import CASClient

from src.sessions import SessionAuthError
from src.utils.logger import get_logger

logger = get_logger("credential_auth")

project_root = Path(__file__).resolve().parent.parent.parent

# TGC 票据缓存目录（按 username 隔离，约 1 天存活）
_TOKEN_DIR = project_root / "config" / "cas_tokens"

# 默认重试参数：20 次 × 3s（总窗口约 1 分钟）
DEFAULT_MAX_ATTEMPTS = 20
DEFAULT_RETRY_DELAY = 3.0

# 概率可恢复、允许重试的错误类别
_RETRIABLE_CATEGORIES = ("antibot_params", "eams_sso")

StatusCallback = Callable[[str], Awaitable[None]]


def _mask_account(account: str) -> str:
    if len(account) <= 4:
        return "****"
    return f"{account[:4]}****{account[-3:]}"


def _classify_login_error(error: Exception) -> str:
    """把登录链异常归类为稳定类别，保证鉴权错误可区分。"""
    message = str(error)
    if "Failed to get login parameters" in message:
        return "antibot_params"
    if any(
        marker in message.lower()
        for marker in ("login failed", "login-error-msg", "密码", "用户名", "认证信息")
    ):
        return "invalid_credentials"
    if isinstance(error, (TimeoutError, OSError, httpx.RequestError)):
        return "cas_network"
    # 概率可恢复的失败：重开一次 CAS/EAMS 会话可能就成。
    #   - eams_sso：ISG 网关内联换票有概率卡在中转页；
    #   - 2FA 风控：纯 Python 登录有概率被弹动态口令，换一次会话可能就不弹。
    if any(
        marker in message
        for marker in (
            "Failed to login", "Failed to get student id", "Failed to get course table",
            "Failed to get ticket",
        )
    ):
        return "eams_sso"
    return "unknown"


async def _notify(callback: Optional[StatusCallback], message: str) -> None:
    if callback is not None:
        try:
            await callback(message)
        except Exception:
            logger.debug("账密登录状态通知失败", exc_info=True)


class CredentialAuthBackend:
    """账密登录后端 — 提供登录策略原语与下游会话构建。

    核心方法 login_with_retry 接受 build_session 回调（如"CAS → EAMS"、
    "CAS → ST ticket"），在锁内完成：
      TGC 票据复用 → 账密登录 → 分类重试 → 成功缓存票据。
    复用/登录成功后返回 (cas, session)，cas 生命周期由调用方负责关闭
    （通过 close_cas）。
    """

    def __init__(self, token_dir: Optional[Path] = None):
        self._token_dir = token_dir or _TOKEN_DIR
        self._locks: dict[str, asyncio.Lock] = {}

    # ── 锁与票据缓存 ──────────────────────────────

    def _lock_for(self, username: str) -> asyncio.Lock:
        """按 username 分锁：同账号登录串行，不同账号并行。"""
        return self._locks.setdefault(username, asyncio.Lock())

    def _token_path(self, username: str) -> Path:
        safe = "".join(c if c.isalnum() else "_" for c in (username or "anon"))
        return self._token_dir / f"{safe}.json"

    def _save_token(self, cas: CASClient, username: str) -> None:
        try:
            self._token_dir.mkdir(parents=True, exist_ok=True)
            cas.save_token(str(self._token_path(username)))
            logger.info("CAS 会话票据已缓存 account=%s", _mask_account(username))
        except Exception:
            logger.debug("缓存会话票据失败", exc_info=True)

    def _remove_token(self, username: str) -> None:
        try:
            self._token_path(username).unlink(missing_ok=True)
        except OSError:
            pass

    async def close_cas(self, cas: CASClient) -> None:
        try:
            await cas.__aexit__(None, None, None)
        except Exception:
            logger.debug("关闭 CAS 会话失败", exc_info=True)

    async def _try_token_reuse(self, username: str) -> Optional[CASClient]:
        """尝试用缓存的 SOURCEID_TGC 复用会话；失败/过期返回 None。"""
        path = self._token_path(username)
        if not path.exists():
            return None
        cas = CASClient.load_token(str(path), fallback_to_pwd=False)
        try:
            await cas.__aenter__()
            logger.info("会话票据复用成功 account=%s", _mask_account(username))
            return cas
        except Exception as error:
            await self.close_cas(cas)
            self._remove_token(username)
            logger.debug("会话票据复用失败，回退账密 account=%s: %s",
                         _mask_account(username), error)
            return None

    # ── 登录主循环 ────────────────────────────────

    async def login_with_retry(
        self,
        username: str,
        password: str,
        *,
        build_session,
        status_callback: Optional[StatusCallback] = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retry_delay: float = DEFAULT_RETRY_DELAY,
    ):
        """锁内完成登录并构建下游会话。

        :param build_session: async (cas: CASClient) -> session。
            抛异常时按分类决定重试/立即失败；成功返回值随 cas 一并返回。
        :return: (cas, session)。cas 由调用方负责 close_cas。
        :raises SessionAuthError: 分类明确的认证失败。
        """
        account = _mask_account(username)
        async with self._lock_for(username):
            # 1) TGC 票据复用（约 1 天存活），命中则完全跳过登录页
            reused = await self._try_token_reuse(username)
            if reused is not None:
                try:
                    session = await build_session(reused)
                    return reused, session
                except Exception as error:
                    # 票据本身有效但下游会话建立失败 → 关掉，删票据，回退账密
                    await self.close_cas(reused)
                    self._remove_token(username)
                    logger.debug(
                        "票据复用后下游会话建立失败，回退账密 account=%s: %s",
                        account, error,
                    )

            # 2) 账密登录 + 分类重试
            started_at = time.monotonic()
            for attempt in range(1, max_attempts + 1):
                logger.info(
                    "CAS 账密登录开始 account=%s attempt=%s/%s",
                    account, attempt, max_attempts,
                )
                cas: Optional[CASClient] = None
                cas_authenticated = False
                try:
                    cas = await CASClient.login_by_pwd(username, password).__aenter__()
                    cas_authenticated = True
                    logger.info("CAS 账密登录成功 account=%s attempt=%s", account, attempt)
                    session = await build_session(cas)
                    # 成功后缓存 TGC 票据，下次同账号跳过账密登录
                    self._save_token(cas, username)
                    logger.info(
                        "账密会话建立成功 account=%s elapsed=%.1fs",
                        account, time.monotonic() - started_at,
                    )
                    return cas, session
                except Exception as error:
                    if cas is not None:
                        await self.close_cas(cas)
                    category = _classify_login_error(error)
                    if category in _RETRIABLE_CATEGORIES and attempt < max_attempts:
                        logger.warning(
                            "登录将重试 account=%s attempt=%s/%s category=%s retry_in=%ss",
                            account, attempt, max_attempts, category, retry_delay,
                        )
                        if attempt == 1:
                            await _notify(
                                status_callback,
                                "🔄 登录服务暂时不稳定，正在自动重试，请稍候...",
                            )
                        await asyncio.sleep(retry_delay)
                        continue
                    if category in _RETRIABLE_CATEGORIES:
                        logger.error(
                            "登录重试耗尽 account=%s attempts=%s category=%s elapsed=%.1fs",
                            account, attempt, category, time.monotonic() - started_at,
                        )
                        raise SessionAuthError(
                            category,
                            "CAS 登录参数暂时不可用" if category == "antibot_params"
                            else "会话建立失败，可稍后重试",
                        ) from error
                    if category == "invalid_credentials":
                        logger.warning(
                            "CAS 登录被拒绝 account=%s category=%s", account, category,
                        )
                        raise SessionAuthError(category, "CAS 拒绝账号或密码") from error
                    final = "eams_session" if cas_authenticated else category
                    logger.error(
                        "CAS/下游会话建立失败 account=%s category=%s error=%s",
                        account, final, type(error).__name__, exc_info=True,
                    )
                    raise SessionAuthError(final, "无法建立会话") from error

        raise SessionAuthError("unknown", "登录循环意外结束")

    # ── 下游会话入口（facade 调用）──────────────────

    async def create_eams_session(
        self,
        username: str,
        password: str,
        status_callback: Optional[StatusCallback] = None,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retry_delay: float = DEFAULT_RETRY_DELAY,
    ):
        """账密 → EAMS 会话句柄（单连接，生命周期由句柄上下文管理）。"""
        from .eams import create_eams_session
        return await create_eams_session(
            self, username, password, status_callback,
            max_attempts=max_attempts, retry_delay=retry_delay,
        )

    async def get_ticket(
        self,
        username: str,
        password: str,
        service: str,
        *,
        status_callback: Optional[StatusCallback] = None,
        max_attempts: int = 3,
        retry_delay: float = 5.0,
    ) -> str:
        """账密 → service 的 ST ticket（场馆等服务使用）。"""
        from .ticket import get_ticket
        return await get_ticket(
            self, username, password, service,
            status_callback=status_callback,
            max_attempts=max_attempts, retry_delay=retry_delay,
        )

"""账密 → CAS ST ticket（场馆等服务换票）。"""

from __future__ import annotations

from typing import Optional

from src.utils.logger import get_logger

from . import CredentialAuthBackend, StatusCallback

logger = get_logger("credential_auth.ticket")


async def get_ticket(
    backend: CredentialAuthBackend,
    username: str,
    password: str,
    service: str,
    *,
    status_callback: Optional[StatusCallback] = None,
    max_attempts: int,
    retry_delay: float,
) -> str:
    """账密登录并换取 service 的 ST ticket；完成后关闭 CAS 会话。"""
    async def _build_ticket(cas):
        return await cas.get_ticket(service)

    cas, ticket = await backend.login_with_retry(
        username, password,
        build_session=_build_ticket,
        status_callback=status_callback,
        max_attempts=max_attempts,
        retry_delay=retry_delay,
    )
    await backend.close_cas(cas)
    logger.info("CAS ticket（账密）换取成功: %s...", str(ticket)[:24])
    return ticket

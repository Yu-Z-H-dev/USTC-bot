"""账密 → EAMS 会话：登录构建与会话句柄（无 cookie 导出）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from pyustc import CASClient, EAMSClient
from pyustc.eams.client import EAMSClient as _EAMSClient

from src.utils.logger import get_logger

from . import CredentialAuthBackend, StatusCallback

logger = get_logger("credential_auth.eams")


async def _build_eams(cas: CASClient) -> _EAMSClient:
    """CAS 会话 → EAMS 会话（build_session 回调）。"""
    eams = None
    try:
        eams = await EAMSClient.create(cas, client_count=1)
        await eams.__aenter__()
        return eams
    except Exception:
        if eams is not None:
            try:
                await eams.__aexit__(None, None, None)
            except Exception:
                pass
        raise


@dataclass
class EAMSSessionHandle:
    """账密建立的 EAMS 会话句柄：单连接上下文管理器。"""

    cas: CASClient
    eams: _EAMSClient

    async def __aenter__(self) -> _EAMSClient:
        return self.eams

    async def __aexit__(self, *exc) -> None:
        try:
            await self.eams.__aexit__(None, None, None)
        finally:
            await self.cas.__aexit__(None, None, None)


async def create_eams_session(
    backend: CredentialAuthBackend,
    username: str,
    password: str,
    status_callback: Optional[StatusCallback] = None,
    *,
    max_attempts: int,
    retry_delay: float,
) -> EAMSSessionHandle:
    """账密登录并建立 EAMS 会话（CAS 生命周期由句柄管理）。"""
    cas, eams = await backend.login_with_retry(
        username, password,
        build_session=_build_eams,
        status_callback=status_callback,
        max_attempts=max_attempts,
        retry_delay=retry_delay,
    )
    return EAMSSessionHandle(cas=cas, eams=eams)

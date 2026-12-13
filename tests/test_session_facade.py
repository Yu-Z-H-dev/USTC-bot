"""会话门面测试 — 双后端分派与精简安装优雅降级。

不依赖真实 CAS/EAMS：mock AuthService 与账密后端。
"""

import asyncio
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from src.sessions import (
    CREDENTIAL_DISABLED_MESSAGE,
    FeatureNotAvailable,
    SessionContext,
    SessionFacade,
    _DisabledBackend,
    get_facade,
)


def _credential_package_available() -> bool:
    try:
        import src.credential_auth  # noqa: F401
        return True
    except ImportError:
        return False


class _FakeAuth:
    def __init__(self):
        self.create_eams_calls = 0

    async def create_eams(self):
        self.create_eams_calls += 1
        return MagicMock()  # 充当 async context manager


class _FakeBackend:
    def __init__(self):
        self.create_eams_session = AsyncMock(return_value=MagicMock())
        self.get_ticket = AsyncMock(return_value="ST-fake-ticket")


class SessionFacadeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.auth = _FakeAuth()
        self.facade = SessionFacade(self.auth)

    async def test_no_params_routes_to_auth(self):
        sctx = await self.facade.eams_session()
        self.assertIsInstance(sctx, SessionContext)
        self.assertEqual(self.auth.create_eams_calls, 1)

    async def test_get_auth_cm_passes_through(self):
        sentinel = MagicMock()
        self.auth.create_eams = AsyncMock(return_value=sentinel)
        sctx = await self.facade.eams_session()
        self.assertIs(sctx.cm, sentinel)

    async def test_credentials_route_to_backend(self):
        backend = _FakeBackend()
        self.facade._pwd_backend = backend
        handle = MagicMock()
        backend.create_eams_session.return_value = handle

        sctx = await self.facade.eams_session(
            username="PB00000025", password="secret",
            status_callback=AsyncMock(),
        )

        backend.create_eams_session.assert_awaited_once()
        self.assertIs(sctx.cm, handle)
        # 无参路径不受影响
        self.assertEqual(self.auth.create_eams_calls, 0)

    async def test_credentials_route_keeps_context_empty(self):
        backend = _FakeBackend()
        self.facade._pwd_backend = backend
        backend.create_eams_session.return_value = MagicMock()
        sctx = await self.facade.eams_session(username="PB00000025", password="secret")
        # SessionContext 只承载 cm，不再有任何 cookie 字段
        self.assertNotIn("cas_cookies", vars(sctx))
        self.assertNotIn("eams_cookies", vars(sctx))

    async def test_get_ticket_by_credentials_routes_to_backend(self):
        backend = _FakeBackend()
        self.facade._pwd_backend = backend

        ticket = await self.facade.get_ticket_by_credentials(
            "PB00000025", "secret", "https://sport.ustc.edu.cn/mp/cas")

        self.assertEqual(ticket, "ST-fake-ticket")
        backend.get_ticket.assert_awaited_once()

    async def test_no_auth_no_params_raises(self):
        facade = SessionFacade()
        with self.assertRaisesRegex(RuntimeError, "未初始化"):
            await facade.eams_session()


class DisabledBackendTest(unittest.IsolatedAsyncioTestCase):
    """精简安装（无 src/credential_auth 包）降级行为。"""

    def setUp(self):
        self.auth = _FakeAuth()

    async def test_disabled_backend_raises_feature_error(self):
        backend = _DisabledBackend()
        with self.assertRaises(FeatureNotAvailable) as cm:
            await backend.create_eams_session("u", "p")
        self.assertIn("不支持", str(cm.exception))

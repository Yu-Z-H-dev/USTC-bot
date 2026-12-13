"""启动顺序测试：不连接飞书或 CAS。"""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.auth import AuthService


def _settings(preheat_on_start: bool = False):
    return SimpleNamespace(
        ustc=SimpleNamespace(username="PB00000001", password="password"),
        logging=SimpleNamespace(level="INFO"),
        session=SimpleNamespace(
            keepalive_interval_minutes=0,
            auto_refresh=True,
            preheat_on_start=preheat_on_start,
        ),
        feishu=SimpleNamespace(app_id="app", app_secret="secret", chat_id="oc_test"),
    )


class _FakeAuth:
    def __init__(self, username: str, password: str):
        self.username = username
        self.password = password
        self.progress_sender = None

    def set_progress_sender(self, sender):
        self.progress_sender = sender


class StartupPureHttpTest(unittest.IsolatedAsyncioTestCase):
    async def test_default_startup_creates_auth_before_any_preheat(self):
        """默认启动只装配依赖；首次业务请求才通过 AuthService 登录。"""
        import src.main as main

        scheduler = MagicMock()
        bot = MagicMock()
        bot.is_connected.return_value = False
        settings = _settings(preheat_on_start=False)

        with (
            patch.object(main, "SchedulerService", return_value=scheduler),
            patch.object(main.BotSettings, "from_yaml", return_value=settings),
            patch.object(main, "setup_logging"),
            patch.object(main, "apply_pyustc_compat"),
            patch.object(main, "discover_and_register"),
            patch.object(main, "BotClient", return_value=bot),
            patch("src.auth.AuthService", _FakeAuth),
            patch("src.session_guard.refresh_sessions_guarded") as preheat,
        ):
            app = main.USTCBotApp()
            app._inject_bot_to_modules = MagicMock()
            app._register_card_handlers = MagicMock()
            self.assertTrue(await app.initialize())

        preheat.assert_not_called()
        self.assertIsInstance(app.auth_service, _FakeAuth)
        self.assertEqual(app.auth_service.username, "PB00000001")
        scheduler.start.assert_called_once()

    def test_auth_service_rejects_empty_credentials_before_cas_call(self):
        with self.assertRaisesRegex(ValueError, "缺少 ustc.username 或 ustc.password"):
            AuthService("", "password")
        with self.assertRaisesRegex(ValueError, "缺少 ustc.username 或 ustc.password"):
            AuthService("PB00000001", "")

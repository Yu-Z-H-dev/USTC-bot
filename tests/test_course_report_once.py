"""选课报告 once 子命令测试 — 默认会话 / 带账密参数 / 发布版降级。

mock CourseAssistService 与 bot，不发起真实请求。
"""

import importlib
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

course_module = importlib.import_module("modules.course_assist")

from src.sessions import FeatureNotAvailable, SessionAuthError  # noqa: E402


class _FakeBot:
    def __init__(self):
        self.cards = []
        self.texts = []

    async def send_card(self, card):
        self.cards.append(card)

    async def send_text(self, text):
        self.texts.append(text)


class _FakeService:
    created = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.__class__.created.append(kwargs)

    async def get_selected_with_counts(self):
        from modules.course_assist.service import SelectedCourse
        return [
            SelectedCourse(
                code="MATH1006.01", name="数学分析B1",
                limit=120, enrolled=60, oversubscribed=False,
                pinned=True, credits=6.0,
            ),
        ]


class CourseReportOnceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = _FakeBot()
        self.prev_bot = course_module._bot
        self.prev_auth = course_module._auth
        course_module._bot = self.bot
        course_module._auth = object()
        _FakeService.created.clear()

    def tearDown(self):
        course_module._bot = self.prev_bot
        course_module._auth = self.prev_auth

    async def test_once_without_params_uses_default_session(self):
        with patch.object(course_module, "CourseAssistService", _FakeService):
            result = await course_module._do_report()

        self.assertEqual(
            _FakeService.created,
            [{
                "auth": course_module._auth,
                "username": None,
                "password": None,
                "status_callback": course_module._send_auth_status,
            }],
        )
        self.assertEqual(result, "sent")
        self.assertEqual(len(self.bot.cards), 1)

    async def test_once_with_credentials_uses_password_login(self):
        with patch.object(course_module, "CourseAssistService", _FakeService):
            result = await course_module._do_report("PB00000025", "secret")

        kwargs = _FakeService.created[0]
        self.assertEqual(kwargs["username"], "PB00000025")
        self.assertEqual(kwargs["password"], "secret")
        self.assertEqual(result, "sent")
        self.assertEqual(len(self.bot.cards), 1)

    async def test_once_no_courses_sends_text(self):
        with patch.object(course_module, "CourseAssistService", _FakeService), \
             patch.object(_FakeService, "get_selected_with_counts",
                          AsyncMock(return_value=[])):
            await course_module._do_report()

        self.assertIn("未查询到已选课程", self.bot.texts[0])
        self.assertEqual(self.bot.cards, [])

    async def test_once_feature_not_available_prompt(self):
        """发布版（无账密后端）→ 发送不支持提示，不抛异常。"""
        with patch.object(course_module, "CourseAssistService", _FakeService), \
             patch.object(_FakeService, "get_selected_with_counts",
                          AsyncMock(side_effect=FeatureNotAvailable(
                              "本版本不支持账号密码登录，请使用已配置的默认会话"))):
            result = await course_module._do_report("PB00000025", "secret")

        self.assertEqual(result, "failed")
        self.assertTrue(any("不支持" in t for t in self.bot.texts))

    async def test_once_auth_error_prompt(self):
        with patch.object(course_module, "CourseAssistService", _FakeService), \
             patch.object(_FakeService, "get_selected_with_counts",
                          AsyncMock(side_effect=SessionAuthError(
                              "invalid_credentials", "CAS 拒绝账号或密码"))):
            result = await course_module._do_report("PB00000025", "bad")

        self.assertEqual(result, "failed")
        self.assertTrue(any("用户名或密码错误" in t for t in self.bot.texts))


class CourseReportHandlerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prev_bot = course_module._bot
        course_module._bot = _FakeBot()

    def tearDown(self):
        course_module._bot = self.prev_bot

    async def test_handler_once_creates_task(self):
        handler = course_module.CourseReportHandler()
        with patch("asyncio.create_task", side_effect=lambda coro: coro.close()) as create_task:
            result = await handler.handle(["once"])
        self.assertIn("正在生成", result)
        create_task.assert_called_once()

    async def test_handler_once_with_account_creates_task(self):
        from src.config.settings import Account

        handler = course_module.CourseReportHandler()
        with patch(
            "src.accounts.get_account",
            return_value=Account("PB00000025", "secret"),
        ), patch("asyncio.create_task", side_effect=lambda coro: coro.close()) as create_task:
            result = await handler.handle(["once", "PB00000025"])
        self.assertIn("正在生成", result)
        create_task.assert_called_once()

    async def test_handler_once_unknown_account(self):
        handler = course_module.CourseReportHandler()
        with patch("src.accounts.get_account", return_value=None), \
             patch("asyncio.create_task", side_effect=lambda coro: coro.close()) as create_task:
            result = await handler.handle(["once", "PB00000025"])
        self.assertIn("未配置学号", result)
        create_task.assert_not_called()


if __name__ == "__main__":
    unittest.main()

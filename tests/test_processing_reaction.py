"""「处理中」表情回复的回归测试。

需求（2026-11-12 用户明确要求）：只给 /sc info、/sc valid、/sc valid all
这三条命令挂飞书表情回复，其余命令（尤其秒回的 /ping、/get_grade）
不要闪。表情要在**回复发出之后**才摘掉。

这里不连飞书：表情的加/删全部用假实现录制调用顺序。
项目 venv 里没装 pytest，测试一律用标准库 unittest（`run_tests.sh` 会自动发现）。
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.bot.client import BotClient  # noqa: E402
from src.main import USTCBotApp, wants_processing_reaction  # noqa: E402


class ProcessingReactionTargetTest(unittest.TestCase):
    def test_target_commands(self) -> None:
        texts = [
            "/sc info",
            "/sc info 随便什么参数",
            "/sc valid",
            "/sc valid all",
            "/sc valid all rescan",
            "/SC VALID ALL",
            "  /sc info  ",
            "sc valid",
            "/sc_info",
            "/sc_valid all",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertTrue(wants_processing_reaction(text))

    def test_other_commands(self) -> None:
        texts = [
            "",
            "/ping",
            "/get_grade PB00000064 xxx",
            "/sc",
            "/sc check",
            "/sc join 123",
            "/sc stats",
            "/sc informational",
            "/sc validx",
            "/sc_info_x",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertFalse(wants_processing_reaction(text))


class _FakeRouter:
    async def route(self, text: str) -> str:
        return "ok"


class _FakeBot:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def add_processing_reaction(self, message_id: str, emoji: str = "Typing"):
        self.calls.append(message_id)
        return "react"


class AppLayerTest(unittest.TestCase):
    def test_only_three_commands_trigger_reaction(self) -> None:
        app = USTCBotApp()
        app.router = _FakeRouter()
        app.bot = _FakeBot()

        asyncio.run(app._handle_message("/sc info", "om_yes"))
        asyncio.run(app._handle_message("/sc valid all", "om_yes2"))
        asyncio.run(app._handle_message("/sc join 111", "om_no"))
        asyncio.run(app._handle_message("/ping", "om_no2"))

        self.assertEqual(app.bot.calls, ["om_yes", "om_yes2"])


class ClientLifecycleTest(unittest.TestCase):
    def test_add_without_message_id_is_noop(self) -> None:
        client = BotClient(app_id="x", app_secret="y")
        self.assertIsNone(asyncio.run(client.add_processing_reaction("")))
        self.assertEqual(client._pending_reactions, {})

    def test_remove_without_pending_is_noop(self) -> None:
        client = BotClient(app_id="x", app_secret="y")
        self.assertFalse(asyncio.run(client.remove_processing_reaction("om_not_there")))

    def test_reaction_removed_after_reply(self) -> None:
        """顺序必须是 add → handler → send_text → remove。"""
        order: list[tuple[str, str]] = []

        async def handler(text: str, message_id: str = "") -> str:
            order.append(("handler", message_id))
            return "答案"

        async def fake_add(message_id: str, emoji: str = "Typing") -> str:
            order.append(("add", message_id))
            return "react_1"

        async def fake_remove(message_id: str) -> bool:
            order.append(("remove", message_id))
            return True

        async def fake_send(text: str) -> bool:
            order.append(("send", text))
            return True

        client = BotClient(app_id="x", app_secret="y", message_handler=handler)
        client.add_processing_reaction = fake_add  # type: ignore[assignment]
        client.remove_processing_reaction = fake_remove  # type: ignore[assignment]
        client.send_text = fake_send  # type: ignore[assignment]

        async def run() -> None:
            # 策略在 main 层，这里模拟 main 先加一条，再走完整的消息处理
            await client.add_processing_reaction("om_1")
            await client._async_handle_message("/sc valid all", "om_1")

        asyncio.run(run())
        self.assertEqual([k for k, _ in order], ["add", "handler", "send", "remove"])


if __name__ == "__main__":
    unittest.main()

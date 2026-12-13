"""飞书卡片回调的异步化与两段超时测试。

背景
----
卡片回调只有 3 秒窗口（飞书要求），而报名/取消/查子活动都要调
2~3 次接口，必然超时。旧实现用 2.5 秒 + `future.cancel()`：

- 慢（用户要盯着按钮等 2.5 秒才看到"处理中"）；
- 超时把跑到一半的报名直接掐掉，什么提示都没有。
  2026-11-02 16:44:44 的日志里就有一条：`sc_join` 之后紧跟
  「卡片交互处理超时，已取消后台协程」，那次报名至今没有落地。

现在的两段时间
--------------
`CARD_ACTION_GRACE`（1s）—— 决定这次回调怎么应答。快动作（改态度）在这
一秒内给出真实 toast；慢动作直接转后台，不让用户干等。

`CARD_ACTION_MAX_RUNTIME`（120s）—— 后台动作的硬上限，由 `_run_card_action`
用 `asyncio.wait_for` 兜底；超了就放弃并发一条说明。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from src.bot import client as bot_client


class BackgroundResultCallbackTest(unittest.TestCase):
    """`_log_background_card_result` 负责把后台动作的异常捞出来，别静默丢失。"""

    def _future(self, exc: BaseException | None = None) -> concurrent.futures.Future:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        if exc is not None:
            fut.set_exception(exc)
        else:
            fut.set_result({"toast": {"type": "success", "content": "ok"}})
        return fut

    def test_success_is_silent(self) -> None:
        with patch.object(bot_client, "logger") as log:
            bot_client._log_background_card_result(self._future())
        log.error.assert_not_called()

    def test_exception_is_logged(self) -> None:
        with patch.object(bot_client, "logger") as log:
            bot_client._log_background_card_result(
                self._future(RuntimeError("接口超时"))
            )
        log.error.assert_called_once()
        self.assertIn("接口超时", str(log.error.call_args))

    def test_cancelled_is_logged_as_warning(self) -> None:
        with patch.object(bot_client, "logger") as log:
            bot_client._log_background_card_result(
                self._future(asyncio.CancelledError())
            )
        log.warning.assert_called_once()

    def test_never_raises(self) -> None:
        """回调里再抛异常会污染 concurrent.futures 的清理流程。"""
        for exc in (RuntimeError("x"), asyncio.CancelledError(), ValueError("y")):
            bot_client._log_background_card_result(self._future(exc))


class TimeoutBranchTest(unittest.TestCase):
    """回调应答分支：快动作回真实 toast，慢动作转后台且不取消。"""

    def _event(self, action_value: dict):
        event = MagicMock()
        event.event.action.value = action_value
        event.event.context.open_chat_id = "oc_test"
        event.event.context.open_message_id = "om_1"
        event.event.operator.open_id = "ou_1"
        return event

    def _client(self):
        client = bot_client.BotClient.__new__(bot_client.BotClient)
        client._chat_id = "oc_test"
        client._card_action_handler = MagicMock()
        client._main_loop = MagicMock()
        return client

    def _patch_submit(self, fake_future):
        """替换 run_coroutine_threadsafe。

        被替换后传入的协程没人 await，测试结束时 Python 会报
        "coroutine was never awaited" —— 这里顺手 close 掉，别让告警淹掉真问题。
        """
        def _submit(coro, _loop):
            coro.close()
            return fake_future

        return patch.object(bot_client.asyncio, "run_coroutine_threadsafe",
                            side_effect=_submit)

    def test_slow_action_goes_background_without_cancel(self) -> None:
        fake_future = MagicMock()
        fake_future.result.side_effect = bot_client.FutureTimeoutError()

        client = self._client()
        with self._patch_submit(fake_future):
            result = client._on_card_action_trigger(
                self._event({"action": "sc_join", "activity_id": "a1"})
            )

        fake_future.cancel.assert_not_called()
        fake_future.add_done_callback.assert_called_once_with(
            bot_client._log_background_card_result
        )
        self.assertIn("处理完会推送", result["toast"]["content"])

    def test_fast_action_returns_real_toast(self) -> None:
        fake_future = MagicMock()
        fake_future.result.return_value = {
            "toast": {"type": "success", "content": "已报名"}
        }

        client = self._client()
        with self._patch_submit(fake_future):
            result = client._on_card_action_trigger(
                self._event({"action": "sc_want", "activity_id": "a1"})
            )

        self.assertEqual(result["toast"]["content"], "已报名")
        fake_future.add_done_callback.assert_not_called()

    def test_grace_is_short_enough_to_feel_instant(self) -> None:
        """应答窗口必须明显小于飞书的 3 秒，也要短到用户不觉得卡。"""
        self.assertLess(bot_client.CARD_ACTION_GRACE, 3.0)
        self.assertLessEqual(bot_client.CARD_ACTION_GRACE, 1.5)

    def test_max_runtime_is_two_minutes(self) -> None:
        self.assertEqual(bot_client.CARD_ACTION_MAX_RUNTIME, 120.0)


class RunCardActionDeadlineTest(unittest.IsolatedAsyncioTestCase):
    """`_run_card_action` 的硬上限：超时取消 + 发说明。"""

    async def test_fast_handler_result_returned(self) -> None:
        client = bot_client.BotClient.__new__(bot_client.BotClient)
        client._card_action_handler = AsyncMock(
            return_value={"toast": {"type": "success", "content": "已报名"}}
        )
        client.send_text = AsyncMock()

        result = await client._run_card_action(
            {"action": "sc_join", "activity_name": "活动"}, "om", "ou"
        )

        self.assertEqual(result["toast"]["content"], "已报名")
        client.send_text.assert_not_called()

    async def test_hung_handler_is_abandoned_and_reported(self) -> None:
        """卡死的动作超过上限后必须被取消，并给用户发一条说明。"""
        cancelled = {"v": False}

        async def _hang(*_a, **_kw):
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled["v"] = True
                raise

        client = bot_client.BotClient.__new__(bot_client.BotClient)
        client._card_action_handler = _hang
        client.send_text = AsyncMock()

        with patch.object(bot_client, "CARD_ACTION_MAX_RUNTIME", 0.05):
            result = await client._run_card_action(
                {"action": "sc_join", "activity_name": "论文排版"}, "om", "ou"
            )

        self.assertIsNone(result)
        self.assertTrue(cancelled["v"], "超时后必须真的取消协程")
        client.send_text.assert_awaited_once()
        text = client.send_text.call_args[0][0]
        self.assertIn("已放弃", text)
        self.assertIn("论文排版", text)
        # 报名可能已在服务端生效，提示必须给出兜底办法
        self.assertIn("扫描", text)

    async def test_notice_failure_does_not_raise(self) -> None:
        async def _hang(*_a, **_kw):
            await asyncio.sleep(3600)

        client = bot_client.BotClient.__new__(bot_client.BotClient)
        client._card_action_handler = _hang
        client.send_text = AsyncMock(side_effect=RuntimeError("网络断了"))

        with patch.object(bot_client, "CARD_ACTION_MAX_RUNTIME", 0.05):
            result = await client._run_card_action(
                {"action": "sc_join", "activity_name": "活动"}, "om", "ou"
            )

        self.assertIsNone(result)

    async def test_no_handler_returns_none(self) -> None:
        client = bot_client.BotClient.__new__(bot_client.BotClient)
        client._card_action_handler = None
        self.assertIsNone(
            await client._run_card_action({"action": "sc_join"}, "om", "ou")
        )


if __name__ == "__main__":
    unittest.main()

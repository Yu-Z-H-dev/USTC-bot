"""场馆 token 重获熔断测试。

契约（2026-09-20 平台协议变更后新增）：
  - 连续 3 次重获失败 → 熔断：暂停 30 分钟，期间一次网络请求都不发
  - 熔断时通知用户一次（同一故障期内节流）
  - 重获成功 → 失败计数清零、解除熔断
"""

import importlib
import time
import unittest
from unittest.mock import AsyncMock, patch

cw = importlib.import_module("modules.venue_booking.client_wrapper")
refresher = importlib.import_module("modules.venue_booking.token_refresher")


def _reset():
    cw._reset_refresh_failure_state()
    cw._LAST_FAILURE_NOTIFY_MONOTONIC = None
    cw._LAST_SUCCESS_MONOTONIC = float("-inf")
    cw.set_failure_notifier(None)


class RefreshBreakerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset()

    def tearDown(self):
        _reset()

    async def _fail_once(self):
        with self.assertRaises(RuntimeError):
            await cw._shared_token_refresh("PBtest", force=True)

    async def test_three_consecutive_failures_trip_breaker(self):
        with patch.object(refresher, "refresh_sport_token",
                          AsyncMock(side_effect=RuntimeError("sport 换 token 失败"))):
            await self._fail_once()
            self.assertEqual(cw.refresh_paused_remaining(), 0.0)  # 1 次未熔断
            await self._fail_once()
            self.assertEqual(cw.refresh_paused_remaining(), 0.0)  # 2 次未熔断
            await self._fail_once()                               # 第 3 次 → 熔断
        self.assertGreater(cw.refresh_paused_remaining(), 0)

    async def test_paused_blocks_all_network_attempts(self):
        cw._COOLDOWN_UNTIL_MONOTONIC = time.monotonic() + 600
        with patch.object(refresher, "refresh_sport_token",
                          AsyncMock(return_value={"token": "t", "open_id": "o"})) as m:
            with self.assertRaises(cw.VenueRefreshPaused):
                await cw._shared_token_refresh("PBtest", force=True)
            m.assert_not_called()
        self.assertIn("暂停", str(cw.refresh_paused_remaining() and "暂停"))

    async def test_run_sync_fails_fast_without_calling_api(self):
        cw._COOLDOWN_UNTIL_MONOTONIC = time.monotonic() + 600
        wrapper = cw.VenueClientWrapper.__new__(cw.VenueClientWrapper)
        wrapper._client = object()  # 已有 client，避免走 _login
        called = {"n": 0}

        def fake_api(client, *args):
            called["n"] += 1
            return {"code": 0, "data": {}}

        with self.assertRaises(cw.VenueRefreshPaused):
            await wrapper._run_sync(fake_api)
        self.assertEqual(called["n"], 0)

    async def test_success_resets_failure_counter(self):
        with patch.object(refresher, "refresh_sport_token",
                          AsyncMock(side_effect=RuntimeError("boom"))):
            await self._fail_once()
            await self._fail_once()
        self.assertEqual(cw._CONSECUTIVE_FAILURES, 2)
        with patch.object(refresher, "refresh_sport_token",
                          AsyncMock(return_value={"token": "tok", "open_id": "oid"})):
            data = await cw._shared_token_refresh("PBtest", force=True)
        self.assertEqual(data["token"], "tok")
        self.assertEqual(cw._CONSECUTIVE_FAILURES, 0)
        self.assertEqual(cw.refresh_paused_remaining(), 0.0)

    async def test_notify_once_per_failure_window(self):
        notified = []

        async def _notify(failures, msg):
            notified.append((failures, msg))

        cw.set_failure_notifier(_notify)
        with patch.object(refresher, "refresh_sport_token",
                          AsyncMock(side_effect=RuntimeError("sport 换 token 失败"))):
            for _ in range(3):      # 第一轮 3 次 → 熔断 + 通知
                await self._fail_once()
            self.assertEqual(len(notified), 1)
            self.assertEqual(notified[0][0], 3)
            cw._COOLDOWN_UNTIL_MONOTONIC = 0.0   # 手动解除冷却，模拟 30 分钟后再试
            for _ in range(3):      # 第二轮 3 次 → 再次熔断，但通知被节流
                await self._fail_once()
        self.assertEqual(len(notified), 1)

    async def test_notify_failure_does_not_break_flow(self):
        async def _boom_notify(failures, msg):
            raise RuntimeError("feishu down")

        cw.set_failure_notifier(_boom_notify)
        with patch.object(refresher, "refresh_sport_token",
                          AsyncMock(side_effect=RuntimeError("boom"))):
            for _ in range(3):
                await self._fail_once()
        self.assertGreater(cw.refresh_paused_remaining(), 0)  # 熔断仍生效

    async def _run_with_result(self, result):
        """用假 API 走一次 _run_sync（不触网），返回其结果。"""
        wrapper = cw.VenueClientWrapper.__new__(cw.VenueClientWrapper)
        wrapper._client = object()  # 已有 client，跳过 _login

        def fake_api(client, *args):
            return result

        return await wrapper._run_sync(fake_api)

    async def test_risk_control_403_counts_toward_breaker(self):
        """平台风控 403（蜜罐）不再被静默丢弃：记日志 + 计入熔断，3 次即暂停。"""
        blocked = {"code": 403, "message": "蜜罐 Blocked", "_raw": "Notice: ..."}
        for _ in range(2):
            r = await self._run_with_result(blocked)
            self.assertEqual(r["code"], 403)
            self.assertEqual(cw.refresh_paused_remaining(), 0.0)
        with self.assertRaises(cw.VenueRefreshPaused):
            await self._run_with_result(blocked)   # 第 3 次 → 熔断
        self.assertGreater(cw.refresh_paused_remaining(), 0)
        with self.assertRaises(cw.VenueRefreshPaused):
            await self._run_with_result(blocked)   # 熔断期内不再发请求

    async def test_benign_nonzero_code_does_not_backoff(self):
        """业务性非零码（无数据等）不触发退避，保持原行为。"""
        r = await self._run_with_result({"code": 1, "message": "无数据"})
        self.assertEqual(r["code"], 1)
        self.assertEqual(cw._CONSECUTIVE_FAILURES, 0)
        self.assertEqual(cw.refresh_paused_remaining(), 0.0)

    async def test_rate_limit_and_server_error_count(self):
        """429 限流 / 5xx 服务端故障也要退避。"""
        for payload in ({"code": 429, "message": "too many requests"},
                        {"code": 503, "message": "service unavailable"}):
            cw._reset_refresh_failure_state()
            await self._run_with_result(payload)
            self.assertEqual(cw._CONSECUTIVE_FAILURES, 1)

    async def test_backoff_reason_classification(self):
        self.assertIsNotNone(cw._backoff_reason({"code": 403, "message": "蜜罐 Blocked"}))
        self.assertIsNotNone(cw._backoff_reason({"code": 401, "message": "请登录"}))
        self.assertIsNotNone(cw._backoff_reason({"code": 500, "message": "err"}))
        self.assertIsNone(cw._backoff_reason({"code": 1, "message": "无数据"}))
        self.assertIsNone(cw._backoff_reason({"code": 0, "message": "success"}))
        self.assertIsNone(cw._backoff_reason("not a dict"))


if __name__ == "__main__":
    unittest.main()

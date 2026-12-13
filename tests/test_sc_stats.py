"""第二课堂学习统计模块（/sc_stats）单元测试。

覆盖：
  * fetch_stats 数据契约（mock YouthService，不连网）
  * build_stats_card / build_stats_markdown 输出格式
  * ScStatsHandler 命令分发（on/off/status/无参）
  * DailyStatsTask 定时任务生命周期（启停幂等 + _sleep_until 计算）

通过 monkeypatch（_read_token + YouthService 构造 + get_settings）隔离网络。
"""

import importlib.util
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_spec = importlib.util.spec_from_file_location(
    "module.secondclass.stats",
    Path(__file__).resolve().parents[1] / "modules" / "secondclass" / "stats.py",
)
stats = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stats)


class _FakeYS:
    """Fake YouthService：按接口返回脚本化数据。"""

    def __init__(self, info=None, kexi=None, participated=0, fail=None):
        self._client = MagicMock()  # fetch_stats 会设置 timeout
        self.info = info or {
            "username": "PB00000064",
            "realname": "测试员",
            "grade": "2025",
            "recordTotal": 3.3,
            "periodTotal": 391.0,
            "periodVirtue": 29.0,
            "periodWisdom": 132.5,
            "periodBody": 126.0,
            "periodPretty": 67.5,
            "periodWork": 36.0,
        }
        self.kexi = kexi if kexi is not None else 15
        self.participated = participated
        self.fail = fail

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    async def request(self, url, method="get", **kw):
        if self.fail:
            raise self.fail
        if "getScientificqiValue" in url:
            return {"result": {"scientificqiValue": self.kexi}}
        if "scMyInfo/info" in url:
            return {"result": dict(self.info)}
        return {"success": True, "result": {}}

    async def get_result(self, url, **kw):
        if self.fail:
            raise self.fail
        if "scParticipateItem/list" in url:
            return {"total": self.participated, "records": []}
        return {"total": 0, "records": []}


def _fake_settings(stats_time=""):
    return SimpleNamespace(
        secondclass=SimpleNamespace(
            stats_time=stats_time,
            stats_notify=True,
            sign_notify=True,
        )
    )


class FetchStatsTest(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_stats_contract(self):
        ys = _FakeYS(participated=207)
        with (
            patch.object(stats, "_read_token", return_value="t"),
            patch("pyustc.young.service.YouthService.login_by_token", return_value=ys),
        ):
            d = await stats.fetch_stats("t")
        self.assertEqual(d["username"], "PB00000064")
        self.assertEqual(d["period_total"], 391.0)
        self.assertEqual(d["scientific_value"], 15)
        self.assertEqual(d["participated_total"], 207)
        self.assertEqual(d["period_breakdown"]["智"], 132.5)

    async def test_fetch_stats_failure_propagates(self):
        ys = _FakeYS(fail=RuntimeError("boom"))
        with (
            patch.object(stats, "_read_token", return_value="t"),
            patch("pyustc.young.service.YouthService.login_by_token", return_value=ys),
        ):
            with self.assertRaises(RuntimeError):
                await stats.fetch_stats("t")


class CardBuildTest(unittest.TestCase):
    def setUp(self):
        self.data = {
            "username": "PB00000064",
            "realname": "测试员",
            "grade": "2025",
            "period_total": 391.0,
            "period_breakdown": {"德": 29.0, "智": 132.5, "体": 126.0, "美": 67.5, "劳": 36.0},
            "scientific_value": 15,
            "participated_total": 207,
        }

    def test_card_is_interactive_lark_md(self):
        card = stats.build_stats_card(self.data)
        self.assertEqual(card["config"]["wide_screen_mode"], True)
        self.assertEqual(card["header"]["title"]["content"], "✨ 我的第二课堂统计")
        md = card["elements"][0]["text"]
        self.assertEqual(md["tag"], "lark_md")
        self.assertIn("总学时", md["content"])
        self.assertIn("科气值", md["content"])
        self.assertIn("参与项目", md["content"])
        second = card["elements"][2]["text"]["content"]
        self.assertIn("德智体美劳", second)
        note = card["elements"][-1]["elements"][0]["content"]
        self.assertIn("young 平台", note)

    def test_markdown_output(self):
        md = stats.build_stats_markdown(self.data)
        self.assertIn("总学时", md)
        self.assertIn("207", md)


class HandlerTest(unittest.IsolatedAsyncioTestCase):
    async def test_handler_noarg_sends_card(self):
        handler = stats.ScStatsHandler()
        fake_bot = MagicMock()
        fake_bot.send_card = AsyncMock()
        with (
            patch.object(stats, "_fetch_with_refresh", new=AsyncMock(return_value={
                "username": "U", "realname": "测试员", "grade": "25",
                "period_total": 391.0,
                "period_breakdown": {"德": 1, "智": 2, "体": 3, "美": 4, "劳": 5},
                "scientific_value": 15, "participated_total": 207,
            })),
            patch.object(stats, "_bot", fake_bot),
        ):
            out = await handler.handle([])
        self.assertEqual(out, "")   # 卡片已发送，无额外文本
        fake_bot.send_card.assert_called_once()

    async def test_handler_on_off_unknown(self):
        handler = stats.ScStatsHandler()
        try:
            with patch.object(stats, "get_settings", return_value=_fake_settings("")):
                out_on = await handler.handle(["on"])
                self.assertIn("已启用每日统计推送", out_on)
                self.assertIn("22:30", out_on)
                out_on2 = await handler.handle(["on"])
                self.assertIn("已在运行", out_on2)
                out_unknown = await handler.handle(["xyz"])
                self.assertIn("未知子命令", out_unknown)
        finally:
            await stats.asyncio.sleep(0)
            msg_off = stats.stop_daily_task()
        self.assertIn("已停用每日统计推送", msg_off)

    async def test_handler_status_fetch(self):
        handler = stats.ScStatsHandler()
        with (
            patch.object(stats, "_fetch_with_refresh", new=AsyncMock(return_value={
                "username": "U", "realname": "测试员", "grade": "25",
                "period_total": 391.0,
                "period_breakdown": {"德": 1, "智": 2, "体": 3, "美": 4, "劳": 5},
                "scientific_value": 15, "participated_total": 207,
            })),
            patch.object(stats, "get_settings", return_value=_fake_settings("22:30")),
        ):
            out = await handler.handle(["status"])
        self.assertIn("总学时", out)


class DailyTaskTest(unittest.IsolatedAsyncioTestCase):
    async def test_sleep_until_past_time_schedules_tomorrow(self):
        t = stats.DailyStatsTask()
        real_dt = stats.datetime

        # 用真实 datetime 算术，只替换 now() 返回一个「已过 22:30」的当前时刻
        class _Now(real_dt):
            @classmethod
            def now(cls, tz=None):
                return real_dt(2026, 8, 18, 23, 0, 0)  # 23:00，目标 22:30 已过

        with (
            patch.object(stats, "datetime", _Now),
            patch.object(stats.asyncio, "sleep", new=AsyncMock()) as sleeper,
        ):
            await t._sleep_until("22:30")
        secs = sleeper.call_args[0][0]
        self.assertGreater(secs, 20 * 3600)   # 睡到明天 22:30（约 23.5h）
        self.assertLess(secs, 26 * 3600)

    async def test_daily_task_start_stop_idempotent(self):
        with patch.object(stats, "get_settings", return_value=_fake_settings("")):
            # 清理可能的残留任务
            stats.stop_daily_task()
            msg = stats.start_daily_task()
            self.assertIn("已启用每日统计推送", msg)
            self.assertTrue(stats.is_daily_task_running())
            msg2 = stats.start_daily_task()
            self.assertIn("已在运行", msg2)
            msg_off = stats.stop_daily_task()
            self.assertIn("已停用", msg_off)
        # 给 done 回调一点时间落地
        await stats.asyncio.sleep(0)
        self.assertFalse(stats.is_daily_task_running())


class ScStatsCredentialRoutingTest(unittest.IsolatedAsyncioTestCase):
    """只输学号的 /sc_stats 路由到独立账密查询路径。"""

    def tearDown(self):
        stats._bot = None

    async def test_account_id_fetch_via_configured_credentials(self):
        stats._bot = None
        data = {
            "username": "PB00000064",
            "realname": "示例",
            "period_total": 10.0,
            "period_breakdown": {},
            "scientific_value": 1,
            "participated_total": 2,
        }
        from src.config.settings import Account

        with patch("src.accounts.get_account", return_value=Account("PB00000064", "pw")), \
             patch.object(
                 stats, "_fetch_stats_with_credentials",
                 new=AsyncMock(return_value=data),
             ) as fetch:
            out = await stats.ScStatsHandler().handle(["PB00000064"])
        fetch.assert_awaited_once_with("PB00000064", "pw")
        self.assertIn("示例", out)
        self.assertIn("PB00000064", out)

    async def test_account_without_password(self):
        stats._bot = None
        from src.config.settings import Account

        with patch("src.accounts.get_account", return_value=Account("PB00000064", "")), \
             patch.object(stats, "_fetch_stats_with_credentials") as fetch:
            out = await stats.ScStatsHandler().handle(["PB00000064"])
        fetch.assert_not_called()
        self.assertIn("密码", out)

    async def test_feature_not_available_error_passthrough(self):
        stats._bot = None
        from src.config.settings import Account
        from src.sessions import FeatureNotAvailable

        with patch("src.accounts.get_account", return_value=Account("PB00000064", "pw")), \
             patch.object(
                 stats, "_fetch_stats_with_credentials",
                 new=AsyncMock(side_effect=FeatureNotAvailable("本版本不支持账号密码登录，请使用默认账号")),
             ):
            out = await stats.ScStatsHandler().handle(["PB00000064"])
        self.assertIn("不支持", out)


if __name__ == "__main__":
    unittest.main()

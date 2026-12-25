"""空位监测单元测试 — VacancyMonitor 核心逻辑。

测试覆盖：
  - 满→未满 空位检测（首次不通知、满→未满通知、未满→未满不通知）
  - 系列活动新子活动检测
  - start/stop 生命周期
  - interval 最小值约束

不连接真实 young 平台，全部 mock。
"""

import asyncio
import importlib
import unittest
from unittest.mock import AsyncMock, patch

vacancy_mod = importlib.import_module("modules.secondclass.vacancy_monitor")
VacancyMonitor = vacancy_mod.VacancyMonitor


class _FakeBot:
    def __init__(self):
        self.cards = []
        self.fail = False

    async def send_card(self, card):
        if self.fail:
            raise RuntimeError("模拟发送失败")
        self.cards.append(card)
        return True


class _FakePM:
    """模拟 UserPreferenceManager。"""
    def __init__(self, interested_ids=None):
        self._ids = set(interested_ids or [])
        self._initialized = False

    async def initialize(self):
        self._initialized = True

    async def get_all_interested_ids(self):
        return self._ids


class _FakeSC:
    """模拟 SecondClass 活动对象。"""
    def __init__(self, activity_id, name="测试活动", data=None, children=None, hold_time=None):
        self.id = activity_id
        self.name = name
        self.data = data or {}
        self._children = children or []
        self.hold_time = hold_time

    async def update(self):
        pass

    async def get_children(self):
        return self._children


class VacancyCheckTest(unittest.IsolatedAsyncioTestCase):
    """_check_vacancy 核心逻辑测试。"""

    async def test_first_poll_no_notification(self):
        """首次记录不发通知。"""
        monitor = VacancyMonitor(auth=None, preference_manager=None, bot=_FakeBot())
        sc = _FakeSC("act-1", data={"applyNum": 100, "peopleNum": 100})
        await monitor._check_vacancy(sc, {"name": "测试活动"})
        self.assertEqual(len(monitor._bot.cards), 0)
        self.assertEqual(monitor._last_apply["act-1"], (100, 100))

    async def test_full_to_available_sends_notification(self):
        """满→未满 → 发空位提醒。"""
        monitor = VacancyMonitor(auth=None, preference_manager=None, bot=_FakeBot())
        sc1 = _FakeSC("act-1", data={"applyNum": 100, "peopleNum": 100})
        await monitor._check_vacancy(sc1, {"name": "测试活动"})
        sc2 = _FakeSC("act-1", data={"applyNum": 99, "peopleNum": 100})
        await monitor._check_vacancy(sc2, {"name": "测试活动"})
        self.assertEqual(len(monitor._bot.cards), 1)
        self.assertIn("有空位", monitor._bot.cards[0]["header"]["title"]["content"])

    async def test_available_to_available_no_notification(self):
        """未满→未满 → 不发通知。"""
        monitor = VacancyMonitor(auth=None, preference_manager=None, bot=_FakeBot())
        sc1 = _FakeSC("act-1", data={"applyNum": 50, "peopleNum": 100})
        await monitor._check_vacancy(sc1, {"name": "测试活动"})
        sc2 = _FakeSC("act-1", data={"applyNum": 51, "peopleNum": 100})
        await monitor._check_vacancy(sc2, {"name": "测试活动"})
        self.assertEqual(len(monitor._bot.cards), 0)

    async def test_still_full_no_notification(self):
        """满→满 → 不发通知。"""
        monitor = VacancyMonitor(auth=None, preference_manager=None, bot=_FakeBot())
        sc1 = _FakeSC("act-1", data={"applyNum": 100, "peopleNum": 100})
        await monitor._check_vacancy(sc1, {"name": "测试活动"})
        sc2 = _FakeSC("act-1", data={"applyNum": 100, "peopleNum": 100})
        await monitor._check_vacancy(sc2, {"name": "测试活动"})
        self.assertEqual(len(monitor._bot.cards), 0)

    async def test_send_failure_keeps_state_for_retry(self):
        """发送失败 → 不推进状态，下一轮仍判定「满→有空位」从而补发。

        回归：原实现先无条件写状态再判断，若此刻 bot 掉线/接口异常，
        状态已推进为「未满」，was_full 从此恒为 False → 提醒永久丢失。
        """
        bot = _FakeBot()
        bot.fail = True
        monitor = VacancyMonitor(auth=None, preference_manager=None, bot=bot)

        sc1 = _FakeSC("act-1", data={"applyNum": 100, "peopleNum": 100})
        await monitor._check_vacancy(sc1, {"name": "测试活动"})
        sc2 = _FakeSC("act-1", data={"applyNum": 99, "peopleNum": 100})
        await monitor._check_vacancy(sc2, {"name": "测试活动"})

        # 关键：状态仍停在满员 (100, 100)，未被推进为 (99, 100)
        self.assertEqual(monitor._last_apply["act-1"], (100, 100))
        self.assertEqual(len(bot.cards), 0)

        # bot 恢复 → 下一个 tick 应能补发
        bot.fail = False
        await monitor._check_vacancy(sc2, {"name": "测试活动"})
        self.assertEqual(len(bot.cards), 1)
        self.assertEqual(monitor._last_apply["act-1"], (99, 100))

    async def test_false_send_result_retries_vacancy_once(self):
        bot = _FakeBot()
        bot.send_card = AsyncMock(side_effect=[False, True])
        monitor = VacancyMonitor(auth=None, preference_manager=None, bot=bot)
        target = {"name": "测试活动"}
        full = _FakeSC("act-1", data={"applyNum": 100, "peopleNum": 100})
        available = _FakeSC("act-1", data={"applyNum": 99, "peopleNum": 100})

        await monitor._check_vacancy(full, target)
        await monitor._check_vacancy(available, target)
        self.assertEqual(monitor._last_apply["act-1"], (100, 100))
        self.assertEqual(bot.send_card.await_count, 1)

        await monitor._check_vacancy(available, target)
        self.assertEqual(monitor._last_apply["act-1"], (99, 100))
        await monitor._check_vacancy(available, target)
        self.assertEqual(bot.send_card.await_count, 2)

    async def test_missing_bot_keeps_vacancy_pending(self):
        monitor = VacancyMonitor(auth=None, preference_manager=None)
        target = {"name": "测试活动"}
        full = _FakeSC("act-1", data={"applyNum": 100, "peopleNum": 100})
        available = _FakeSC("act-1", data={"applyNum": 99, "peopleNum": 100})

        await monitor._check_vacancy(full, target)
        await monitor._check_vacancy(available, target)
        self.assertEqual(monitor._last_apply["act-1"], (100, 100))

        bot = _FakeBot()
        monitor.set_bot(bot)
        await monitor._check_vacancy(available, target)
        self.assertEqual(len(bot.cards), 1)
        self.assertEqual(monitor._last_apply["act-1"], (99, 100))

    async def test_series_send_failure_retries_unnotified_children(self):
        """系列子活动发送失败 → 未成功的不计入已知，下一轮重试。"""
        bot = _FakeBot()
        bot.fail = True
        monitor = VacancyMonitor(auth=None, preference_manager=None, bot=bot)

        sc1 = _FakeSC("series-1", children=[_FakeSC("child-1")])
        await monitor._check_series_new_children(sc1, {"name": "系列活动"})

        sc2 = _FakeSC("series-1", children=[_FakeSC("child-1"), _FakeSC("child-2")])
        await monitor._check_series_new_children(sc2, {"name": "系列活动"})
        self.assertEqual(len(bot.cards), 0)
        # child-2 未被计入已知 → 仍会被视为新子活动
        self.assertNotIn("child-2", monitor._known_children["series-1"])

        bot.fail = False
        await monitor._check_series_new_children(sc2, {"name": "系列活动"})
        self.assertEqual(len(bot.cards), 1)
        self.assertIn("child-2", monitor._known_children["series-1"])


class PollOnceIdleTest(unittest.IsolatedAsyncioTestCase):
    """_poll_once 在偏好为空/活动缺失时的可见性（空转不得静默）。"""

    async def test_no_interested_is_silent(self):
        """没有任何感兴趣活动 → 静默返回，不告警（属正常状态）。"""
        pm = _FakePM(interested_ids=[])
        monitor = VacancyMonitor(auth=None, preference_manager=pm, bot=_FakeBot())
        with patch.object(vacancy_mod.logger, "warning") as warn:
            await monitor._poll_once()
        warn.assert_not_called()
        self.assertEqual(monitor._warned_missing, set())

    async def test_missing_interested_warns_once(self):
        """感兴趣活动不在快照中 → 告警，且同一集合只报一次不刷屏。"""
        pm = _FakePM(interested_ids=["a1", "a2"])
        monitor = VacancyMonitor(auth=None, preference_manager=pm, bot=_FakeBot())
        with patch.object(monitor, "_get_monitor_targets",
                          new=AsyncMock(return_value=([], set()))):
            with patch.object(vacancy_mod.logger, "warning") as warn:
                await monitor._poll_once()
                await monitor._poll_once()
        self.assertEqual(warn.call_count, 1)
        self.assertEqual(monitor._warned_missing, {"a1", "a2"})

    async def test_found_again_resets_warning(self):
        """缺失恢复后再次缺失 → 应能重新告警。"""
        pm = _FakePM(interested_ids=["a1"])
        monitor = VacancyMonitor(auth=None, preference_manager=pm, bot=_FakeBot())
        with patch.object(vacancy_mod.logger, "warning") as warn:
            with patch.object(monitor, "_get_monitor_targets",
                              new=AsyncMock(return_value=([], set()))):
                await monitor._poll_once()          # 缺失 → 告警
            with patch.object(monitor, "_get_monitor_targets",
                              new=AsyncMock(return_value=([{"id": "a1", "name": "A", "is_series": False}], {"a1"}))):
                # 找到了：进入监测流程（auth 为 None 会抛错，被 _run 捕获；此处直接调用会抛）
                try:
                    await monitor._poll_once()
                except Exception:
                    pass
        self.assertEqual(monitor._warned_missing, set())   # 已重置


class SeriesNewChildrenTest(unittest.IsolatedAsyncioTestCase):
    """_check_series_new_children 逻辑测试。"""

    async def test_first_poll_no_notification(self):
        """首次记录不发通知。"""
        monitor = VacancyMonitor(auth=None, preference_manager=None, bot=_FakeBot())
        sc = _FakeSC("series-1", children=[
            _FakeSC("child-1", hold_time="2025-01-01 10:00"),
            _FakeSC("child-2", hold_time="2025-01-02 14:00"),
        ])
        await monitor._check_series_new_children(sc, {"name": "系列活动"})
        self.assertEqual(len(monitor._bot.cards), 0)
        self.assertEqual(monitor._known_children["series-1"], {"child-1", "child-2"})

    @patch("modules.secondclass.view.get_display_time", return_value="2025-01-02 14:00")
    async def test_new_child_sends_notification(self, _mock):
        """系列有新子活动 → 发通知。"""
        monitor = VacancyMonitor(auth=None, preference_manager=None, bot=_FakeBot())
        sc1 = _FakeSC("series-1", children=[
            _FakeSC("child-1", hold_time="2025-01-01 10:00"),
        ])
        await monitor._check_series_new_children(sc1, {"name": "系列活动"})
        sc2 = _FakeSC("series-1", children=[
            _FakeSC("child-1", hold_time="2025-01-01 10:00"),
            _FakeSC("child-2", hold_time="2025-01-02 14:00"),
        ])
        await monitor._check_series_new_children(sc2, {"name": "系列活动"})
        self.assertEqual(len(monitor._bot.cards), 1)

    async def test_false_send_result_retries_only_failed_series_child(self):
        bot = _FakeBot()
        bot.send_card = AsyncMock(side_effect=[True, False, True, True])
        monitor = VacancyMonitor(auth=None, preference_manager=None, bot=bot)
        target = {"name": "系列活动"}
        old = _FakeSC("series-1", children=[_FakeSC("child-1")])
        updated = _FakeSC("series-1", children=[
            _FakeSC("child-1"), _FakeSC("child-2"), _FakeSC("child-3"), _FakeSC("child-4"),
        ])

        await monitor._check_series_new_children(old, target)
        await monitor._check_series_new_children(updated, target)
        self.assertEqual(monitor._known_children["series-1"], {"child-1", "child-2", "child-4"})

        await monitor._check_series_new_children(updated, target)
        self.assertEqual(monitor._known_children["series-1"],
                         {"child-1", "child-2", "child-3", "child-4"})
        await monitor._check_series_new_children(updated, target)
        attempted_ids = [
            call.args[0]["elements"][1]["actions"][0]["value"]["activity_id"]
            for call in bot.send_card.await_args_list
        ]
        self.assertEqual(attempted_ids, ["child-2", "child-3", "child-4", "child-3"])


class LifecycleTest(unittest.IsolatedAsyncioTestCase):
    """start/stop 生命周期测试。"""

    def test_interval_minimum_60s(self):
        """interval_seconds 低于 60 会被提升到 60。"""
        m = VacancyMonitor(auth=None, preference_manager=None, interval_seconds=10)
        self.assertEqual(m._interval, 60)

    async def test_start_returns_message(self):
        m = VacancyMonitor(auth=None, preference_manager=None)
        msg = m.start()
        self.assertIn("启动", msg)
        self.assertTrue(m.is_running)
        m.stop()

    async def test_start_twice_idempotent(self):
        m = VacancyMonitor(auth=None, preference_manager=None)
        m.start()
        msg = m.start()
        self.assertIn("已在运行", msg)
        m.stop()

    async def test_stop_clears_state(self):
        m = VacancyMonitor(auth=None, preference_manager=None)
        m._last_apply["x"] = (1, 2)
        m._known_children["y"] = {"a"}
        m.start()
        m.stop()
        self.assertFalse(m.is_running)
        self.assertEqual(m._last_apply, {})
        self.assertEqual(m._known_children, {})


if __name__ == "__main__":
    unittest.main()

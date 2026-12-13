"""TimeFilter（没空时段）单元测试。

TimeFilter 只判断「**最小的现场参与**活动」的时间关系：
  - 跳过系列活动（is_series）：其时段是各子活动的并集，不代表实际到场时间，
    子活动会各自作为叶子活动单独判定
  - 跳过提交作品类（form=1）：没有固定现场时间
  - 跨天活动不判：接口只给首尾时刻，拿不到每天的实际上课时段，
    任何结论都是猜测（原实现压成「开始那天」，导致结论取决于起始星期几、
    且跨午夜永远判不出来）
"""

import importlib
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

_PROJECT = Path(__file__).resolve().parents[1]
if str(_PROJECT) not in sys.path:
    sys.path.insert(0, str(_PROJECT))

filters_mod = importlib.import_module("modules.secondclass.filters")
TimeFilter = filters_mod.TimeFilter

MON = datetime(2026, 9, 7)    # 周一
SUN = datetime(2026, 9, 6)    # 周日


def _act(aid, start, end, is_series=False, form="0"):
    return SimpleNamespace(
        id=aid,
        name=f"活动{aid}",
        is_series=is_series,
        data={"form": form},
        hold_time=SimpleNamespace(start=start, end=end),
    )


class TimeFilterTest(unittest.TestCase):
    def setUp(self):
        # 周一 07:00-19:00 没空；周日无没空时段
        self.tf = TimeFilter({0: [("07:00", "19:00")]})

    def _filtered_ids(self, acts):
        kept, filtered = self.tf.filter(acts)
        return {f.activity_id for f in filtered}, {a.id for a in kept}

    def test_single_day_conflict_is_filtered(self):
        """周一 10:00-12:00 落在没空时段内 → 排除。"""
        acts = [_act("a", MON.replace(hour=10), MON.replace(hour=12))]
        filtered, kept = self._filtered_ids(acts)
        self.assertEqual(filtered, {"a"})
        self.assertEqual(kept, set())

    def test_single_day_no_conflict_kept(self):
        """周一 20:00-22:00 不重叠 → 保留。"""
        acts = [_act("a", MON.replace(hour=20), MON.replace(hour=22))]
        filtered, kept = self._filtered_ids(acts)
        self.assertEqual(filtered, set())
        self.assertEqual(kept, {"a"})

    def test_day_without_busy_slots_kept(self):
        """周日没有配置没空时段 → 保留。"""
        acts = [_act("a", SUN.replace(hour=10), SUN.replace(hour=12))]
        filtered, kept = self._filtered_ids(acts)
        self.assertEqual(filtered, set())
        self.assertEqual(kept, {"a"})

    def test_series_not_filtered(self):
        """系列活动不判时间关系（其叶子子活动各自判定）。"""
        acts = [_act("s", MON.replace(hour=10), MON.replace(hour=12), is_series=True)]
        filtered, kept = self._filtered_ids(acts)
        self.assertEqual(filtered, set())
        self.assertEqual(kept, {"s"})

    def test_submit_work_not_filtered(self):
        """提交作品类（form=1）无固定现场时间 → 不判。"""
        acts = [_act("w", MON.replace(hour=10), MON.replace(hour=12), form="1")]
        filtered, kept = self._filtered_ids(acts)
        self.assertEqual(filtered, set())
        self.assertEqual(kept, {"w"})

    def test_cross_day_not_filtered(self):
        """跨天活动不判（接口给不出每天的实际上课时段）。"""
        acts = [_act("c", MON.replace(hour=9), datetime(2026, 9, 9, 17, 0))]
        filtered, kept = self._filtered_ids(acts)
        self.assertEqual(filtered, set())
        self.assertEqual(kept, {"c"})

    def test_overnight_same_start_day_not_filtered(self):
        """跨午夜（同一天起、次日结束）也不判——原实现永远判不出来。"""
        acts = [_act("o", MON.replace(hour=22), datetime(2026, 9, 8, 2, 0))]
        filtered, kept = self._filtered_ids(acts)
        self.assertEqual(filtered, set())
        self.assertEqual(kept, {"o"})

    def test_conflict_reason_mentions_weekday(self):
        """理由文本应说明是周几的哪个时段冲突。"""
        acts = [_act("a", MON.replace(hour=10), MON.replace(hour=12))]
        _, filtered = self.tf.filter(acts)
        self.assertIn("周一", filtered[0].reason)
        self.assertIn("07:00-19:00", filtered[0].reason)

    def test_disabled_when_no_schedule(self):
        """没空时段为空 → 不做任何过滤。"""
        tf = TimeFilter({})
        acts = [_act("a", MON.replace(hour=10), MON.replace(hour=12))]
        kept, filtered = tf.filter(acts)
        self.assertEqual(filtered, [])
        self.assertEqual([a.id for a in kept], ["a"])

    def test_missing_hold_time_kept(self):
        """无举办时间 → 保留（无法判定）。"""
        act = _act("a", MON.replace(hour=10), MON.replace(hour=12))
        act.hold_time = None
        filtered, kept = self._filtered_ids([act])
        self.assertEqual(filtered, set())
        self.assertEqual(kept, {"a"})


if __name__ == "__main__":
    unittest.main()


class PerActivityLockTest(unittest.IsolatedAsyncioTestCase):
    """_per_activity_lock：互斥生效，且用完清理字典（防无界增长）。"""

    async def test_lock_entry_removed_after_use(self):
        import modules.secondclass as sc_mod

        registry: dict = {}
        async with sc_mod._per_activity_lock(registry, "act-1") as acquired:
            self.assertTrue(acquired)
            self.assertIn("act-1", registry)      # 临界区内存在
        self.assertNotIn("act-1", registry)       # 退出后清理

    async def test_second_acquire_reports_not_acquired(self):
        """持锁期间再次申请 → acquired=False（由调用方返回"处理中"提示）。"""
        import asyncio

        import modules.secondclass as sc_mod

        registry: dict = {}
        async with sc_mod._per_activity_lock(registry, "act-1") as first:
            self.assertTrue(first)
            async with sc_mod._per_activity_lock(registry, "act-1") as second:
                self.assertFalse(second)          # 不进入临界区

    async def test_registry_does_not_grow_unbounded(self):
        """大量不同活动依次操作后，registry 不应残留条目。"""
        import modules.secondclass as sc_mod

        registry: dict = {}
        for i in range(50):
            async with sc_mod._per_activity_lock(registry, f"act-{i}") as acquired:
                self.assertTrue(acquired)
        self.assertEqual(registry, {})


class PipelineTimeFilterFlagTest(unittest.TestCase):
    """时间筛选只用于自动提醒；用户主动查看/报名（apply_time_filter=False）不拦截。"""

    def _pipeline(self):
        return filters_mod.ActivityFilterPipeline(
            preference_manager=None,
            time_filter=TimeFilter({0: [("07:00", "19:00")]}),
            use_time_filter=True,
        )

    def _ctx(self, apply_time_filter: bool):
        return filters_mod.FilterContext(
            latest_db=Path("/tmp/no_such_calendar.db"),
            enable_filters=True,
            apply_enrolled_filter=False,
            apply_time_filter=apply_time_filter,
        )

    def test_disabled_keeps_conflicting_activity(self):
        """apply_time_filter=False（用户主动查看/报名）→ 与没空时段冲突的活动保留。"""
        import asyncio
        acts = [_act("a", MON.replace(hour=10), MON.replace(hour=12))]
        res = asyncio.run(self._pipeline().apply(acts, self._ctx(False)))
        self.assertEqual([a.id for a in res.kept], ["a"])

    def test_enabled_default_drops_conflicting_activity(self):
        """apply_time_filter默认 True（自动提醒路径）→ 冲突活动被时间筛选裁掉。"""
        import asyncio
        acts = [_act("a", MON.replace(hour=10), MON.replace(hour=12))]
        res = asyncio.run(self._pipeline().apply(acts, self._ctx(True)))
        self.assertEqual([a.id for a in res.kept], [])

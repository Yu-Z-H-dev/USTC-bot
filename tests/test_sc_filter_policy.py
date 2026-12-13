"""筛选模式（normal / overlap）回归测试。

覆盖三件事：
1. 配置 → FilterPolicy 的映射（含非法值回退、单项覆盖、硬规则不可关）；
2. overlap 模式下筛选管线：AI 不调用、黑名单与课表不生效、已报名仍去重、
   时间重叠仍打【重】；
3. 各入口（/sc_valid 上下文、报名前课表确认、/sc_interested）确实跟随模式。
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from pyustc.young import SecondClass

import modules.secondclass as sc_mod
from modules.secondclass.db import ActivityRepository, SecondClassDB
from modules.secondclass.filters import ActivityFilterPipeline, FilterContext, TimeFilter
from modules.secondclass.policy import OVERLAP, NORMAL, policy_from
from src.config import settings as config_settings
from src.config.settings import Settings


def _mk(
    uid: str,
    name: str,
    start: datetime | None,
    end: datetime | None,
    *,
    applied: bool = False,
) -> SecondClass:
    sc = SecondClass(uid, {"id": uid})
    sc.data.clear()
    sc.data.update({
        "id": uid,
        "itemName": name,
        "itemStatus": 26,          # APPLYING（valid 状态）
        "tel": "",
        "validHour": 1.0,
        "applyNum": 3,
        "peopleNum": 100,
        "booleanRegistration": 1 if applied else 0,
        "needSignInfo": "0",
        "conceive": "",
        "itemCategory": "0",
        "st": start.strftime("%Y-%m-%d %H:%M:%S") if start else None,
        "et": end.strftime("%Y-%m-%d %H:%M:%S") if end else None,
        "form": "0",
    })
    return sc


class _FakePM:
    """只实现管线与 handler 会碰到的方法。"""

    def __init__(self, ignored=None):
        self.ignored = set(ignored or ())
        self.ai_called = 0
        self.restored_called = 0

    async def initialize(self):
        return None

    async def restore_interested(self, activities):
        self.restored_called += 1
        return activities, []

    async def get_all_ignored_ids(self):
        return set(self.ignored)

    async def ai_filter(self, activities, context, progress_cb=None):
        self.ai_called += 1
        return list(activities), [], {}


class PolicyMappingTest(unittest.TestCase):
    def test_normal_preset_all_on(self):
        p = policy_from(NORMAL)
        self.assertTrue(all((p.ai, p.interest, p.ignore, p.attitude, p.time, p.enrolled)))
        self.assertTrue(p.overlap_block)
        self.assertFalse(p.only_overlap)

    def test_overlap_preset_only_dedupe(self):
        p = policy_from(OVERLAP)
        self.assertEqual(p.mode, OVERLAP)
        self.assertFalse(p.ai)
        self.assertFalse(p.interest)
        self.assertFalse(p.ignore)
        self.assertFalse(p.attitude)
        self.assertFalse(p.time)
        # 已报名去重是「重复项」定义，overlap 模式必须保留
        self.assertTrue(p.enrolled)
        # 重叠不可报名是硬规则
        self.assertTrue(p.overlap_block)
        self.assertFalse(p.soft)

    def test_unknown_mode_falls_back_to_normal(self):
        self.assertEqual(policy_from("bogus").mode, NORMAL)
        self.assertEqual(policy_from(None).mode, NORMAL)

    def test_overrides_are_applied_and_string_bools_parsed(self):
        p = policy_from(OVERLAP, {"attitude": "true", "enrolled": "false"})
        self.assertTrue(p.attitude)
        self.assertFalse(p.enrolled)
        self.assertFalse(p.ai)

    def test_overlap_block_cannot_be_disabled(self):
        p = policy_from(OVERLAP, {"overlap_block": False})
        self.assertTrue(p.overlap_block)


class _SettingsCase(unittest.TestCase):
    """临时替换全局 settings，结束后恢复。"""

    def setUp(self):
        self._old = getattr(config_settings, "_settings", None)

    def tearDown(self):
        config_settings._settings = self._old

    def _use(self, secondclass: dict):
        config_settings.init(Settings({"secondclass": secondclass}))


class ContextFactoryTest(_SettingsCase):
    def test_overlap_mode_context(self):
        self._use({"mode": "overlap"})
        ctx = sc_mod._filter_context(Path("/nonexistent/secondclass.db"), source="valid", apply_time=False)
        self.assertEqual(ctx.policy.mode, OVERLAP)
        # 仍然进管线（要算【重】），但软筛选全关、已报名去重保留
        self.assertTrue(ctx.enable_filters)
        self.assertTrue(ctx.apply_enrolled_filter)
        self.assertFalse(ctx.allows("ai"))
        self.assertFalse(ctx.allows("interest"))
        self.assertFalse(ctx.allows("ignore"))
        self.assertFalse(ctx.allows("time"))
        self.assertTrue(ctx.allows("enrolled"))

    def test_normal_mode_context(self):
        self._use({"mode": "normal"})
        ctx = sc_mod._filter_context(Path("/nonexistent/secondclass.db"), source="valid", apply_time=False)
        self.assertTrue(ctx.allows("ai"))
        self.assertTrue(ctx.allows("ignore"))

    def test_filters_override(self):
        self._use({"mode": "overlap", "filters": {"attitude": True}})
        self.assertTrue(sc_mod.current_policy().attitude)

    def test_schedule_check_disabled_in_overlap(self):
        self._use({"mode": "overlap"})

        def _boom():
            raise AssertionError("overlap 模式不应再读取课表筛选器")

        with patch.object(sc_mod, "_ensure_pipeline", side_effect=_boom):
            self.assertIsNone(sc_mod._schedule_desc(None))

    def test_interested_handler_explains_noop(self):
        self._use({"mode": "overlap"})
        msg = asyncio.run(sc_mod.ScInterestedHandler().handle(["ai", "1"]))
        self.assertIn("overlap", msg)


class PipelineModeTest(unittest.IsolatedAsyncioTestCase):
    """同一份数据在两种模式下的筛选结果差异。"""

    async def asyncSetUp(self):
        self._tmp = TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "secondclass_20261207_000000.db"

        day = (datetime.now() + timedelta(days=2)).date()
        self.day_start = datetime.combine(day, dtime(10, 0))
        self.day_end = datetime.combine(day, dtime(12, 0))

        busy_day = day + timedelta(days=3)
        self.busy_start = datetime.combine(busy_day, dtime(14, 0))
        self.busy_end = datetime.combine(busy_day, dtime(16, 0))

        other_day = day + timedelta(days=1)

        self.activities = [
            _mk("e1", "已报名活动", self.day_start, self.day_end, applied=True),
            _mk("c_overlap", "重叠候选", self.day_start + timedelta(hours=1),
                self.day_end + timedelta(hours=1)),
            _mk("c_plain", "普通候选",
                datetime.combine(other_day, dtime(10, 0)),
                datetime.combine(other_day, dtime(12, 0))),
            _mk("c_ignored", "被忽略候选",
                datetime.combine(other_day, dtime(14, 0)),
                datetime.combine(other_day, dtime(16, 0))),
            _mk("c_busy", "课表冲突候选", self.busy_start, self.busy_end),
        ]
        await SecondClassDB(self.db_path).update_all_secondclass(self.activities)

        self.pm = _FakePM(ignored={"c_ignored"})
        self.pipeline = ActivityFilterPipeline(
            repository=ActivityRepository(),
            preference_manager=self.pm,
            time_filter=TimeFilter({busy_day.weekday(): [("14:00", "16:00")]}),
            use_time_filter=True,
        )

    async def asyncTearDown(self):
        self._tmp.cleanup()

    async def _apply(self, policy_name: str):
        ctx = FilterContext(
            latest_db=self.db_path,
            enable_filters=True,
            policy=policy_from(policy_name),
            source="test",
        )
        return await self.pipeline.apply(
            [a for a in self.activities], ctx
        )

    async def test_overlap_mode_skips_ai_ignore_and_time(self):
        result = await self._apply(OVERLAP)
        ids = [a.id for a in result.kept]
        self.assertEqual(sorted(ids), ["c_busy", "c_ignored", "c_overlap", "c_plain"])
        self.assertEqual(self.pm.ai_called, 0)
        self.assertEqual(self.pm.restored_called, 0)
        self.assertFalse(result.filtered.get("db"))
        self.assertFalse(result.filtered.get("time"))
        # 已报名仍去重
        self.assertIn("c_overlap", ids)
        self.assertNotIn("e1", ids)
        self.assertIn("c_overlap", result.overlap_reasons)
        self.assertNotIn("c_plain", result.overlap_reasons)

    async def test_normal_mode_keeps_soft_filters(self):
        result = await self._apply(NORMAL)
        ids = [a.id for a in result.kept]
        self.assertEqual(sorted(ids), ["c_overlap", "c_plain"])
        self.assertEqual(self.pm.ai_called, 1)
        self.assertTrue(result.filtered.get("db"))
        self.assertTrue(result.filtered.get("time"))
        self.assertIn("c_overlap", result.overlap_reasons)

    async def test_legacy_context_without_policy_keeps_old_behavior(self):
        ctx = FilterContext(latest_db=self.db_path, source="test")
        result = await self.pipeline.apply([a for a in self.activities], ctx)
        self.assertEqual(self.pm.ai_called, 1)
        self.assertNotIn("c_ignored", [a.id for a in result.kept])


class _FakeBot:
    def __init__(self):
        self.texts: list[str] = []

    async def send_text(self, text: str):
        self.texts.append(text)

    async def send_card(self, card):
        return None


class ValidHandlerModeTest(_SettingsCase, unittest.IsolatedAsyncioTestCase):
    """overlap 模式下 /sc valid 与 /sc valid all 必须给出同一份列表与标记。"""

    async def asyncSetUp(self):
        self._tmp = TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "secondclass_20261207_000001.db"

        day = (datetime.now() + timedelta(days=2)).date()
        start = datetime.combine(day, dtime(10, 0))
        end = datetime.combine(day, dtime(12, 0))
        await SecondClassDB(self.db_path).update_all_secondclass([
            _mk("e1", "已报名活动", start, end, applied=True),
            _mk("c_overlap", "重叠候选", start + timedelta(hours=1), end + timedelta(hours=1)),
            _mk("c_plain", "普通候选", start + timedelta(days=1), end + timedelta(days=1)),
        ])

        self.pm = _FakePM()
        self.pipeline = ActivityFilterPipeline(
            repository=ActivityRepository(),
            preference_manager=self.pm,
        )

    async def asyncTearDown(self):
        self._tmp.cleanup()

    async def _run(self, args: list[str]):
        captured: list[tuple[str, dict]] = []

        async def _capture(activities, title, **kwargs):
            captured.append((title, {
                "ids": [a.id for a in activities],
                "overlap": dict(kwargs.get("overlap_reasons") or {}),
            }))

        async def _keep_attitude(activities, **kwargs):
            return activities

        with (
            patch.multiple(sc_mod, _bot=_FakeBot(), _auth=object()),
            patch.object(sc_mod, "_get_latest_db", return_value=self.db_path),
            patch.object(sc_mod, "_ensure_pipeline", return_value=self.pipeline),
            patch.object(sc_mod, "_ensure_preferences", return_value=self.pm),
            patch.object(sc_mod, "_send_activity_cards", new=_capture),
            patch.object(sc_mod, "_filter_hidden_by_attitude", new=_keep_attitude),
            patch.object(sc_mod, "_save_displayed", new=AsyncMock()),
        ):
            handler = sc_mod.ScValidHandler()
            await handler.handle(args)
        return captured

    async def test_valid_and_all_identical_in_overlap(self):
        self._use({"mode": "overlap"})
        base = await self._run([])
        allv = await self._run(["all"])
        self.assertEqual(base, allv)
        self.assertEqual(sorted(base[0][1]["ids"]), ["c_overlap", "c_plain"])
        self.assertIn("c_overlap", base[0][1]["overlap"])
        self.assertNotIn("e1", base[0][1]["ids"])
        self.assertEqual(self.pm.ai_called, 0)

    async def test_all_still_includes_enrolled_in_normal(self):
        self._use({"mode": "normal"})
        base = await self._run([])
        allv = await self._run(["all"])
        self.assertNotEqual(base, allv)
        self.assertNotIn("e1", base[0][1]["ids"])
        self.assertIn("e1", allv[0][1]["ids"])


if __name__ == "__main__":
    unittest.main()

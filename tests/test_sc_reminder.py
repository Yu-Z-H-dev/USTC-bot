"""reminder 模块单测 — 二课开始前 N 分钟 / 结束时提醒 + 作品提交截止提醒。

覆盖：
  - 开始提醒在「提前窗口」内触发一次、随后去重不重发；
  - 结束提醒在结束约 3 分钟后触发一次；
  - 作品提交类（form=1）：截止前一天 12:00 提醒一次，且不发开始/结束提醒；
    错过提醒时刻（重启/卡顿）但截止未到要补发，已过截止不再提醒；
  - 去重状态持久化（新 ReminderState 实例读到已提醒记录）；
  - 状态过期清理。
"""

from __future__ import annotations

import asyncio
import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from modules.secondclass import reminder
from modules.secondclass.db import SecondClassDB
from modules.secondclass.reminder import ReminderScheduler, ReminderState
from pyustc.young import SecondClass


class MutableNow:
    def __init__(self, dt: datetime):
        self._dt = dt

    def __call__(self) -> datetime:
        return self._dt

    def set(self, dt: datetime) -> None:
        self._dt = dt


class FakeBot:
    def __init__(self):
        self.texts: list[str] = []
        self.cards: list[dict] = []

    async def send_text(self, text: str) -> bool:
        self.texts.append(text)
        return True

    async def send_card(self, card: dict) -> bool:
        self.cards.append(card)
        return True


def _mk_sc(
    uid: str, name: str, start: str, end: str, *,
    module_name: str | None = None, form: str = "0",
) -> SecondClass:
    sc = SecondClass(uid, {"id": uid})
    sc.data.clear()
    sc.data.update({
        "id": uid,
        "itemName": name,
        "itemStatus": 26,
        "tel": "",
        "validHour": 1.0,
        "applyNum": 5,
        "peopleNum": 100,
        "booleanRegistration": 1,
        "needSignInfo": "0",
        "conceive": "",
        "itemCategory": "0",
        "st": start,
        "et": end,
        "form": form,
        **({"module": "z", "moduleName": module_name} if module_name else {}),
    })
    return sc


async def _seed(tmp: Path, items: list[SecondClass]) -> Path:
    db_path = tmp / "secondclass_20260830_000000.db"
    await SecondClassDB(db_path).update_all_secondclass(items)
    return db_path


def _mk_form1(
    uid: str, name: str, start: str, end: str, *, is_series: bool = False
) -> SecondClass:
    """参与形式 = 提交作品（form=1）。系列活动父活动用 is_series=True。"""
    sc = _mk_sc(uid, name, start, end, form="1")
    if is_series:
        sc.data["itemCategory"] = "1"
    return sc


START = datetime(2026, 9, 13, 19, 0, 0)   # 活动开始
END = datetime(2026, 9, 13, 21, 0, 0)     # 活动结束

# 作品提交类真实数据（取自线上快照「2026秋季学期读书分享站打卡第三周」）：
#   提交期 hold_time = 09-19 11:19 → 09-26 11:19
#   提醒时刻 = 截止日的前一天 12:00 = 09-25 12:00
_FMT = "%Y-%m-%d %H:%M:%S"
F1_START = datetime(2026, 9, 19, 11, 19, 0)
F1_DEADLINE = datetime(2026, 9, 26, 11, 19, 0)
F1_REMIND_AT = datetime(2026, 9, 25, 12, 0, 0)


class ReminderSchedulerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import tempfile
        self._tmp_factory = tempfile.TemporaryDirectory()
        self.tmp: Path = Path(self._tmp_factory.name)
        self.addCleanup(self._tmp_factory.cleanup)

    def _scheduler(self, db_path, now: MutableNow, state_path=None):
        return ReminderScheduler(
            state_path=state_path or (self.tmp / "reminder_state.json"),
            latest_db_fn=lambda: db_path,
            now_fn=now,
        )

    async def test_start_and_end_fire_once_each(self):
        now = MutableNow(START - timedelta(minutes=14, seconds=30))
        bot = FakeBot()
        db_path = await _seed(self.tmp, [_mk_sc(
            "t-rm-1", "活动X", START.strftime("%Y-%m-%d %H:%M:%S"),
            END.strftime("%Y-%m-%d %H:%M:%S"), module_name="智",
        )])
        scheduler = self._scheduler(db_path, now)
        reminder.set_bot(bot)

        await scheduler.check_once()
        # 14.5 分钟前 → 触发开始提醒
        self.assertEqual(len(bot.texts), 1)
        self.assertIn("30 分钟后开始", bot.texts[0])
        self.assertEqual(len(bot.cards), 1)
        self.assertIn("即将开始", bot.cards[0]["header"]["title"]["content"])

        # 同一 tick 再查：去重，不重发
        await scheduler.check_once()
        self.assertEqual(len(bot.texts), 1)

        # 结束瞬间不提醒；结束后 3 分钟才提醒
        now.set(END + timedelta(seconds=30))
        await scheduler.check_once()
        self.assertEqual(len(bot.texts), 1)

        now.set(END + timedelta(minutes=3, seconds=30))
        await scheduler.check_once()
        self.assertEqual(len(bot.texts), 2)
        self.assertIn("已结束约 3 分钟", bot.texts[1])
        self.assertIn("二课已结束", bot.cards[1]["header"]["title"]["content"])
        self.assertIn("智", json.dumps(bot.cards[1], ensure_ascii=False))

        # 再查：去重
        await scheduler.check_once()
        self.assertEqual(len(bot.texts), 2)

    async def test_end_reminder_uses_fresh_time(self):
        """守望者拿到的新结束时间要覆盖快照里的旧值（含正文时间）。"""
        now = MutableNow(datetime(2026, 9, 13, 20, 14, 30))
        db_path = await _seed(self.tmp, [_mk_sc(
            "t-rm-fresh", "活动F", START.strftime("%Y-%m-%d %H:%M:%S"),
            END.strftime("%Y-%m-%d %H:%M:%S"),
        )])
        bot = FakeBot()
        reminder.set_bot(bot)
        fresh_end = datetime(2026, 9, 13, 20, 11, 0)
        scheduler = ReminderScheduler(
            state_path=self.tmp / "fresh_state.json",
            latest_db_fn=lambda: db_path,
            now_fn=now,
            fresh_time_fn=lambda _iid: (START, fresh_end),
        )

        await scheduler.check_once()

        self.assertEqual(len(bot.texts), 1)
        self.assertIn("20:11", bot.texts[0])       # 正文用实时时间
        self.assertNotIn("21:00", bot.texts[0])    # 不能再用快照旧值

    async def test_end_reminder_skipped_when_watcher_just_spoke(self):
        """守望者 15 分钟内已推过窗口关闭，reminder 不再补一条重复的"已结束"。"""
        now = MutableNow(END + timedelta(minutes=3, seconds=30))
        bot = FakeBot()
        db_path = await _seed(self.tmp, [_mk_sc(
            "t-rm-skip", "活动S", START.strftime("%Y-%m-%d %H:%M:%S"),
            END.strftime("%Y-%m-%d %H:%M:%S"),
        )])
        reminder.set_bot(bot)
        scheduler = ReminderScheduler(
            state_path=self.tmp / "skip_state.json",
            latest_db_fn=lambda: db_path,
            now_fn=now,
            fresh_time_fn=lambda _iid: (START, END),
            recent_event_fn=lambda _iid: now(),
        )

        await scheduler.check_once()

        self.assertEqual(bot.texts, [])


    async def test_end_reminder_not_suppressed_by_pre_end_watch_event(self):
        """结束前的窗口预警不能吞掉结束后 3 分钟的签退提醒。"""
        now = MutableNow(END + timedelta(minutes=3, seconds=30))
        bot = FakeBot()
        db_path = await _seed(self.tmp, [_mk_sc(
            "t-rm-pre", "活动P", START.strftime("%Y-%m-%d %H:%M:%S"),
            END.strftime("%Y-%m-%d %H:%M:%S"),
        )])
        reminder.set_bot(bot)
        scheduler = ReminderScheduler(
            state_path=self.tmp / "pre_state.json",
            latest_db_fn=lambda: db_path,
            now_fn=now,
            fresh_time_fn=lambda _iid: (START, END),
            recent_event_fn=lambda _iid: END - timedelta(minutes=3),
        )

        await scheduler.check_once()

        self.assertEqual(len(bot.texts), 1)
        self.assertIn("已结束约 3 分钟", bot.texts[0])

    async def test_state_persists_across_scheduler_instances(self):
        now = MutableNow(START - timedelta(minutes=10))
        db_path = await _seed(self.tmp, [_mk_sc("t-rm-2", "活动Y", START.strftime("%Y-%m-%d %H:%M:%S"), END.strftime("%Y-%m-%d %H:%M:%S"))])
        state_path = self.tmp / "reminder_state.json"
        bot = FakeBot()
        reminder.set_bot(bot)

        await self._scheduler(db_path, now, state_path).check_once()
        self.assertEqual(len(bot.texts), 1)

        # 新建调度器（模拟进程重启），同时间点不应重发
        bot2 = FakeBot()
        reminder.set_bot(bot2)
        await self._scheduler(db_path, now, state_path).check_once()
        self.assertEqual(bot2.texts, [])

        # 状态文件确实落盘
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertIn("t-rm-2", raw.get("start", {}))

    async def test_prune_removes_stale_entries(self):
        # 9/10 触发记录，9/20 清理：gone-1 已不在报名列表且超期 → 删；keep-1 在报名列表 → 留
        st = ReminderState(self.tmp / "state.json", now_fn=lambda: datetime(2026, 9, 10))
        st.mark_fired("gone-1", "start")
        st.mark_fired("keep-1", "start")
        st.save()

        st2 = ReminderState(self.tmp / "state.json", now_fn=lambda: datetime(2026, 9, 20))
        st2.prune(keep_activity_ids={"keep-1"})
        self.assertFalse(st2.already_fired("gone-1", "start"))
        self.assertTrue(st2.already_fired("keep-1", "start"))


class SubmitReminderTest(unittest.IsolatedAsyncioTestCase):
    """作品提交类：窗口开启前 12h、截止前 12h 各提醒一次（规格 §8）。

    与现场参与类的差别：不发「活动即将开始 / 结束」提醒，也不按 tick 窗口判定
    （错过时刻但要截止未到就补发）。
    """

    def setUp(self):
        import tempfile
        self._tmp_factory = tempfile.TemporaryDirectory()
        self.tmp: Path = Path(self._tmp_factory.name)
        self.addCleanup(self._tmp_factory.cleanup)

    def _scheduler(self, db_path, now: MutableNow, state_path=None):
        return ReminderScheduler(
            state_path=state_path or (self.tmp / "reminder_state.json"),
            latest_db_fn=lambda: db_path,
            now_fn=now,
        )

    async def _run(self, now, items, state_path=None, ticks=1):
        bot = FakeBot()
        reminder.set_bot(bot)
        db_path = await _seed(self.tmp, items)
        scheduler = self._scheduler(db_path, now, state_path)
        for _ in range(ticks):
            await scheduler.check_once()
        return bot

    @staticmethod
    def _item(uid="t-sub", is_series=False):
        return _mk_form1(
            uid, "读书分享站打卡第三周",
            F1_START.strftime(_FMT), F1_DEADLINE.strftime(_FMT),
            is_series=is_series,
        )

    START_REMIND = F1_START - timedelta(hours=12)
    END_REMIND = F1_DEADLINE - timedelta(hours=12)

    def test_advance_is_12_hours(self):
        self.assertEqual(reminder.SUBMIT_ADVANCE, timedelta(hours=12))

    async def test_fires_12h_before_window_start(self):
        bot = await self._run(
            MutableNow(self.START_REMIND + timedelta(seconds=30)),
            [self._item("t-sub-1")],
        )
        self.assertEqual(len(bot.texts), 1)
        self.assertIn("作品提交即将开启", bot.texts[0])
        self.assertEqual(len(bot.cards), 1)
        self.assertIn("作品提交", bot.cards[0]["header"]["title"]["content"])

    async def test_not_fire_before_window(self):
        bot = await self._run(
            MutableNow(self.START_REMIND - timedelta(minutes=1)),
            [self._item("t-sub-2")],
        )
        self.assertEqual(bot.texts, [])
        self.assertEqual(bot.cards, [])

    async def test_fires_12h_before_deadline(self):
        bot = await self._run(
            MutableNow(self.END_REMIND + timedelta(seconds=30)),
            [self._item("t-sub-3")],
        )
        self.assertEqual(len(bot.texts), 1)
        self.assertIn("作品提交即将截止", bot.texts[0])

    async def test_each_fires_once_and_persists(self):
        state_path = self.tmp / "reminder_state.json"
        items = [self._item("t-sub-4")]

        bot1 = await self._run(
            MutableNow(self.START_REMIND + timedelta(seconds=30)),
            items, state_path=state_path,
        )
        self.assertEqual(len(bot1.texts), 1)

        bot2 = await self._run(
            MutableNow(self.END_REMIND + timedelta(seconds=30)),
            items, state_path=state_path,
        )
        self.assertEqual(len(bot2.texts), 1)
        self.assertIn("即将截止", bot2.texts[0])

        # 模拟重启后同一时刻：两条都不重发
        bot3 = await self._run(
            MutableNow(self.END_REMIND + timedelta(seconds=30)),
            items, state_path=state_path,
        )
        self.assertEqual(bot3.texts, [])

        raw = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertIn("t-sub-4", raw.get("submit_start", {}))
        self.assertIn("t-sub-4", raw.get("submit_end", {}))

    async def test_catches_up_missed_reminder(self):
        """机器人晚于「截止前 12h」才起来，但截止未到 → 补发。"""
        bot = await self._run(
            MutableNow(F1_DEADLINE - timedelta(hours=2)),
            [self._item("t-sub-5")],
        )
        self.assertEqual(len(bot.texts), 1)
        self.assertIn("即将截止", bot.texts[0])

    async def test_no_fire_after_deadline(self):
        bot = await self._run(
            MutableNow(F1_DEADLINE + timedelta(minutes=1)),
            [self._item("t-sub-6")],
        )
        self.assertEqual(bot.texts, [])

    async def test_submit_work_gets_submit_reminder_not_start_reminder(self):
        """开始前 15 分钟落在 12h 窗口内：发「提交即将开启」，不发「活动即将开始」。"""
        bot = await self._run(
            MutableNow(F1_START - timedelta(minutes=15)),
            [self._item("t-sub-7")],
        )
        self.assertEqual(len(bot.texts), 1)
        self.assertIn("作品提交即将开启", bot.texts[0])
        self.assertNotIn("即将开始", bot.texts[0].replace("即将开启", ""))

    async def test_missing_hold_time_is_skipped(self):
        sc = self._item("t-sub-8")
        sc.data["et"] = None
        bot = await self._run(MutableNow(self.START_REMIND + timedelta(seconds=30)), [sc])
        self.assertEqual(bot.texts, [])
        self.assertEqual(bot.cards, [])

    async def test_series_parent_not_reminded(self):
        bot = await self._run(
            MutableNow(self.START_REMIND + timedelta(seconds=30)),
            [self._item("t-sub-9", is_series=True)],
        )
        self.assertEqual(bot.texts, [])


if __name__ == "__main__":
    unittest.main()

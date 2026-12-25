"""冲突/占位计算与补位轮询器测试。

对应规格 §6（占位口径）与 §7（补位轮询）。
"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pyustc.young import SecondClass
from pyustc.young.second_class import Status

import modules.secondclass as sc
from modules.secondclass.conflict import (
    Occupied,
    find_conflict,
    is_same_day,
    load_occupancy,
    parse_hold,
)
from modules.secondclass.enroll_queue import AUTO, REMIND, CONFIRMED, DEAD, EXPIRED, WAITING, EnrollQueueStore, QueueItem
from modules.secondclass.enroll_service import Conflict as EnrollConflict, EnrollOutcome, EnrollStatus
from modules.secondclass.enroll_watcher import EnrollWatcher

NOW = datetime(2026, 11, 1, 12, 0, 0)


def _act(
    aid: str,
    name: str = "活动",
    *,
    hold: tuple[str, str] | None = ("2026-11-01 19:00:00", "2026-11-01 21:00:00"),
    apply_end: str | None = "2026-11-01 18:00:00",
    applied: bool = False,
    apply_num: int = 5,
    limit: int = 100,
) -> SecondClass:
    data = {
        "itemName": name,
        "itemStatus": Status.APPLYING.code,
        "itemCategory": "0",
        "module": "1",
        "moduleName": "创新创业",
        "bussinessDeptName": "测试部门",
        "validHour": 2,
        "applyNum": apply_num,
        "peopleNum": limit,
        "booleanRegistration": 1 if applied else 0,
        "needSignInfo": "0",
        "conceive": "",
        "description": "",
    }
    if hold:
        data["st"], data["et"] = hold
    if apply_end:
        data["applySt"] = "2026-10-01 00:00:00"
        data["applyEt"] = apply_end
    obj = SecondClass(aid, data=data)
    obj.data = data  # 绕开 pyustc 按 id 的单例缓存
    return obj


class ParseTest(unittest.TestCase):
    def test_parse_hold(self) -> None:
        start, end = parse_hold('{"start": "2026-11-01 19:00:00", "end": "2026-11-01 21:00:00"}')
        self.assertEqual(start, datetime(2026, 11, 1, 19))
        self.assertEqual(end, datetime(2026, 11, 1, 21))

    def test_parse_hold_invalid(self) -> None:
        self.assertIsNone(parse_hold(None))
        self.assertIsNone(parse_hold("not json"))
        self.assertIsNone(parse_hold('{"end": "2026-11-01 21:00:00"}'))
        self.assertIsNone(parse_hold("[]"))

    def test_same_day(self) -> None:
        self.assertTrue(is_same_day(datetime(2026, 11, 1, 1), datetime(2026, 11, 1, 23)))
        self.assertFalse(is_same_day(datetime(2026, 11, 1, 23), datetime(2026, 11, 2, 1)))


class OccupancyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "snap.db"
        conn = sqlite3.connect(self.db)
        conn.execute("""
            CREATE TABLE all_secondclass (
                id TEXT, name TEXT, hold_time TEXT, is_series INTEGER,
                participation_form INTEGER, applied INTEGER
            )
        """)
        rows = [
            # 正常已报名
            ("e1", "羽毛球赛", '{"start": "2026-11-01 18:00:00", "end": "2026-11-01 20:00:00"}', 0, 0, 1),
            # 系列容器 → 不参与
            ("s1", "系列", '{"start": "2026-11-01 18:00:00", "end": "2026-11-01 20:00:00"}', 1, 0, 1),
            # 提交作品 → 不参与
            ("f1", "打卡", '{"start": "2026-11-01 18:00:00", "end": "2026-11-01 20:00:00"}', 0, 1, 1),
            # 跨天 → 不参与
            ("c1", "跨天", '{"start": "2026-11-01 18:00:00", "end": "2026-11-02 20:00:00"}', 0, 0, 1),
            # 很久以前已结束 → 不占位
            ("old", "旧活动", '{"start": "2026-10-01 18:00:00", "end": "2026-10-01 20:00:00"}', 0, 0, 1),
            # 未报名（即使标了想去）→ 不占位
            ("w1", "想去未报上", '{"start": "2026-11-01 15:00:00", "end": "2026-11-01 16:00:00"}', 0, 0, 0),
            # 未报名 → 不占位
            ("n1", "路人", '{"start": "2026-11-01 15:00:00", "end": "2026-11-01 16:00:00"}', 0, 0, 0),
        ]
        conn.executemany("INSERT INTO all_secondclass VALUES (?,?,?,?,?,?)", rows)
        conn.commit()
        conn.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_filters_only_enrolled(self) -> None:
        occupied = load_occupancy(self.db, want_ids={"w1"}, now=NOW)
        ids = {o.activity_id for o in occupied}
        self.assertEqual(ids, {"e1"})
        self.assertEqual({o.source for o in occupied}, {"enrolled"})

    def test_missing_db_is_safe(self) -> None:
        self.assertEqual(load_occupancy(Path("/nonexistent.db"), now=NOW), [])


class WantDoesNotOccupyTest(unittest.IsolatedAsyncioTestCase):
    """“想去”只是兴趣态度，不占位；占位只认真实已报名。"""

    async def asyncSetUp(self) -> None:
        import modules.secondclass as sc
        from modules.secondclass.attitude import AttitudeStore
        from unittest.mock import patch

        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.db = base / "snap.db"

        conn = sqlite3.connect(self.db)
        conn.execute(
            "CREATE TABLE all_secondclass ("
            " id TEXT, name TEXT, hold_time TEXT, is_series INTEGER,"
            " participation_form INTEGER, applied INTEGER)"
        )
        # 两个同一天、同一时段、都没报上的活动。
        # 日期取 2099 是刻意的：load_occupancy 会丢掉「结束超过 1 天」的活动，
        # 用具体年份的日期会让这个测试随时间失效（2026-11-04 的活动在 11-07
        # 就跑不过了）。
        conn.executemany(
            "INSERT INTO all_secondclass VALUES (?,?,?,?,?,?)",
            [
                ("ai1", "AI 觉得不错", '{"start": "2099-11-04 16:00:00", "end": "2099-11-04 17:00:00"}', 0, 0, 0),
                ("u1", "我亲手标的", '{"start": "2099-11-04 16:00:00", "end": "2099-11-04 17:30:00"}', 0, 0, 0),
            ],
        )
        conn.commit()
        conn.close()

        self.store = AttitudeStore(base / "prefs.db")
        await self.store.initialize()

        class _FakePM:
            attitude_store = self.store

        self._sc = sc
        self._patches = [
            patch.object(sc, "_get_latest_db", return_value=self.db),
            patch.object(sc, "_ensure_preferences", return_value=_FakePM()),
        ]
        for p in self._patches:
            p.start()

    async def asyncTearDown(self) -> None:
        for p in self._patches:
            p.stop()
        self._tmp.cleanup()

    def _target(self) -> SecondClass:
        return _act("u1", "我亲手标的",
                    hold=("2099-11-04 16:00:00", "2099-11-04 17:30:00"))

    async def test_ai_want_alone_does_not_block(self) -> None:
        """只有 AI 判的 want → 不构成冲突（这是原来锁死的根因）。"""
        from modules.secondclass.attitude import WANT

        await self.store.set_ai("ai1", WANT, "AI 觉得不错")
        self.assertIsNone(await self._sc._find_conflict_for(self._target()))

    async def test_user_want_does_not_block(self) -> None:
        """用户亲手标 want 也不再占位。"""
        from modules.secondclass.attitude import WANT

        await self.store.set_user("ai1", WANT)
        self.assertIsNone(await self._sc._find_conflict_for(self._target()))

    async def test_user_want_not_occupying_when_ai_skip(self) -> None:
        from modules.secondclass.attitude import SKIP, WANT

        await self.store.set_ai("ai1", SKIP, "不感兴趣")
        await self.store.set_user("ai1", WANT)
        self.assertIsNone(await self._sc._find_conflict_for(self._target()))


class FindConflictTest(unittest.TestCase):
    def test_overlap_same_day(self) -> None:
        act = _act("x1", hold=("2026-11-01 19:00:00", "2026-11-01 21:00:00"))
        occupied = [Occupied("e1", "羽毛球赛", datetime(2026, 11, 1, 18), datetime(2026, 11, 1, 20))]
        conflict = find_conflict(act, occupied)
        self.assertIsNotNone(conflict)
        self.assertEqual(conflict.activity_name, "羽毛球赛")
        self.assertIn("11-01 19:00", conflict.window)

    def test_no_overlap(self) -> None:
        act = _act("x2", hold=("2026-11-01 21:00:00", "2026-11-01 22:00:00"))
        occupied = [Occupied("e1", "羽毛球赛", datetime(2026, 11, 1, 18), datetime(2026, 11, 1, 20))]
        self.assertIsNone(find_conflict(act, occupied))

    def test_different_day_not_conflict(self) -> None:
        act = _act("x3", hold=("2026-11-02 19:00:00", "2026-11-02 21:00:00"))
        occupied = [Occupied("e1", "羽毛球赛", datetime(2026, 11, 1, 18), datetime(2026, 11, 1, 20))]
        self.assertIsNone(find_conflict(act, occupied))

    def test_self_is_ignored(self) -> None:
        act = _act("x4")
        occupied = [Occupied("x4", "自己", datetime(2026, 11, 1, 19), datetime(2026, 11, 1, 21))]
        self.assertIsNone(find_conflict(act, occupied))

    def test_cross_day_activity_not_judged(self) -> None:
        act = _act("x5", hold=("2026-11-01 19:00:00", "2026-11-02 21:00:00"))
        occupied = [Occupied("e1", "羽毛球赛", datetime(2026, 11, 1, 18), datetime(2026, 11, 1, 20))]
        self.assertIsNone(find_conflict(act, occupied))


class FakeService:
    def __init__(self, outcome: EnrollOutcome):
        self.outcome = outcome
        self.calls = 0

    async def attempt(self, activity):
        self.calls += 1
        return self.outcome


class WatcherTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.queue = EnrollQueueStore(Path(self._tmp.name) / "q.db")
        await self.queue.initialize()
        self.messages: list[str] = []

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    def _watcher(self, activity, outcome, *, now=NOW):
        async def fetch(_aid):
            return activity

        async def notify(text):
            self.messages.append(text)

        self.service = FakeService(outcome)
        return EnrollWatcher(
            self.queue, fetch, self.service, notify, now_fn=lambda: now
        )

    async def test_slot_open_enrolls(self) -> None:
        await self.queue.add("a1", mode=AUTO)
        watcher = self._watcher(
            _act("a1"), EnrollOutcome(EnrollStatus.OK, "活动", "✅ 已报名《活动》")
        )
        messages = await watcher.poll_once()

        self.assertEqual(len(messages), 1)
        self.assertIn("已自动报名成功", messages[0])
        self.assertEqual((await self.queue.get("a1")).state, CONFIRMED)

    async def test_legacy_queue_migration_does_not_authorize(self) -> None:
        path = Path(self._tmp.name) / "legacy.db"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE enroll_queue (activity_id TEXT PRIMARY KEY, state TEXT,"
                       "reason TEXT, conflict_id TEXT, added_at INTEGER, last_try_at INTEGER,"
                       "tries INTEGER DEFAULT 0, notified_at INTEGER, notice_key TEXT)")
            db.execute("INSERT INTO enroll_queue (activity_id,state,reason,added_at) VALUES (?,?,?,?)",
                       ("a1", WAITING, "full", 100))
        self.queue = EnrollQueueStore(path)
        watcher = self._watcher(_act("a1"), EnrollOutcome(EnrollStatus.OK, "活动", "x"))
        await watcher.poll_once()
        self.assertEqual(self.service.calls, 0)
        self.assertEqual((await self.queue.get("a1")).mode, "legacy")
        await self.queue.add("a1", mode=AUTO)
        await watcher.poll_once()
        self.assertEqual(self.service.calls, 1)

    async def test_remind_only_retries_delivery_never_submits(self) -> None:
        await self.queue.add("a1", mode=REMIND)
        watcher = self._watcher(_act("a1"), EnrollOutcome(EnrollStatus.OK, "活动", "x"))

        async def notify(text):
            self.messages.append(text)
            return len(self.messages) > 1

        watcher._notify = notify
        await watcher.poll_once()
        self.assertEqual((await self.queue.get("a1")).state, WAITING)
        await watcher.poll_once()
        await watcher.poll_once()
        self.assertEqual(self.service.calls, 0)
        self.assertEqual(len(self.messages), 2)
        self.assertIn("未自动报名", self.messages[0])
        self.assertEqual((await self.queue.get("a1")).state, CONFIRMED)

    async def test_queue_from_other_account_is_not_processed(self) -> None:
        await self.queue.add("a1", mode=AUTO, owner="other")
        watcher = self._watcher(_act("a1"), EnrollOutcome(EnrollStatus.OK, "活动", "x"))
        await watcher.poll_once()
        self.assertEqual(self.service.calls, 0)

    async def test_revoked_between_listing_and_lock_is_not_processed(self) -> None:
        await self.queue.add("a1", mode=AUTO)
        watcher = self._watcher(_act("a1"), EnrollOutcome(EnrollStatus.OK, "活动", "x"))

        @asynccontextmanager
        async def lock(activity_id):
            await self.queue.remove(activity_id)
            yield True

        watcher._activity_lock = lock
        await watcher.poll_once()
        self.assertEqual(self.service.calls, 0)

    async def test_still_full_does_nothing(self) -> None:
        await self.queue.add("a1", mode=AUTO)
        watcher = self._watcher(
            _act("a1", apply_num=100, limit=100),
            EnrollOutcome(EnrollStatus.FULL, "活动", "满"),
        )
        messages = await watcher.poll_once()

        self.assertEqual(messages, [])
        self.assertEqual(self.service.calls, 0, "满员时不应调用报名服务")
        self.assertEqual((await self.queue.get("a1")).state, WAITING)

    async def test_conflict_notifies_once_and_waits(self) -> None:
        await self.queue.add("a1", mode=AUTO)
        outcome = EnrollOutcome(
            EnrollStatus.CONFLICT, "活动", "冲突",
            conflict=EnrollConflict("e1", "羽毛球赛", "11-01 19:00~21:00"),
        )
        watcher = self._watcher(_act("a1"), outcome)

        first = await watcher.poll_once()
        second = await watcher.poll_once()

        self.assertEqual(len(first), 1)
        self.assertIn("羽毛球赛", first[0])
        self.assertEqual(second, [], "同一冲突不得重复提醒")
        self.assertEqual((await self.queue.get("a1")).state, WAITING)

    async def test_expired_stops_monitoring(self) -> None:
        await self.queue.add("a1", mode=AUTO)
        expired = _act("a1", apply_end="2026-11-01 10:00:00")  # 已过截止
        watcher = self._watcher(expired, EnrollOutcome(EnrollStatus.OK, "活动", "x"))

        first = await watcher.poll_once()
        second = await watcher.poll_once()

        self.assertEqual(len(first), 1)
        self.assertIn("已截止", first[0])
        self.assertEqual(second, [])
        self.assertEqual((await self.queue.get("a1")).state, EXPIRED)

    async def test_already_applied_closes_silently(self) -> None:
        await self.queue.add("a1", mode=AUTO)
        watcher = self._watcher(
            _act("a1", applied=True), EnrollOutcome(EnrollStatus.OK, "活动", "x")
        )
        messages = await watcher.poll_once()

        self.assertEqual(messages, [])
        self.assertEqual((await self.queue.get("a1")).state, CONFIRMED)

    async def test_missing_activity_tolerates_transient_failures(self) -> None:
        """单次拉不到不等于活动没了：连续 3 次才判 dead。"""
        await self.queue.add("a1", mode=AUTO)
        watcher = self._watcher(None, EnrollOutcome(EnrollStatus.OK, "活动", "x"))

        await watcher.poll_once()
        self.assertEqual((await self.queue.get("a1")).state, WAITING)
        await watcher.poll_once()
        self.assertEqual((await self.queue.get("a1")).state, WAITING)

        await watcher.poll_once()
        self.assertEqual((await self.queue.get("a1")).state, DEAD)

    async def test_missing_counter_resets_when_fetch_succeeds(self) -> None:
        """中间成功拉到一次，连续失败计数要清零。"""
        await self.queue.add("a1", mode=AUTO)
        results = [None, None, _act("a1", apply_num=100, limit=100), None, None]
        calls = {"n": 0}

        async def fetch(_aid):
            value = results[calls["n"]] if calls["n"] < len(results) else None
            calls["n"] += 1
            return value

        async def notify(text):
            self.messages.append(text)

        watcher = EnrollWatcher(
            self.queue, fetch,
            FakeService(EnrollOutcome(EnrollStatus.FULL, "活动", "满")),
            notify, now_fn=lambda: NOW,
        )
        for _ in range(5):
            await watcher.poll_once()

        self.assertEqual(
            (await self.queue.get("a1")).state, WAITING,
            "2 次失败 → 成功 → 2 次失败，累计从没到过 3 次",
        )

    async def test_schedule_conflict_notifies_once(self) -> None:
        await self.queue.add("a1", mode=AUTO)
        outcome = EnrollOutcome(
            EnrollStatus.SCHEDULE_CONFLICT, "活动", "⚠️ 与上课时段重叠"
        )
        watcher = self._watcher(_act("a1"), outcome)
        first = await watcher.poll_once()
        second = await watcher.poll_once()

        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual((await self.queue.get("a1")).state, WAITING)

    async def test_unknown_submission_result_stops_automatic_retries(self) -> None:
        await self.queue.add("a1", mode=AUTO)
        outcome = EnrollOutcome(EnrollStatus.NETWORK_ERROR, "活动", "❌ 接口异常")
        watcher = self._watcher(_act("a1"), outcome)
        first = await watcher.poll_once()
        second = await watcher.poll_once()

        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        item = await self.queue.get("a1")
        self.assertEqual(item.tries, 1)
        self.assertEqual(item.state, DEAD)
        self.assertIn("核对官方报名记录", first[0])


class EnrollmentConcurrencyTest(unittest.IsolatedAsyncioTestCase):
    async def _run_concurrent(self, *, revoke_queued=False, automatic_first=False, overlaps=True):
        future = datetime.now() + timedelta(days=2)

        def at(hour):
            return future.replace(hour=hour, minute=0, second=0).strftime("%Y-%m-%d %H:%M:%S")

        deadline = at(17)
        manual = _act("manual", "manual", hold=(at(19), at(21)), apply_end=deadline)
        queued_hold = (at(19), at(21)) if overlaps else (at(21), at(23))
        queued = _act("queued", "queued", hold=queued_hold, apply_end=deadline)
        first = queued if automatic_first else manual
        active = QueueItem(queued.id, WAITING, mode=AUTO, owner="test-owner")
        first_submitted, allow_finish, listed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        submitted = []

        def get(activity_id):
            return active if activity_id == queued.id else None

        def waiting():
            listed.set()
            return [active]

        def remove(_activity_id):
            nonlocal active
            active = None

        async def apply(activity, **_):
            submitted.append(activity.id)
            if activity is first:
                first_submitted.set()
                await allow_finish.wait()
            return True

        queue = SimpleNamespace(list_waiting=AsyncMock(side_effect=waiting), get=AsyncMock(side_effect=get),
                                record_try=AsyncMock(), update_state=AsyncMock(), mark_notified=AsyncMock(),
                                remove=AsyncMock(side_effect=remove))
        auth = SimpleNamespace(username="test-owner", create_youth_service=AsyncMock(
            return_value=SimpleNamespace(__aexit__=AsyncMock()),
        ))
        bot = SimpleNamespace(send_text=AsyncMock(return_value=True))
        tasks = []
        with patch.object(sc, "_auth", auth), patch.object(sc, "_bot", bot), \
                patch.object(sc, "_enroll_watcher", None), patch.object(sc, "_ensure_enroll_queue", return_value=queue), \
                patch.object(sc, "_confirmed_occupancy", {}), \
                patch.object(sc, "_get_latest_db", return_value=None), \
                patch.object(sc, "_calendar_enabled", return_value=False), \
                patch.object(sc, "_schedule_desc", return_value=None), \
                patch.object(sc, "_fetch_activity", AsyncMock(side_effect={manual.id: manual, queued.id: queued}.__getitem__)), \
                patch.object(SecondClass, "apply", autospec=True, side_effect=apply):
            watcher = sc._ensure_watcher()
            try:
                def manual_action():
                    return sc._card_join(manual.id, manual.name)

                if automatic_first:
                    tasks.append(asyncio.create_task(watcher.poll_once()))
                    await asyncio.wait_for(first_submitted.wait(), 2)
                    tasks.append(asyncio.create_task(manual_action()))
                    if revoke_queued:
                        result = await sc.ScQueueHandler().handle(["remove", queued.id])
                        self.assertIn("未执行", result)
                        queue.remove.assert_not_awaited()
                else:
                    tasks.append(asyncio.create_task(manual_action()))
                    await asyncio.wait_for(first_submitted.wait(), 2)
                    tasks.append(asyncio.create_task(watcher.poll_once()))
                    await asyncio.wait_for(listed.wait(), 2)
                    if revoke_queued:
                        result = await sc.ScQueueHandler().handle(["remove", queued.id])
                        self.assertIn("已停止", result)
                        queue.remove.assert_awaited_once_with(queued.id)
                await asyncio.sleep(0)  # allow the second operation to reach the shared write gate
                self.assertEqual(submitted, [first.id])
                allow_finish.set()
                await asyncio.gather(*tasks)
                expected = [first.id] if overlaps else [manual.id, queued.id]
                self.assertEqual(submitted, expected)
                if overlaps and (not revoke_queued or automatic_first):
                    self.assertTrue(any("时间冲突" in call.args[0] for call in bot.send_text.await_args_list))
            finally:
                allow_finish.set()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_manual_success_blocks_overlapping_auto_without_snapshot(self) -> None:
        await self._run_concurrent()

    async def test_auto_success_blocks_overlapping_manual_while_revoke_reports_busy(self) -> None:
        await self._run_concurrent(automatic_first=True, revoke_queued=True)

    async def test_revoke_while_waiting_for_another_activity_prevents_submission(self) -> None:
        await self._run_concurrent(revoke_queued=True)

    async def test_non_overlapping_activities_can_both_succeed_serially(self) -> None:
        await self._run_concurrent(overlaps=False)


if __name__ == "__main__":
    unittest.main()

"""飞书日历同步单元测试。

覆盖 calendar.py 的业务入口与 calendar_store.py 的映射表：
  * ensure_calendar_event：幂等（已有 event_id 不重复建）、pending 回填、无时间跳过、无 user_id 跳过
  * remove_calendar_event：按 event_id 删除并清映射、无 event_id 也清映射
  * reconcile_calendar：补建缺失、删除过期、孤儿日程不处理
  * _share_event 走 user_id_type=open_id（关键回归：曾误用 user_id 导致 99991672）
  * CalendarStore：pending → set_event、remove、原子持久化
"""

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

_PROJECT = Path(__file__).resolve().parents[1]
if str(_PROJECT) not in sys.path:
    sys.path.insert(0, str(_PROJECT))

from modules.secondclass import calendar as calendar_mod          # noqa: E402
from modules.secondclass.calendar_store import CalendarStore      # noqa: E402

ensure_calendar_event = calendar_mod.ensure_calendar_event
remove_calendar_event = calendar_mod.remove_calendar_event
reconcile_calendar = calendar_mod.reconcile_calendar
update_calendar_event = calendar_mod.update_calendar_event


def _make_sc(aid="act_1", name="测试活动", with_time=True, submit_work=False):
    data = {"itemStatus": 2, "placeInfo": "东区体育馆"}
    if submit_work:
        data["form"] = "1"
    else:
        data["form"] = "0"
    sc = SimpleNamespace(
        id=aid,
        name=name,
        data=data,
        module=None,
        department=None,
        valid_hour=2.0,
    )
    if with_time:
        start = datetime(2026, 9, 5, 14, 0, 0)
        sc.hold_time = SimpleNamespace(start=start, end=start + timedelta(hours=2))
        sc.apply_time = SimpleNamespace(start=start, end=start + timedelta(hours=2))
    else:
        sc.hold_time = None
        sc.apply_time = None
    return sc


class _FakeService:
    """替换 _CalendarService：记录调用、返回预设结果，不真实发请求。"""

    def __init__(self):
        self.created = []          # 记录 create_event_from_secondclass 调用的 (user_id, sc.id)
        self.deleted = []          # 记录 delete_event 的 event_id
        self.updated = []          # 记录 update_event_from_secondclass 的 (event_id, sc.id)
        self.ensure_results = []   # 排队返回的 create 结果
        self.delete_results = []   # 排队返回的 delete 结果
        self.update_results = []   # 排队返回的 update 结果
        self.fail_create = False
        self.fail_update = False
        self.shared = []          # 记录 _share_event 的 (user_id, event_id)
        self.fail_share = False

    async def _get_token(self):
        return "tok"

    async def _share_event(self, user_id, event_id, token=None):
        self.shared.append((user_id, event_id))
        if self.fail_share:
            return False
        return True

    async def create_event_from_secondclass(self, user_id, sc):
        self.created.append((user_id, sc.id))
        if self.fail_create:
            return {"code": 1, "msg": "mock fail"}
        return {
            "code": 0,
            "data": {"event": {"event_id": f"evt_{sc.id}"}},
            "invite_sent": True,
        }

    async def delete_event(self, event_id):
        self.deleted.append(event_id)
        result = self.delete_results.pop(0) if self.delete_results else {"code": 0}
        return result

    async def update_event_from_secondclass(self, event_id, sc):
        self.updated.append((event_id, sc.id))
        if self.fail_update:
            return {"code": 1, "msg": "mock fail"}
        return self.update_results.pop(0) if self.update_results else {"code": 0}


class EnsureCalendarEventTest(unittest.TestCase):
    def _patch_service(self, fake):
        def factory(app_id, app_secret):
            return fake
        calendar_mod._service_for = factory

    def test_creates_and_records_event(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            sc = _make_sc()
            msg = asyncio.run(ensure_calendar_event("a", "s", "ou_1", sc, store))
            self.assertIn("📅", msg)
            self.assertEqual(store.get(sc.id)["event_id"], "evt_act_1")
            self.assertEqual(fake.created, [("ou_1", "act_1")])

    def test_idempotent_when_event_exists(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            sc = _make_sc()
            asyncio.run(ensure_calendar_event("a", "s", "ou_1", sc, store))
            msg = asyncio.run(ensure_calendar_event("a", "s", "ou_1", sc, store))
            self.assertEqual(msg, "")  # 已存在 → 跳过
            self.assertEqual(len(fake.created), 1)  # 只创建一次

    def test_skip_without_user_id(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            sc = _make_sc()
            msg = asyncio.run(ensure_calendar_event("a", "s", None, sc, store))
            self.assertEqual(msg, "")
            self.assertEqual(fake.created, [])

    def test_skip_without_time(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            sc = _make_sc(with_time=False)
            msg = asyncio.run(ensure_calendar_event("a", "s", "ou_1", sc, store))
            self.assertEqual(msg, "")
            self.assertEqual(fake.created, [])

    def test_create_failure_leaves_pending_no_event(self):
        fake = _FakeService()
        fake.fail_create = True
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            sc = _make_sc()
            msg = asyncio.run(ensure_calendar_event("a", "s", "ou_1", sc, store))
            self.assertEqual(msg, "")
            self.assertFalse(store.has_event(sc.id))  # 没有真实 event_id

class ReuseWithNotifyTest(unittest.TestCase):
    """标题查重重用已有日程时的邀请行为（本次修复的回归测试）。"""

    def setUp(self):
        self._orig_find = calendar_mod._find_event_by_summary

        async def _find(app_id, app_secret, summary):
            return "evt_existing"

        calendar_mod._find_event_by_summary = _find

    def tearDown(self):
        calendar_mod._find_event_by_summary = self._orig_find

    def _patch_service(self, fake):
        calendar_mod._service_for = lambda a, s: fake

    def test_scan_reuse_silent_no_invite(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            sc = _make_sc()
            msg = asyncio.run(ensure_calendar_event("a", "s", "ou_1", sc, store))
            self.assertEqual(msg, "")
            self.assertEqual(fake.shared, [])
            self.assertEqual(fake.created, [])
            self.assertEqual(store.get(sc.id)["event_id"], "evt_existing")

    def test_enrollment_reuse_sends_invite(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            sc = _make_sc()
            msg = asyncio.run(ensure_calendar_event(
                "a", "s", "ou_1", sc, store, notify_on_reuse=True,
            ))
            self.assertIn("📅", msg)
            self.assertEqual(fake.shared, [("ou_1", "evt_existing")])
            self.assertEqual(store.get(sc.id)["event_id"], "evt_existing")

    def test_enrollment_reuse_invite_failure_no_mapping(self):
        fake = _FakeService()
        fake.fail_share = True
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            sc = _make_sc()
            msg = asyncio.run(ensure_calendar_event(
                "a", "s", "ou_1", sc, store, notify_on_reuse=True,
            ))
            self.assertEqual(msg, "")
            self.assertFalse(store.has_event(sc.id))

class UnendedActivityProtectionTest(unittest.TestCase):
    """活动还没结束时不得自动删日程（历史事故：当天活动早上被删）。"""

    def _patch_service(self, fake):
        calendar_mod._service_for = lambda a, s: fake

    def test_reconcile_keeps_unended_orphan(self):
        fake = _FakeService()
        self._patch_service(fake)
        orig = calendar_mod.activity_not_ended

        async def _not_ended(db_path, activity_id, now=None):
            return True

        calendar_mod.activity_not_ended = _not_ended
        try:
            with tempfile.TemporaryDirectory() as d:
                store = CalendarStore(Path(d))
                store.mark_pending("act_today", "今天的活动", "ou_1")
                store.set_event("act_today", "evt_today")
                stats = asyncio.run(reconcile_calendar("a", "s", "ou_1", {}, store, db_path="x.db"))
                self.assertEqual(stats["removed"], 0)
                self.assertEqual(fake.deleted, [])
                self.assertTrue(store.has_event("act_today"))
        finally:
            calendar_mod.activity_not_ended = orig

    def test_reconcile_deletes_when_activity_ended(self):
        fake = _FakeService()
        self._patch_service(fake)
        orig = calendar_mod.activity_not_ended

        async def _ended(db_path, activity_id, now=None):
            return False

        calendar_mod.activity_not_ended = _ended
        try:
            with tempfile.TemporaryDirectory() as d:
                store = CalendarStore(Path(d))
                store.mark_pending("act_old", "过去的活动", "ou_1")
                store.set_event("act_old", "evt_old")
                stats = asyncio.run(reconcile_calendar("a", "s", "ou_1", {}, store, db_path="x.db"))
                self.assertEqual(stats["removed"], 1)
                self.assertEqual(fake.deleted, ["evt_old"])
                self.assertFalse(store.exists("act_old"))
        finally:
            calendar_mod.activity_not_ended = orig

    def test_activity_not_ended_false_without_db_path(self):
        self.assertFalse(asyncio.run(calendar_mod.activity_not_ended(None, "act_1")))


class RemoveCalendarEventTest(unittest.TestCase):
    def _patch_service(self, fake):
        calendar_mod._service_for = lambda a, s: fake

    def test_delete_with_event_id(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            store.mark_pending("act_1", "测试活动", "ou_1")
            store.set_event("act_1", "evt_act_1")
            msg = asyncio.run(remove_calendar_event("a", "s", "act_1", "测试活动", store))
            self.assertIn("🗑️", msg)
            self.assertEqual(fake.deleted, ["evt_act_1"])
            self.assertFalse(store.exists("act_1"))

    def test_remove_pending_only(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            store.mark_pending("act_1", "测试活动", "ou_1")
            msg = asyncio.run(remove_calendar_event("a", "s", "act_1", "测试活动", store))
            self.assertEqual(fake.deleted, [])  # 没有 event_id，不删日程
            self.assertFalse(store.exists("act_1"))  # 但映射清掉


class ReconcileCalendarTest(unittest.TestCase):
    def _patch_service(self, fake):
        calendar_mod._service_for = lambda a, s: fake

    def test_creates_missing_and_removes_stale(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            # 过期映射：act_stale 之前建过日程，但现在已不在已报名集合
            store.mark_pending("act_stale", "旧活动", "ou_1")
            store.set_event("act_stale", "evt_stale")
            # 已报名集合里有 act_1（缺日程）和 act_2（已有日程，应在 store 标记）
            enrolled = {"act_1": _make_sc("act_1", "活动一"), "act_2": _make_sc("act_2", "活动二")}
            # 预先把 act_2 标记为已同步
            store.mark_pending("act_2", "活动二", "ou_1")
            store.set_event("act_2", "evt_act_2")

            stats = asyncio.run(reconcile_calendar("a", "s", "ou_1", enrolled, store))
            self.assertEqual(stats["created"], 1)  # act_1 补建
            self.assertEqual(stats["removed"], 1)  # act_stale 删除
            self.assertTrue(store.has_event("act_1"))
            self.assertFalse(store.exists("act_stale"))

    def test_no_user_id_noop(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            stats = asyncio.run(reconcile_calendar("a", "s", None, {"act_1": _make_sc()}, store))
            self.assertEqual(stats, {"created": 0, "removed": 0})


class ShareEventUserTypeTest(unittest.TestCase):
    """关键回归：邀请必须用 user_id_type=open_id（曾误用 user_id 报 99991672）。"""

    def test_share_uses_open_id_type(self):
        import httpx
        captured = {}

        class _Resp:
            def json(self):
                return {"code": 0}

        async def _post(url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            return _Resp()

        saved_client = httpx.AsyncClient
        saved_post = None

        class _FakeClient:
            def __init__(self, *a, **k):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                pass
            async def post(self, *a, **k):
                return await _post(*a, **k)

        # patch httpx.AsyncClient
        srv = calendar_mod._CalendarService("app", "secret")
        # 直接调用 _share_event 内部依赖 httpx.AsyncClient；用 monkeypatch 风格替换
        original_AsyncClient = httpx.AsyncClient
        original_time = calendar_mod.time.time

        try:
            httpx.AsyncClient = _FakeClient
            async def _run():
                return await srv._share_event("ou_1", "evt_1", "tok")
            ok = asyncio.run(_run())
        finally:
            httpx.AsyncClient = original_AsyncClient

        self.assertTrue(ok)
        self.assertIn("user_id_type=open_id", captured["url"])
        self.assertNotIn("user_id_type=user_id", captured["url"])
        self.assertEqual(captured["json"]["attendees"][0]["user_id"], "ou_1")


class SubmitWorkSkipTest(unittest.TestCase):
    """提交作品类活动（form=1）不应进日历。"""

    def _patch_service(self, fake):
        calendar_mod._service_for = lambda a, s: fake

    def test_ensure_skips_submit_work(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            sc = _make_sc(submit_work=True)
            msg = asyncio.run(ensure_calendar_event("a", "s", "ou_1", sc, store))
            self.assertEqual(msg, "")
            self.assertEqual(fake.created, [])  # 从未调用 create

    def test_reconcile_skips_submit_work(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            enrolled = {"act_sub": _make_sc("act_sub", "作品活动", submit_work=True)}
            stats = asyncio.run(reconcile_calendar("a", "s", "ou_1", enrolled, store))
            self.assertEqual(stats["created"], 0)
            self.assertEqual(fake.created, [])

    def test_update_skips_submit_work(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            store.mark_pending("act_sub", "作品活动", "ou_1")
            store.set_event("act_sub", "evt_sub")
            sc = _make_sc("act_sub", "作品活动", submit_work=True)
            msg = asyncio.run(update_calendar_event("a", "s", "ou_1", sc, store))
            self.assertEqual(msg, "")
            self.assertEqual(fake.updated, [])


class UpdateCalendarEventTest(unittest.TestCase):
    """时间/地点变化时更新已有日历日程。"""

    def _patch_service(self, fake):
        calendar_mod._service_for = lambda a, s: fake

    def test_update_existing_event(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            store.mark_pending("act_1", "测试活动", "ou_1")
            store.set_event("act_1", "evt_act_1")
            sc = _make_sc()
            msg = asyncio.run(update_calendar_event("a", "s", "ou_1", sc, store))
            self.assertIn("更新", msg)
            self.assertEqual(fake.updated, [("evt_act_1", "act_1")])
            self.assertEqual(fake.created, [])  # 不走 create

    def test_update_falls_back_to_create_when_no_event(self):
        """无映射 → 回退创建。"""
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            sc = _make_sc()
            msg = asyncio.run(update_calendar_event("a", "s", "ou_1", sc, store))
            self.assertIn("📅", msg)  # 走了 create 路径
            self.assertEqual(fake.updated, [])
            self.assertEqual(len(fake.created), 1)
            self.assertTrue(store.has_event("act_1"))

    def test_update_skips_when_fresh_pending(self):
        """映射是「新鲜」pending（有并发创建在途）→ 不回退创建，避免重复建日程。"""
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            store.mark_pending("act_1", "测试活动", "ou_1")   # created_at = 现在
            sc = _make_sc()
            msg = asyncio.run(update_calendar_event("a", "s", "ou_1", sc, store))
            self.assertEqual(msg, "")
            self.assertEqual(fake.created, [])      # 关键：不重复创建
            self.assertFalse(store.has_event("act_1"))

    def test_update_falls_back_to_create_when_stale_pending(self):
        """映射是「陈旧」pending（进程被强杀残留）→ 回退创建，避免永久建不出日程。"""
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            map_path = Path(d) / "calendar_map.json"
            map_path.write_text(json.dumps({
                "act_1": {
                    "event_id": None, "activity_name": "测试活动",
                    "attendee_open_id": "ou_1", "state": "pending",
                    # 超过 PENDING_TTL_SECONDS，模拟崩溃残留的占位
                    "created_at": int(time.time()) - calendar_mod.PENDING_TTL_SECONDS - 60,
                }
            }, ensure_ascii=False), encoding="utf-8")
            store = CalendarStore(Path(d))
            self.assertTrue(store.exists("act_1"))
            self.assertFalse(store.has_event("act_1"))
            sc = _make_sc()
            msg = asyncio.run(update_calendar_event("a", "s", "ou_1", sc, store))
            self.assertIn("📅", msg)
            self.assertEqual(fake.updated, [])
            self.assertEqual(len(fake.created), 1)
            self.assertTrue(store.has_event("act_1"))

    def test_update_failure_returns_empty(self):
        fake = _FakeService()
        fake.fail_update = True
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            store.mark_pending("act_1", "测试活动", "ou_1")
            store.set_event("act_1", "evt_act_1")
            sc = _make_sc()
            msg = asyncio.run(update_calendar_event("a", "s", "ou_1", sc, store))
            self.assertEqual(msg, "")
            self.assertEqual(fake.updated, [("evt_act_1", "act_1")])

    def test_update_skips_without_user_id(self):
        fake = _FakeService()
        self._patch_service(fake)
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            store.mark_pending("act_1", "测试活动", "ou_1")
            store.set_event("act_1", "evt_act_1")
            sc = _make_sc()
            msg = asyncio.run(update_calendar_event("a", "s", None, sc, store))
            self.assertEqual(msg, "")
            self.assertEqual(fake.updated, [])


class CalendarStoreTest(unittest.TestCase):
    def test_persist_and_reload(self):
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            store.mark_pending("a1", "活动", "ou_1")
            store.set_event("a1", "evt_1")
            # 重新加载
            store2 = CalendarStore(Path(d))
            self.assertEqual(store2.get("a1")["event_id"], "evt_1")

    def test_remove(self):
        with tempfile.TemporaryDirectory() as d:
            store = CalendarStore(Path(d))
            store.mark_pending("a1", "活动", "ou_1")
            store.remove("a1")
            self.assertFalse(store.exists("a1"))


if __name__ == "__main__":
    unittest.main()

"""`/sc_info` 的本地缓存层测试（my_hours）。

背景：实时拉「我的参与」列表每次要 ~10s（服务端单次请求固定开销 8.5s，
与返回条数无关），学时公示再 2s。用户发 `/sc_info` 要等十几秒。

方案：列表和学时结论都落进 preferences.db，`/sc_info` 只读库；刷新放到
扫描后的后台任务里。
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from pyustc.young import SecondClass
from pyustc.young.second_class import Status

from modules.secondclass import my_hours as mh
from modules.secondclass.item_hours import ItemHours


def _act(aid: str, name: str = "活动", *,
         status: Status = Status.HOUR_PUBLIC,
         valid_hour: float | None = 1.5) -> SecondClass:
    data = {
        "id": aid,
        "itemName": name,
        "itemStatus": status.code,
        "itemCategory": "0",
        "form": "0",
        "validHour": valid_hour,
        "booleanRegistration": 0,
        "conceive": "",
        "st": "2026-11-07 19:30:00",
        "et": "2026-11-07 21:00:00",
    }
    obj = SecondClass(aid, {"id": aid})
    obj.data.clear()
    obj.data.update(data)
    return obj


class StoreTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "prefs.db"
        await mh.initialize(self.db)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    # ── 参与记录 ──────────────────────────────────────

    async def test_roundtrip_marks_enrolled(self) -> None:
        """平台返回的 booleanRegistration 恒为 0，读回来必须补成 1。"""
        await mh.replace_participations(self.db, [_act("a1"), _act("a2")])
        acts, oldest = await mh.load_participations(self.db)

        self.assertEqual([a.id for a in acts], ["a1", "a2"])
        self.assertTrue(all(a.applied for a in acts), "卡片靠这个显示【已报名】")
        self.assertIsNotNone(oldest)

    async def test_status_survives_roundtrip(self) -> None:
        """学时流程状态必须保真——这正是快照做不到的。"""
        await mh.replace_participations(
            self.db, [_act("a1", status=Status.HOUR_PUBLIC),
                      _act("a2", status=Status.HOUR_REJECTED)]
        )
        acts, _ = await mh.load_participations(self.db)
        by_id = {a.id: a.status for a in acts}
        self.assertEqual(by_id["a1"], Status.HOUR_PUBLIC)
        self.assertEqual(by_id["a2"], Status.HOUR_REJECTED)

    async def test_replace_drops_removed_items(self) -> None:
        """平台列表是权威全集：上次有、这次没有的必须消失。"""
        await mh.replace_participations(self.db, [_act("a1"), _act("a2")])
        await mh.replace_participations(self.db, [_act("a1")])
        acts, _ = await mh.load_participations(self.db)
        self.assertEqual([a.id for a in acts], ["a1"])

    async def test_hide_statuses_filter(self) -> None:
        await mh.replace_participations(
            self.db, [_act("a1", status=Status.APPLYING),
                      _act("f1", status=Status.FINISHED)]
        )
        acts, _ = await mh.load_participations(
            self.db, hide_statuses=frozenset({Status.FINISHED})
        )
        self.assertEqual([a.id for a in acts], ["a1"])

    async def test_empty_db_returns_none_oldest(self) -> None:
        acts, oldest = await mh.load_participations(self.db)
        self.assertEqual(acts, [])
        self.assertIsNone(oldest, "None 表示库里没数据，调用方应实时拉一次")

    async def test_missing_db_is_safe(self) -> None:
        acts, oldest = await mh.load_participations(Path("/nonexistent/x.db"))
        self.assertEqual(acts, [])
        self.assertIsNone(oldest)

    # ── 学时结论 ──────────────────────────────────────

    async def test_hours_roundtrip(self) -> None:
        await mh.save_hours(self.db, "a1", ItemHours(
            "a1", 1, True, "2026-11-08 01:01:43", "2026-11-11 01:01:43"))
        recs = await mh.load_hours(self.db, ["a1"])

        self.assertIn("a1", recs)
        h = recs["a1"].hours
        self.assertEqual(h.in_publicity, 1)
        self.assertTrue(h.active)
        self.assertEqual(h.end, "2026-11-11 01:01:43")

    async def test_bulk_save(self) -> None:
        await mh.save_hours_bulk(self.db, {
            "a1": ItemHours("a1", 1, True),
            "a2": ItemHours("a2", 0, True),
        })
        recs = await mh.load_hours(self.db, ["a1", "a2"])
        self.assertEqual(recs["a1"].hours.in_publicity, 1)
        self.assertEqual(recs["a2"].hours.in_publicity, 0)

    async def test_load_hours_empty_ids(self) -> None:
        self.assertEqual(await mh.load_hours(self.db, []), {})


class TtlTest(unittest.TestCase):
    """缓存时效：窗口开着的要刷新，关掉的永久有效。"""

    def _rec(self, *, error="", active=True, age=0) -> mh.HoursRecord:
        return mh.HoursRecord(
            hours=ItemHours("a1", 1, active, error=error),
            fetched_at=int(time.time()) - age,
        )

    def test_active_window_refreshes(self) -> None:
        self.assertFalse(self._rec(age=60).stale(int(time.time())))
        self.assertTrue(
            self._rec(age=mh.HOURS_TTL_ACTIVE + 1).stale(int(time.time()))
        )

    def test_closed_window_never_stale(self) -> None:
        """公示结束后名单不会变，缓存永久有效——省掉无谓请求。"""
        rec = self._rec(active=False, age=10 * 86400)
        self.assertFalse(rec.stale(int(time.time())))

    def test_error_retries_sooner(self) -> None:
        rec = self._rec(error="服务器开小差了", age=mh.HOURS_TTL_ERROR + 1)
        self.assertTrue(rec.stale(int(time.time())))
        self.assertFalse(
            self._rec(error="x", age=10).stale(int(time.time()))
        )


class RefreshTest(unittest.IsolatedAsyncioTestCase):
    """刷新逻辑：只查需要的、按 TTL 跳过新鲜的。"""

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "prefs.db"
        await mh.initialize(self.db)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    def _auth(self, ys=None):
        auth = MagicMock()
        auth.create_youth_service = AsyncMock(return_value=ys or MagicMock(
            __aexit__=AsyncMock()))
        return auth

    async def test_refresh_skips_fresh_cache(self) -> None:
        await mh.save_hours(self.db, "a1", ItemHours("a1", 1, True))
        with patch.object(mh, "fetch_one", AsyncMock()) as fetch:
            n = await mh.refresh_hours(
                self.db, self._auth(), [_act("a1", status=Status.HOUR_PUBLIC)]
            )
        self.assertEqual(n, 0)
        fetch.assert_not_awaited()

    async def test_refresh_queries_stale(self) -> None:
        await mh.save_hours(self.db, "a1", ItemHours("a1", 1, True))
        # 手工把抓取时间推老
        import sqlite3
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE item_hours SET fetched_at = ? WHERE item_id='a1'",
                         (int(time.time()) - mh.HOURS_TTL_ACTIVE - 10,))
        with patch.object(mh, "fetch_one",
                          AsyncMock(return_value=ItemHours("a1", 0, True))) as fetch:
            n = await mh.refresh_hours(
                self.db, self._auth(), [_act("a1", status=Status.HOUR_PUBLIC)]
            )
        self.assertEqual(n, 1)
        fetch.assert_awaited_once()

    async def test_skips_states_outside_hour_flow(self) -> None:
        """报名中的项目查了也是 null，不该发请求。"""
        with patch.object(mh, "fetch_one", AsyncMock()) as fetch:
            n = await mh.refresh_hours(
                self.db, self._auth(), [_act("a1", status=Status.APPLYING)]
            )
        self.assertEqual(n, 0)
        fetch.assert_not_awaited()

    async def test_force_bypasses_ttl(self) -> None:
        await mh.save_hours(self.db, "a1", ItemHours("a1", 1, True))
        with patch.object(mh, "fetch_one",
                          AsyncMock(return_value=ItemHours("a1", 0, True))):
            n = await mh.refresh_hours(
                self.db, self._auth(), [_act("a1", status=Status.HOUR_PUBLIC)],
                force=True,
            )
        self.assertEqual(n, 1)


class BuildInfoViewTest(unittest.IsolatedAsyncioTestCase):
    """`/sc_info` 的读写路径：库里有就用，没有才拉。"""

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "prefs.db"
        await mh.initialize(self.db)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def test_fresh_cache_does_not_hit_network(self) -> None:
        """核心诉求：缓存新鲜时一次网络请求都不该发。"""
        await mh.replace_participations(self.db, [_act("a1")])
        await mh.save_hours(self.db, "a1", ItemHours("a1", 1, True))

        with patch.object(mh, "refresh_participations", AsyncMock()) as rp, \
                patch.object(mh, "refresh_hours", AsyncMock()) as rh:
            acts, notes, source, used_cache = await mh.build_info_view(
                self.db, MagicMock(), hide_statuses=frozenset()
            )

        self.assertEqual([a.id for a in acts], ["a1"])
        self.assertEqual(source, "缓存")
        self.assertTrue(used_cache)
        self.assertIn("a1", notes)
        self.assertIn("已在学时公示名单", notes["a1"])

    async def test_stale_cache_refreshes(self) -> None:
        await mh.replace_participations(self.db, [_act("a1")])
        import sqlite3
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE my_participation SET fetched_at = ?",
                         (int(time.time()) - mh.PARTICIPATION_TTL - 60,))

        with patch.object(mh, "refresh_participations",
                          AsyncMock(return_value=1)) as rp, \
                patch.object(mh, "refresh_hours", AsyncMock()):
            await mh.build_info_view(self.db, MagicMock(), hide_statuses=frozenset())

        rp.assert_awaited_once()

    async def test_empty_cache_fetches(self) -> None:
        calls = {"n": 0}

        async def _refresh(_db, _auth):
            calls["n"] += 1
            await mh.replace_participations(self.db, [_act("a1")])
            return 1

        with patch.object(mh, "refresh_participations", _refresh), \
                patch.object(mh, "refresh_hours", AsyncMock()):
            acts, _, source, _ = await mh.build_info_view(
                self.db, MagicMock(), hide_statuses=frozenset()
            )

        self.assertEqual(calls["n"], 1, "首次无缓存时必须实时拉一次")
        self.assertEqual([a.id for a in acts], ["a1"])
        self.assertEqual(source, "实时")

    async def test_notes_only_for_known_states(self) -> None:
        """报名中的项目不该冒出学时结论。"""
        await mh.replace_participations(
            self.db, [_act("a1", status=Status.APPLYING)]
        )
        await mh.save_hours(self.db, "a1", ItemHours("a1", None, False))
        with patch.object(mh, "refresh_hours", AsyncMock()):
            _, notes, _, _ = await mh.build_info_view(
                self.db, MagicMock(), hide_statuses=frozenset()
            )
        self.assertEqual(notes, {})


class FetchAllTest(unittest.IsolatedAsyncioTestCase):
    async def test_single_page_fetches_everything(self) -> None:
        """pageSize 提到 300：288 条一页拿全，实测 10s vs 25s。"""
        records = [{"id": f"a{i}", "itemName": f"活动{i}", "itemStatus": 30}
                   for i in range(288)]
        ys = MagicMock()
        ys.get_result = AsyncMock(return_value={"records": records, "total": 288})
        ys.__aexit__ = AsyncMock()
        auth = MagicMock(create_youth_service=AsyncMock(return_value=ys))

        acts = await mh._fetch_all_participations(auth)

        self.assertEqual(len(acts), 288)
        self.assertEqual(ys.get_result.await_count, 1, "应当一次拿全，不要分 3 页")
        # 请求参数里的 pageSize 必须是加大后的值
        kwargs = ys.get_result.call_args.kwargs
        self.assertGreaterEqual(kwargs["params"]["pageSize"], 288)


if __name__ == "__main__":
    unittest.main()


class ApplyStatsTest(unittest.IsolatedAsyncioTestCase):
    """报名人数补全。

    参与记录的 `applyNum` **恒为 0**（VM 实测 288/288），它给的是「我的参与」
    视角而非活动聚合 —— 真实人数只在 `/item/scItem/queryById` 里。直接用
    参与记录渲染会显示成 "0/300"，即报了一个假数字。
    """

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "prefs.db"
        await mh.initialize(self.db)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    def _auth(self, ys):
        return MagicMock(create_youth_service=AsyncMock(return_value=ys))

    async def test_fills_missing_apply_num(self) -> None:
        await mh.replace_participations(self.db, [_act("a1")])
        acts, _ = await mh.load_participations(self.db)
        self.assertIn(acts[0].apply_num, (None, 0),
                      "参与记录里的 applyNum 是 0 或缺失")

        ys = MagicMock()
        ys.request = AsyncMock(return_value={"success": True, "result": {
            "applyNum": 125, "peopleNum": 250, "partakeNum": 0,
            "itemStatus": Status.HOUR_PUBLIC.code,
        }})
        ys.__aexit__ = AsyncMock()

        n = await mh.enrich_apply_stats(self.db, self._auth(ys))
        self.assertEqual(n, 1)

        acts, _ = await mh.load_participations(self.db)
        self.assertEqual(acts[0].apply_num, 125)
        self.assertEqual(acts[0].apply_limit, 250)

    async def test_keeps_participation_status(self) -> None:
        """补人数不能顺手把参与记录的状态覆盖成活动目录的状态。"""
        await mh.replace_participations(
            self.db, [_act("a1", status=Status.HOUR_REJECTED)]
        )
        ys = MagicMock()
        ys.request = AsyncMock(return_value={"success": True, "result": {
            "applyNum": 10, "peopleNum": 20,
            "itemStatus": Status.APPLYING.code,      # 活动目录还写着报名中
        }})
        ys.__aexit__ = AsyncMock()

        await mh.enrich_apply_stats(self.db, self._auth(ys))
        acts, _ = await mh.load_participations(self.db)

        self.assertEqual(acts[0].status, Status.HOUR_REJECTED,
                         "参与记录的学时流程状态才是权威")
        self.assertEqual(acts[0].apply_num, 10)

    async def test_frozen_items_not_refetched(self) -> None:
        """报名已截止的项目人数冻结，补过一次就不再请求。"""
        await mh.replace_participations(
            self.db, [_act("a1", status=Status.FINISHED)]
        )
        ys = MagicMock()
        ys.request = AsyncMock(return_value={"success": True, "result": {
            "applyNum": 50, "peopleNum": 50}})
        ys.__aexit__ = AsyncMock()
        auth = self._auth(ys)

        await mh.enrich_apply_stats(self.db, auth)
        self.assertEqual(ys.request.await_count, 1)

        # 第二次不该再发请求
        ys.request.reset_mock()
        n = await mh.enrich_apply_stats(self.db, auth)
        self.assertEqual(n, 0)
        ys.request.assert_not_awaited()

    async def test_live_items_refreshed_after_ttl(self) -> None:
        """报名中的项目人数一直在变，但要有 TTL —— 否则每次 /sc_info
        都要付一次 queryById。"""
        await mh.replace_participations(
            self.db, [_act("a1", status=Status.APPLYING)]
        )
        ys = MagicMock()
        ys.request = AsyncMock(return_value={"success": True, "result": {
            "applyNum": 30, "peopleNum": 100}})
        ys.__aexit__ = AsyncMock()
        auth = self._auth(ys)

        await mh.enrich_apply_stats(self.db, auth)
        ys.request.reset_mock()

        # TTL 内：跳过
        await mh.enrich_apply_stats(self.db, auth)
        ys.request.assert_not_awaited()

        # 把同步时间推老到 TTL 之后：重新取
        import sqlite3
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "UPDATE my_participation SET apply_synced_at = ?",
                (int(time.time()) - mh.APPLY_STATS_TTL - 10,),
            )
        await mh.enrich_apply_stats(self.db, auth)
        self.assertEqual(ys.request.await_count, 1, "过了 TTL 要重新取")

    async def test_skip_statuses_not_enriched(self) -> None:
        """已结项/学时已通过的默认不显示，不必为它们付请求。"""
        await mh.replace_participations(
            self.db, [_act("a1", status=Status.FINISHED),
                      _act("a2", status=Status.HOUR_PUBLIC)]
        )
        ys = MagicMock()
        ys.request = AsyncMock(return_value={"success": True, "result": {
            "applyNum": 5, "peopleNum": 10}})
        ys.__aexit__ = AsyncMock()

        n = await mh.enrich_apply_stats(
            self.db, self._auth(ys),
            skip_status_codes=frozenset({Status.FINISHED}),
        )
        self.assertEqual(n, 1)
        kwargs = ys.request.call_args.kwargs
        self.assertEqual(kwargs["params"]["id"], "a2")

    async def test_single_failure_does_not_break_others(self) -> None:
        await mh.replace_participations(
            self.db, [_act("a1"), _act("a2")]
        )

        async def _req(_path, _method, params=None):
            if params and params.get("id") == "a1":
                raise RuntimeError("boom")
            return {"success": True, "result": {"applyNum": 7, "peopleNum": 9}}

        ys = MagicMock()
        ys.request = _req
        ys.__aexit__ = AsyncMock()

        n = await mh.enrich_apply_stats(self.db, self._auth(ys))
        self.assertEqual(n, 1, "a1 失败，a2 仍应补上")
        acts, _ = await mh.load_participations(self.db)
        by_id = {a.id: a.apply_num for a in acts}
        self.assertEqual(by_id["a2"], 7)


class ApplyProgressTextTest(unittest.TestCase):
    """报名进度文案：拿不到数字就说「未知」，别报 0。"""

    def test_normal(self) -> None:
        from modules.secondclass.view import get_apply_progress
        self.assertEqual(get_apply_progress(_act("a1", valid_hour=1.0)), "未知")
        a = _act("a1")
        a.data["applyNum"] = 125
        a.data["peopleNum"] = 250
        self.assertEqual(get_apply_progress(a), "125/250")

    def test_missing_apply_num_is_unknown(self) -> None:
        from modules.secondclass.view import get_apply_progress
        a = _act("a1")
        a.data["applyNum"] = None
        a.data["peopleNum"] = 300
        self.assertEqual(get_apply_progress(a), "未知",
                         "缺少 applyNum 时不能显示 0/300")

    def test_unlimited(self) -> None:
        from modules.secondclass.view import get_apply_progress
        a = _act("a1")
        a.data["applyNum"] = 5
        a.data["peopleNum"] = 0
        self.assertEqual(get_apply_progress(a), "5/∞")

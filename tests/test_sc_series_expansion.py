"""系列子活动展开相关测试：list_valid 排除子活动 + has_children 判断。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
import unittest.mock as mock
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

from modules.secondclass.db import ActivityRepository, SecondClassDB
from pyustc.young import SecondClass


def _mk(aid: str, name: str, *, series: bool = False, parent_id: str | None = None) -> SecondClass:
    data: dict = {
        "id": aid,
        "itemName": name,
        "itemStatus": 26,
        "itemCategory": "1" if series else "0",
        "booleanRegistration": 0,
        "form": "0",
        "conceive": "",
        "description": "",
        "validHour": 0,
        "peopleNum": 0,
        "applySt": "2026-09-01 00:00:00",
        "applyEt": "2026-09-09 23:59:59",
        "tel": "",
        "st": "2026-09-10 14:00:00",
        "et": "2026-09-10 16:00:00",
    }
    if parent_id:
        data["parentId"] = parent_id
    sc = SecondClass(aid, {"id": aid})
    sc.data.clear()
    sc.data.update(data)
    return sc


class ListValidExcludesChildrenTest(unittest.TestCase):
    def setUp(self):
        self.repo = ActivityRepository()

    def test_list_valid_excludes_children(self):
        """list_valid 不返回子活动（parent_id IS NOT NULL）。"""
        parent = _mk("p1", "系列父活动", series=True)
        child1 = _mk("c1", "子活动1", parent_id="p1")
        child2 = _mk("c2", "子活动2", parent_id="p1")
        standalone = _mk("d1", "独立活动")

        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "test.db"
            # parentId 在 data 里 → secondclass_to_db_row 自动写入 parent_id 列
            asyncio.run(SecondClassDB(db_path).update_all_secondclass(
                [parent, child1, child2, standalone],
            ))
            activities = asyncio.run(self.repo.list_valid(db_path))
            ids = {a.id for a in activities}
            self.assertIn("p1", ids)       # 父活动在
            self.assertIn("d1", ids)       # 独立活动在
            self.assertNotIn("c1", ids)    # 子活动被排除
            self.assertNotIn("c2", ids)    # 子活动被排除

    def test_list_valid_no_children_all_returned(self):
        """无子活动时 list_valid 正常返回所有活动。"""
        acts = [_mk("d1", "活动1"), _mk("d2", "活动2")]
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "test.db"
            asyncio.run(SecondClassDB(db_path).update_all_secondclass(acts))
            activities = asyncio.run(self.repo.list_valid(db_path))
            self.assertEqual(len(activities), 2)


class HasChildrenTest(unittest.TestCase):
    def setUp(self):
        self.repo = ActivityRepository()

    def test_has_children_true(self):
        parent = _mk("p1", "系列", series=True)
        child = _mk("c1", "子活动", parent_id="p1")
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "test.db"
            asyncio.run(SecondClassDB(db_path).update_all_secondclass([parent, child]))
            self.assertTrue(asyncio.run(self.repo.has_children(db_path)))

    def test_has_children_false(self):
        acts = [_mk("d1", "独立活动"), _mk("d2", "另一个")]
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "test.db"
            asyncio.run(SecondClassDB(db_path).update_all_secondclass(acts))
            self.assertFalse(asyncio.run(self.repo.has_children(db_path)))

    def test_has_children_nonexistent_db(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "nonexistent.db"
            self.assertFalse(asyncio.run(self.repo.has_children(db_path)))


class NewChildrenNotificationAIFilterTest(unittest.TestCase):
    """新子活动通知必须过过滤管道：只发 AI 保留的子活动；
    筛选失败退回全发（与 new_parents 行为对齐），全被滤掉时静默。"""

    def _prepare_dbs(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        new_db = Path(d.name) / "new.db"
        old_db = Path(d.name) / "old.db"
        parent = _mk("p1", "系列父活动", series=True)
        c1 = _mk("c1", "子活动1", parent_id="p1")
        c2 = _mk("c2", "子活动2", parent_id="p1")
        asyncio.run(SecondClassDB(new_db).update_all_secondclass([parent, c1, c2]))
        old_child = _mk("c0", "旧子活动", parent_id="p1")
        asyncio.run(SecondClassDB(old_db).update_all_secondclass([old_child]))
        return new_db, old_db

    def _build_result(self, new_db, old_db):
        from modules.secondclass.models import ActivityChange, DiffResult
        from modules.secondclass.scanner import ScanResult
        return ScanResult(
            success=True,
            new_db_path=new_db,
            old_db_path=old_db,
            diff=DiffResult(added=[
                ActivityChange(activity_id="c1", activity_name="子活动1", change_type="added"),
                ActivityChange(activity_id="c2", activity_name="子活动2", change_type="added"),
            ]),
            enrolled_changes=[],
        )

    def _patch_env(self, *, keep=(), raise_on_apply=False):
        import modules.secondclass as scmod
        bot = mock.Mock()
        bot.send_text = mock.AsyncMock()
        send_cards = mock.AsyncMock()

        class FakePipeline:
            def __init__(self, keep_ids, boom):
                self._keep = set(keep_ids)
                self._boom = boom

            async def apply(self, activities, ctx):
                if self._boom:
                    raise RuntimeError("ai down")
                kept = [a for a in activities if a.id in self._keep]
                return SimpleNamespace(
                    kept=kept,
                    overlap_reasons={},
                    ai_keep_reasons={a.id: "ok" for a in kept},
                )

        pm = mock.Mock()
        pm.initialize = mock.AsyncMock()
        pm.get_all_ignored_ids = mock.AsyncMock(return_value=set())
        pm.add_pending_ai_review = mock.AsyncMock(return_value=0)
        pm.get_pending_ai_review = mock.AsyncMock(return_value=[])
        pm.bump_pending_ai_review = mock.AsyncMock()
        pm.remove_pending_ai_review = mock.AsyncMock()

        def fake_prefs():
            return pm

        ctx_mgr = [
            mock.patch.object(scmod, "_bot", bot),
            mock.patch.object(scmod, "_ensure_preferences", fake_prefs),
            mock.patch.object(scmod, "_ensure_pipeline",
                               mock.Mock(return_value=FakePipeline(keep, raise_on_apply))),
            mock.patch.object(scmod, "_send_activity_cards", send_cards),
            mock.patch.object(scmod, "_sync_calendar_on_scan", mock.AsyncMock()),
        ]
        return bot, send_cards, pm, ctx_mgr

    def _run(self, ctx_mgr, result):
        import modules.secondclass as scmod
        with ExitStack() as stack:
            for m in ctx_mgr:
                stack.enter_context(m)
            asyncio.run(scmod._on_scan_complete(result))

    def test_ai_kept_children_only(self):
        """AI 只保留 c1 时，只推 c1 且文本标明『经 AI 筛选』。"""
        new_db, old_db = self._prepare_dbs()
        result = self._build_result(new_db, old_db)
        bot, send_cards, pm, ctx = self._patch_env(keep=("c1",))
        self._run(ctx, result)

        send_cards.assert_awaited_once()
        sent_ids = [a.id for a in send_cards.await_args.args[0]]
        self.assertEqual(sent_ids, ["c1"])
        texts = [c.args[0] for c in bot.send_text.await_args_list]
        self.assertTrue(any("系列父活动" in t and "经 AI 筛选" in t for t in texts))

    def test_filter_failure_defers_push_and_enqueues(self):
        """筛选抛异常时不推送未过滤活动，改为加入待审队列（方案 A）。"""
        new_db, old_db = self._prepare_dbs()
        result = self._build_result(new_db, old_db)
        bot, send_cards, pm, ctx = self._patch_env(raise_on_apply=True)
        self._run(ctx, result)

        send_cards.assert_not_awaited()
        bot.send_text.assert_not_awaited()
        pm.add_pending_ai_review.assert_awaited_once()
        enqueued = pm.add_pending_ai_review.await_args.args[0]
        self.assertEqual(sorted(a[0] for a in enqueued), ["c1", "c2"])
        self.assertTrue(any(a[1] == "p1" for a in enqueued))

    def test_all_filtered_sends_nothing(self):
        """全部子活动被滤掉时静默，不发文本也不发卡片。"""
        new_db, old_db = self._prepare_dbs()
        result = self._build_result(new_db, old_db)
        bot, send_cards, pm, ctx = self._patch_env(keep=())
        self._run(ctx, result)

        send_cards.assert_not_awaited()
        bot.send_text.assert_not_awaited()

    def test_pending_review_pushes_recovered_child(self):
        """待审队列补判成功：推送保留的子活动并清出队列。"""
        import modules.secondclass as scmod
        new_db, old_db = self._prepare_dbs()
        result = self._build_result(new_db, old_db)
        bot, send_cards, pm, ctx = self._patch_env(keep=("c1",))

        # 队列里有 c1（上次 AI 失败暂缓），本次补判保留 → 推送并出队
        pm.get_pending_ai_review = mock.AsyncMock(return_value=[
            {"activity_id": "c1", "parent_id": "p1", "attempts": 0, "last_attempt_at": None},
        ])
        with ExitStack() as stack:
            for m in ctx:
                stack.enter_context(m)
            asyncio.run(scmod._process_pending_ai_review(result))

        send_cards.assert_awaited_once()
        sent_ids = [a.id for a in send_cards.await_args.args[0]]
        self.assertEqual(sent_ids, ["c1"])
        texts = [c.args[0] for c in bot.send_text.await_args_list]
        self.assertTrue(any("补推" in t and "系列父活动" in t for t in texts))
        removed = [c.args[0] for c in pm.remove_pending_ai_review.await_args_list]
        self.assertTrue(any("c1" in ids for ids in removed))


if __name__ == "__main__":
    unittest.main()

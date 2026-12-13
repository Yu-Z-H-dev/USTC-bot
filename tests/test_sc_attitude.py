"""态度数据层测试：三档有效值、AI/用户双列、旧表迁移与缓存指纹。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import aiosqlite

from modules.secondclass.attitude import (
    MAYBE,
    SKIP,
    WANT,
    AttitudeStore,
    normalize_verdict,
)


async def _make_legacy_db(path: Path) -> None:
    """造一个含旧偏好表的库，模拟升级前的生产库。"""
    async with aiosqlite.connect(path) as db:
        await db.execute(
            "CREATE TABLE interested_activities ("
            " activity_id TEXT PRIMARY KEY, added_at INTEGER, name TEXT)"
        )
        await db.execute(
            "CREATE TABLE ignored_activities ("
            " activity_id TEXT PRIMARY KEY, added_at INTEGER, name TEXT)"
        )
        await db.execute(
            "INSERT INTO interested_activities VALUES ('a1', 100, '活动一')"
        )
        await db.execute(
            "INSERT INTO ignored_activities VALUES ('b1', 200, '活动二')"
        )
        await db.commit()


class VerdictNormalizeTest(unittest.TestCase):
    def test_aliases(self) -> None:
        self.assertEqual(normalize_verdict("want"), WANT)
        self.assertEqual(normalize_verdict("想去"), WANT)
        self.assertEqual(normalize_verdict("interested"), WANT)
        self.assertEqual(normalize_verdict("maybe"), MAYBE)
        self.assertEqual(normalize_verdict("再看看"), MAYBE)
        self.assertEqual(normalize_verdict("skip"), SKIP)
        self.assertEqual(normalize_verdict("别推了"), SKIP)
        self.assertEqual(normalize_verdict("不感兴趣"), SKIP)
        self.assertIsNone(normalize_verdict("乱填"))
        self.assertIsNone(normalize_verdict(None))


class AttitudeStoreTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "preferences.db"
        self.store = AttitudeStore(self.db_path)
        await self.store.initialize()

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    # ── 有效值 ────────────────────────────────────────────────────────

    async def test_effective_prefers_user_over_ai(self) -> None:
        await self.store.set_ai("a1", SKIP, "命中讲座", config_hash="h1")
        await self.store.set_user("a1", WANT)

        record = await self.store.get("a1")
        self.assertEqual(record.ai_verdict, SKIP)
        self.assertEqual(record.user_verdict, WANT)
        self.assertEqual(record.effective, WANT)
        self.assertTrue(record.is_user_set)

    async def test_clear_user_falls_back_to_ai(self) -> None:
        await self.store.set_ai("a1", SKIP, "命中讲座")
        await self.store.set_user("a1", WANT)
        await self.store.set_user("a1", None)

        record = await self.store.get("a1")
        self.assertIsNone(record.user_verdict)
        self.assertEqual(record.effective, SKIP)
        self.assertFalse(record.is_user_set)

    async def test_effective_map_only_returns_known(self) -> None:
        await self.store.set_user("a1", WANT)
        await self.store.set_ai("a2", MAYBE)
        mapping = await self.store.effective_map(["a1", "a2", "a3"])
        self.assertEqual(mapping, {"a1": WANT, "a2": MAYBE})

    async def test_user_set_ids_excludes_ai_only(self) -> None:
        await self.store.set_user("u1", WANT)
        await self.store.set_ai("a1", WANT)  # AI 判的想去，不算用户设置

        self.assertEqual(await self.store.user_set_ids(WANT), ["u1"])
        self.assertEqual(sorted(await self.store.ids_with_effective(WANT)), ["a1", "u1"])

    # ── 缓存指纹 ──────────────────────────────────────────────────────

    async def test_same_hash_is_skipped(self) -> None:
        self.assertTrue(await self.store.set_ai("a1", WANT, "理由", config_hash="h1"))
        self.assertFalse(await self.store.set_ai("a1", SKIP, "新理由", config_hash="h1"))
        record = await self.store.get("a1")
        self.assertEqual(record.ai_verdict, WANT, "同指纹不应覆盖")

    async def test_different_hash_overwrites(self) -> None:
        await self.store.set_ai("a1", WANT, "旧理由", config_hash="h1")
        self.assertTrue(await self.store.set_ai("a1", SKIP, "新理由", config_hash="h2"))
        record = await self.store.get("a1")
        self.assertEqual(record.ai_verdict, SKIP)
        self.assertEqual(record.ai_reason, "新理由")
        self.assertEqual(record.ai_hash, "h2")

    async def test_ai_write_keeps_user_override(self) -> None:
        await self.store.set_user("a1", WANT)
        await self.store.set_ai("a1", SKIP, "AI 想压掉", config_hash="h1")
        record = await self.store.get("a1")
        self.assertEqual(record.user_verdict, WANT, "AI 重判不得覆盖用户态度")
        self.assertEqual(record.effective, WANT)

    # ── 迁移 ──────────────────────────────────────────────────────────

    async def test_migrates_legacy_preference_tables(self) -> None:
        legacy_path = Path(self._tmp.name) / "legacy.db"
        await _make_legacy_db(legacy_path)
        store = AttitudeStore(legacy_path)
        await store.initialize()

        a1 = await store.get("a1")
        b1 = await store.get("b1")
        self.assertEqual(a1.user_verdict, WANT)
        self.assertEqual(b1.user_verdict, SKIP)

    async def test_migration_runs_only_once(self) -> None:
        legacy_path = Path(self._tmp.name) / "legacy2.db"
        await _make_legacy_db(legacy_path)
        store = AttitudeStore(legacy_path)
        await store.initialize()

        # 用户把迁移来的「想去」改成「再看看」
        await store.set_user("a1", MAYBE)

        # 模拟进程重启：新实例重新 initialize，不能把 a1 又拉回想去
        store2 = AttitudeStore(legacy_path)
        await store2.initialize()
        self.assertEqual((await store2.get("a1")).user_verdict, MAYBE)

    async def test_migration_absent_tables_is_safe(self) -> None:
        store = AttitudeStore(Path(self._tmp.name) / "empty.db")
        await store.initialize()  # 没有旧表也不应抛错
        self.assertEqual(await store.stats(), {WANT: 0, MAYBE: 0, SKIP: 0})

    # ── 统计 ──────────────────────────────────────────────────────────

    async def test_stats_counts_by_effective(self) -> None:
        await self.store.set_user("a1", WANT)
        await self.store.set_ai("a2", SKIP)
        await self.store.set_ai("a3", SKIP)
        await self.store.set_user("a3", MAYBE)  # 覆盖 AI 的 skip

        self.assertEqual(await self.store.stats(), {WANT: 1, MAYBE: 1, SKIP: 1})


if __name__ == "__main__":
    unittest.main()

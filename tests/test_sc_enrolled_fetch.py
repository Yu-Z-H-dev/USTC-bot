"""统一第二课堂快照中的报名状态回归测试。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from modules.secondclass.db import ActivityRepository, SecondClassDB
from modules.secondclass.scanner import ScanSyncService
from pyustc.young import SecondClass


class FakeYS:
    def __init__(self, pages: dict[int, dict]):
        self.pages = pages
        self.calls: list[tuple[str, dict]] = []

    async def get_result(self, url: str, *, params=None):
        params = dict(params or {})
        self.calls.append((url, params))
        return self.pages.get(params.get("pageNo", 1), {"records": [], "total": 0})


def make_activity(
    activity_id: str,
    *,
    applied: bool,
    name: str = "活动",
    end: datetime | None = None,
    module_name: str | None = None,
) -> SecondClass:
    data = {
        "id": activity_id,
        "itemName": name,
        "itemStatus": 28,
        "tel": "",
        "booleanRegistration": int(applied),
        "needSignInfo": "0",
        "conceive": "",
        "itemCategory": "0",
    }
    if end:
        data["st"] = (end - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        data["et"] = end.strftime("%Y-%m-%d %H:%M:%S")
    if module_name:
        data["module"] = "z"
        data["moduleName"] = module_name
    activity = SecondClass(activity_id, data)
    activity.data.clear()
    activity.data.update(data)
    return activity


class EnrolledFetchTest(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_paginates_and_marks_records_applied(self):
        pages = {
            1: {
                "records": [
                    {"id": f"a-{index}", "itemName": str(index)}
                    for index in range(50)
                ],
                "total": 51,
            },
            2: {"records": [{"id": "a-last", "itemName": "最后"}], "total": 51},
        }
        service = ScanSyncService(auth=None)

        activities = await service._fetch_enrolled_list(FakeYS(pages))

        self.assertEqual(len(activities), 51)
        self.assertTrue(all(activity.applied for activity in activities))


class UnifiedSnapshotTest(unittest.IsolatedAsyncioTestCase):
    async def test_merge_enrolled_uses_only_all_table(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.db"
            db = SecondClassDB(path)
            await db.update_all_secondclass([
                make_activity("current", applied=False),
                make_activity("other", applied=True),
            ])

            await db.merge_enrolled([
                make_activity("current", applied=True),
                make_activity("history", applied=True, name="历史活动"),
            ])

            repo = ActivityRepository()
            self.assertEqual(await repo.list_enrolled_ids(path), {"current", "history"})
            self.assertEqual(await repo.count_all(path), 3)
            with sqlite3.connect(path) as connection:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
            self.assertNotIn("enrolled_secondclass", tables)

    async def test_carry_enrolled_from_previous_unified_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            previous = directory / "previous.db"
            current = directory / "current.db"
            await SecondClassDB(previous).update_all_secondclass([
                make_activity("kept", applied=True),
            ])
            await SecondClassDB(current).update_all_secondclass([
                make_activity("new", applied=False),
            ])

            count = await SecondClassDB(current).carry_enrolled_from(previous)

            self.assertEqual(count, 1)
            self.assertEqual(
                await ActivityRepository().list_enrolled_ids(current), {"kept"}
            )

    async def test_recent_finished_activity_inherits_complete_previous_row(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            previous = directory / "previous.db"
            current = directory / "current.db"
            now = datetime(2026, 9, 2, 8, 0)
            await SecondClassDB(previous).update_all_secondclass([
                make_activity(
                    "recent",
                    applied=True,
                    end=now - timedelta(hours=11),
                    module_name="智",
                )
            ])
            current_db = SecondClassDB(current)
            await current_db.update_all_secondclass([])

            count = await current_db.merge_enrolled(
                [make_activity("recent", applied=True)],
                previous_db_path=previous,
                now=now,
            )

            activities = await ActivityRepository().list_enrolled(current)
            self.assertEqual(count, 1)
            self.assertEqual(len(activities), 1)
            self.assertEqual(activities[0].data.get("moduleName"), "智")

    async def test_finished_activity_older_than_one_day_is_not_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            previous = directory / "previous.db"
            current = directory / "current.db"
            now = datetime(2026, 9, 2, 22, 0)
            await SecondClassDB(previous).update_all_secondclass([
                make_activity("old", applied=True, end=now - timedelta(days=1, minutes=1))
            ])
            current_db = SecondClassDB(current)
            await current_db.update_all_secondclass([])

            count = await current_db.merge_enrolled(
                [make_activity("old", applied=True)],
                previous_db_path=previous,
                now=now,
            )

            self.assertEqual(count, 0)
            self.assertEqual(await ActivityRepository().list_enrolled_ids(current), set())

    async def test_prune_expired_enrolled_removes_after_retention(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.db"
            now = datetime(2026, 9, 3, 9, 0)
            db = SecondClassDB(path)
            await db.update_all_secondclass([
                make_activity("old", applied=True, end=now - timedelta(days=1, minutes=1))
            ])

            pruned = await db.prune_expired_enrolled(now)

            self.assertEqual(pruned, 1)
            self.assertEqual(await ActivityRepository().list_enrolled_ids(path), set())

    async def test_prune_expired_enrolled_keeps_within_retention(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.db"
            now = datetime(2026, 9, 3, 9, 0)
            db = SecondClassDB(path)
            await db.update_all_secondclass([
                make_activity("recent", applied=True, end=now - timedelta(hours=20))
            ])

            pruned = await db.prune_expired_enrolled(now)

            self.assertEqual(pruned, 0)
            self.assertEqual(
                await ActivityRepository().list_enrolled_ids(path), {"recent"}
            )

    async def test_detail_upsert_preserves_applied_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.db"
            db = SecondClassDB(path)
            await db.update_all_secondclass([
                make_activity("detail", applied=True)
            ])

            await db.upsert_all_batch([
                make_activity("detail", applied=False, module_name="智")
            ])

            activities = await ActivityRepository().list_enrolled(path)
            self.assertEqual(len(activities), 1)
            self.assertEqual(activities[0].data.get("moduleName"), "智")

    async def test_existing_legacy_table_is_dropped(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.db"
            with sqlite3.connect(path) as connection:
                connection.execute("CREATE TABLE enrolled_secondclass (id TEXT)")

            SecondClassDB(path)

            with sqlite3.connect(path) as connection:
                table = connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'enrolled_secondclass'"
                ).fetchone()
            self.assertIsNone(table)


if __name__ == "__main__":
    unittest.main()

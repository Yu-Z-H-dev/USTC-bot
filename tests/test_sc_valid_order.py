"""list_valid 排序回归测试 — 系列在前、单次按举办时间升序、待定排末。"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from modules.secondclass.db import ActivityRepository, SecondClassDB
from pyustc.young import SecondClass


def _mk(uid: str, name: str, series: bool, start: datetime | None, end: datetime | None) -> SecondClass:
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
        "booleanRegistration": 0,
        "needSignInfo": "0",
        "conceive": "",
        "itemCategory": "1" if series else "0",
        "st": start.strftime("%Y-%m-%d %H:%M:%S") if start else None,
        "et": end.strftime("%Y-%m-%d %H:%M:%S") if end else None,
        "form": "0",
    })
    return sc


class ListValidOrderTest(unittest.IsolatedAsyncioTestCase):
    async def test_series_first_then_singles_by_hold_time_null_last(self):
        with TemporaryDirectory() as td:
            db_path = Path(td) / "secondclass_20260831_000000.db"
            series_b = _mk("t-vo-sb", "系列甲", True, None, None)
            series_a = _mk("t-vo-sa", "系列乙", True, None, None)
            single_early = _mk("t-vo-e", "九月的活动", False,
                               datetime(2026, 9, 13, 19, 0, 0),
                               datetime(2026, 9, 13, 21, 0, 0))
            single_late = _mk("t-vo-l", "十月的活动", False,
                              datetime(2026, 10, 1, 9, 0, 0),
                              datetime(2026, 10, 1, 11, 0, 0))
            single_notime = _mk("t-vo-n", "待定活动", False, None, None)

            # 故意乱序写入，验证 DB 层排序而非写入顺序
            await SecondClassDB(db_path).update_all_secondclass([
                single_late, single_notime, series_b, single_early, series_a,
            ])

            result = await ActivityRepository().list_valid(db_path)
            ids = [a.id for a in result]
            # 系列组内部顺序不做约束（"无所谓"），但必须整体在最前
            self.assertEqual(set(ids[:2]), {"t-vo-sb", "t-vo-sa"})
            # 单次项目：按时间升序，待定排末尾
            self.assertEqual(ids[2:], ["t-vo-e", "t-vo-l", "t-vo-n"])

    async def test_valid_status_filter_unchanged(self):
        with TemporaryDirectory() as td:
            db_path = Path(td) / "secondclass_20260831_000001.db"
            applying = _mk("t-vo-app", "报名中", False,
                           datetime(2026, 9, 13, 10, 0, 0),
                           datetime(2026, 9, 13, 12, 0, 0))
            finished = _mk("t-vo-fin", "已结项", False,
                           datetime(2026, 8, 1, 10, 0, 0),
                           datetime(2026, 8, 1, 12, 0, 0))
            finished.data["itemStatus"] = 40  # FINISHED

            await SecondClassDB(db_path).update_all_secondclass([finished, applying])
            result = await ActivityRepository().list_valid(db_path)
            self.assertEqual([a.id for a in result], ["t-vo-app"])


if __name__ == "__main__":
    unittest.main()

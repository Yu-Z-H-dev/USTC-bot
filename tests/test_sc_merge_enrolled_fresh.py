"""回归：已报名项目离开公开列表后，快照时间不能被冻结。

2026-11-29「树之"新叶"小剧场观演」计划 22:00 结束，21:12 平台把 et 改成 21:11；
bot 的 10 份快照全是 22:00，22:01 才提醒结束，用户去签退时窗口已关闭。

根因：merge_enrolled 对不在公开列表里的已报名项目，直接沿用上一份快照整行，
把刚拉到的 `et` 丢掉。本测试锁住"时间/状态以新数据为准、详情字段保留旧值"。
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from pyustc.young import SecondClass

from modules.secondclass.db import SecondClassDB


def _sc(uid: str, st: str, et: str, *, status: int = 28, **extra) -> SecondClass:
    sc = SecondClass(uid, {"id": uid})
    sc.data.clear()
    sc.data.update({
        "id": uid,
        "itemName": "树之新叶",
        "itemStatus": status,
        "st": st,
        "et": et,
        "booleanRegistration": 1,
        "applyNum": 0,
        "peopleNum": 400,
        "validHour": 2.0,
        "needSignInfo": "0",
        "itemCategory": "0",
        "form": "0",
        "conceive": "",
        "tel": "",
    })
    sc.data.update(extra)
    return sc


class MergeEnrolledFreshTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _row(db_path: Path, uid: str) -> dict | None:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM all_secondclass WHERE id = ?", (uid,)).fetchone()
        conn.close()
        return dict(row) if row else None

    async def test_fresh_time_wins_and_details_are_kept(self) -> None:
        prev = self.tmp / "secondclass_20261129_190000.db"
        await SecondClassDB(prev).update_all_secondclass([
            _sc("i1", "2026-11-29 19:00:00", "2026-11-29 22:00:00",
                placeInfo="西区礼堂")
        ])
        # 详情字段打哨兵；apply_num 预置成已补全的 140
        conn = sqlite3.connect(str(prev))
        conn.execute(
            "UPDATE all_secondclass SET module = ?, department = ?, apply_num = 140 WHERE id = ?",
            ('{"sentinel":1}', '{"sentinel":2}', "i1"),
        )
        conn.commit()
        conn.close()

        new = self.tmp / "secondclass_20261129_211500.db"
        await SecondClassDB(new).update_all_secondclass([])
        fresh = _sc("i1", "2026-11-29 19:00:00", "2026-11-29 21:11:00")
        await SecondClassDB(new).merge_enrolled(
            [fresh], previous_db_path=prev, now=datetime(2026, 11, 29, 21, 15)
        )

        row = self._row(new, "i1")
        self.assertIsNotNone(row)
        # 新时间必须生效
        self.assertIn("2026-11-29 21:11:00", row["hold_time"])
        self.assertNotIn("22:00:00", row["hold_time"])
        # 详情字段必须保留
        self.assertEqual(row["module"], '{"sentinel":1}')
        self.assertEqual(row["department"], '{"sentinel":2}')
        self.assertEqual(row["place_info"], "西区礼堂")
        # 参与记录的 applyNum 恒为 0，不能把已补全的 140 抹掉
        self.assertEqual(row["apply_num"], 140)
        self.assertEqual(row["applied"], 1)

    async def test_fresh_status_and_apply_num_override_when_present(self) -> None:
        prev = self.tmp / "secondclass_20261129_190000.db"
        await SecondClassDB(prev).update_all_secondclass([
            _sc("i2", "2026-11-29 19:00:00", "2026-11-29 22:00:00", status=28)
        ])

        new = self.tmp / "secondclass_20261129_211500.db"
        await SecondClassDB(new).update_all_secondclass([])
        fresh = _sc("i2", "2026-11-29 19:00:00", "2026-11-29 21:11:00", status=30)
        fresh.data["applyNum"] = 137
        await SecondClassDB(new).merge_enrolled(
            [fresh], previous_db_path=prev, now=datetime(2026, 11, 29, 21, 15)
        )

        row = self._row(new, "i2")
        self.assertEqual(row["status"], 30)       # 新状态生效
        self.assertEqual(row["apply_num"], 137)   # 新值 > 0 时覆盖

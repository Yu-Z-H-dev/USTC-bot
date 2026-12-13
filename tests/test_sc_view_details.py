"""展示层回归测试：保留期状态标注与差异值格式化。"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from modules.secondclass.view import format_change_value, get_status_text
from pyustc.young import SecondClass


def make_activity(end: datetime | None, applied: bool = True, activity_id: str = "view-1") -> SecondClass:
    data = {
        "id": activity_id,
        "itemName": "测试活动",
        "itemStatus": 28,
        "booleanRegistration": int(applied),
    }
    if end:
        data["st"] = (end - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        data["et"] = end.strftime("%Y-%m-%d %H:%M:%S")
    activity = SecondClass(activity_id, data)
    activity.data.clear()
    activity.data.update(data)
    return activity


class ViewDetailTest(unittest.TestCase):
    def test_retained_finished_activity_is_tagged(self):
        ended = datetime.now() - timedelta(hours=1)
        self.assertEqual(
            get_status_text(make_activity(ended)),
            "已结束（信息保留至次日）",
        )

    def test_upcoming_applied_activity_keeps_original_status(self):
        upcoming = datetime.now() + timedelta(hours=3)
        self.assertEqual(get_status_text(make_activity(upcoming)), "报名结束")

    def test_change_value_formats_period_and_place(self):
        self.assertEqual(
            format_change_value(
                "hold_time",
                {"start": "2026-09-01 19:00:00", "end": "2026-09-01 21:00:00"},
            ),
            "2026-09-01 19:00:00 ~ 2026-09-01 21:00:00",
        )
        self.assertEqual(format_change_value("place_info", "东区礼堂"), "东区礼堂")
        self.assertEqual(format_change_value("place_info", None), "未提供")


if __name__ == "__main__":
    unittest.main()

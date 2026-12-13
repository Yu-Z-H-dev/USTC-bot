"""mapper 的 DB 行 ↔ SecondClass 往返转换测试。

重点防止「读出来后写回去会丢字段」这类隐性数据损坏：
`secondclass_to_db_row` 会写回全部列，因此 `secondclass_from_db_row`
必须把对应字段都读出来，否则「从库读出 → 深更新 → 写回」会静默清空数据。

历史上正是这类不对称导致过「全部【重】重叠标签消失」的线上问题。
"""

import importlib
import sys
import unittest
from pathlib import Path

_PROJECT = Path(__file__).resolve().parents[1]
if str(_PROJECT) not in sys.path:
    sys.path.insert(0, str(_PROJECT))

mapper = importlib.import_module("modules.secondclass.mapper")
from_db_row = mapper.secondclass_from_db_row
to_db_row = mapper.secondclass_to_db_row


def _row(**over):
    """一个最小的合法快照行；用 over 覆盖任意列。"""
    base = {
        "id": "act_1",
        "name": "测试活动",
        "status": 26,
        "tel": "",
        "conceive": "",
        "is_series": 0,
        "need_sign_info": 0,
        "applied": 0,
        "scan_timestamp": 0,
        "deep_scaned": 0,
        "deep_scaned_time": None,
        "create_time": None,
        "apply_time": None,
        "hold_time": None,
        "valid_hour": None,
        "apply_num": None,
        "apply_limit": None,
        "module": None,
        "department": None,
        "labels": None,
        "place_info": None,
        "children_id": None,
        "parent_id": None,
        "participation_form": None,
        "is_overlap": 0,
        "overlap_reason": None,
    }
    base.update(over)
    return base


class OverlapRoundTripTest(unittest.TestCase):
    """重叠标记是派生列，但往返必须保留，否则写回时会静默清空。"""

    def test_overlap_marks_survive_round_trip(self):
        row = _row(is_overlap=1, overlap_reason="与已报名活动时间重叠：X")
        back = to_db_row(from_db_row(row))
        self.assertEqual(back["is_overlap"], 1)
        self.assertEqual(back["overlap_reason"], "与已报名活动时间重叠：X")

    def test_no_overlap_stays_zero(self):
        back = to_db_row(from_db_row(_row(is_overlap=0, overlap_reason=None)))
        self.assertEqual(back["is_overlap"], 0)
        self.assertIsNone(back["overlap_reason"])

    def test_missing_overlap_columns_tolerated(self):
        """老快照可能没有这两列 → 不能抛错，按无标记处理。"""
        row = _row()
        row.pop("is_overlap")
        row.pop("overlap_reason")
        back = to_db_row(from_db_row(row))
        self.assertEqual(back["is_overlap"], 0)
        self.assertIsNone(back["overlap_reason"])


class FieldSymmetryTest(unittest.TestCase):
    """逐列检查 DB 列 ↔ data 键 的往返一致性。"""

    def test_core_fields_round_trip(self):
        row = _row(
            name="活动A",
            status=27,
            tel="0551-1234",
            conceive="构想内容",
            is_series=1,
            need_sign_info=1,
            applied=1,
            valid_hour=2.5,
            apply_num=30,
            apply_limit=50,
            place_info="东区体育馆",
            parent_id="parent_9",
            participation_form=1,
        )
        back = to_db_row(from_db_row(row))
        self.assertEqual(back["name"], "活动A")
        self.assertEqual(back["status"], 27)
        self.assertEqual(back["tel"], "0551-1234")
        self.assertEqual(back["conceive"], "构想内容")
        self.assertEqual(back["is_series"], 1)
        self.assertEqual(back["need_sign_info"], 1)
        self.assertEqual(back["applied"], 1)
        self.assertEqual(back["valid_hour"], 2.5)
        self.assertEqual(back["apply_num"], 30)
        self.assertEqual(back["apply_limit"], 50)          # peopleNum ↔ apply_limit
        self.assertEqual(back["place_info"], "东区体育馆")
        self.assertEqual(back["parent_id"], "parent_9")
        self.assertEqual(str(back["participation_form"]), "1")

    def test_time_periods_round_trip(self):
        hold = '{"start": "2026-09-10 14:00:00", "end": "2026-09-10 16:00:00"}'
        apply_t = '{"start": "2026-09-01 09:00:00", "end": "2026-09-05 18:00:00"}'
        row = _row(hold_time=hold, apply_time=apply_t)
        back = to_db_row(from_db_row(row))
        self.assertEqual(back["hold_time"], hold)
        self.assertEqual(back["apply_time"], apply_t)

    def test_module_and_department_round_trip(self):
        import json
        row = _row(
            module='{"value": "5", "text": "劳"}',
            department='{"id": "d1", "name": "计算机学院", "level": 2}',
            labels='[{"id": "l1", "name": "体育"}]',
        )
        back = to_db_row(from_db_row(row))
        # json.dumps 默认把非 ASCII 转义，故解析后比较而非字面包含
        self.assertEqual(json.loads(back["module"])["text"], "劳")
        self.assertEqual(json.loads(back["department"])["name"], "计算机学院")
        self.assertEqual(json.loads(back["labels"])[0]["name"], "体育")


class LabelNamesTest(unittest.TestCase):
    """标签名不能被逐字符拆开。

    pyustc 的 SecondClass.labels 是
        map(Label, itemLable.split(","), lableNames)
    —— map 会**迭代** lableNames。若加载时把它 join 成字符串，就会逐字符配对，
    把「讲座」拆成「讲」「座」，且每轮往返进一步漂移。
    生产快照曾 424/424 条标签名全部退化为单字符。
    """

    LABELS = [
        {"id": "L1", "name": "讲座"},
        {"id": "L2", "name": "实践"},
        {"id": "L3", "name": "文艺"},
    ]

    def test_lable_names_kept_as_list(self):
        import json
        sc = from_db_row(_row(labels=json.dumps(self.LABELS, ensure_ascii=False)))
        self.assertIsInstance(sc.data["lableNames"], list)
        self.assertEqual(sc.data["lableNames"], ["讲座", "实践", "文艺"])

    def test_labels_not_corrupted_across_repeated_round_trips(self):
        import json
        expect = [("L1", "讲座"), ("L2", "实践"), ("L3", "文艺")]
        row = _row(labels=json.dumps(self.LABELS, ensure_ascii=False))
        for cycle in range(5):
            sc = from_db_row(row)
            got = [(l.id, l.name) for l in sc.labels]
            self.assertEqual(got, expect, f"第 {cycle} 轮往返后标签被损坏: {got}")
            row = to_db_row(sc)

    def test_single_label_round_trip(self):
        import json
        row = _row(labels=json.dumps([{"id": "L1", "name": "体育"}], ensure_ascii=False))
        back = to_db_row(from_db_row(row))
        sc = from_db_row(back)
        self.assertEqual([(l.id, l.name) for l in sc.labels], [("L1", "体育")])

    def test_api_string_shape_not_char_split(self):
        """young 接口返回的 lableNames 是逗号串，写入侧必须按逗号切分。

        这是损坏的真正源头：pyustc 的 labels 属性用 map() 迭代 lableNames，
        字符串会被逐字符消费。所以写入侧不能依赖该属性，必须自己对齐。
        """
        import json
        from pyustc.young import SecondClass

        sc = SecondClass("s1", {})
        sc.data.clear()
        sc.data.update({
            "id": "s1", "itemName": "活动", "itemStatus": 26,
            "tel": "", "conceive": "",
            "itemLable": "L1,L2", "lableNames": "讲座,实践",   # ← 字符串形态
        })
        row = to_db_row(sc)
        self.assertEqual(
            json.loads(row["labels"]),
            [{"id": "L1", "name": "讲座"}, {"id": "L2", "name": "实践"}],
        )

    def test_api_list_shape_still_works(self):
        import json
        from pyustc.young import SecondClass

        sc = SecondClass("s2", {})
        sc.data.clear()
        sc.data.update({
            "id": "s2", "itemName": "活动", "itemStatus": 26,
            "tel": "", "conceive": "",
            "itemLable": "L1,L2", "lableNames": ["体育", "艺术"],   # ← 列表形态
        })
        row = to_db_row(sc)
        self.assertEqual(
            json.loads(row["labels"]),
            [{"id": "L1", "name": "体育"}, {"id": "L2", "name": "艺术"}],
        )


class ExtractActivityMetaTest(unittest.TestCase):
    """偏好冻结元数据必须取到可读文本，不能用数据库列名当 data 键。"""

    def test_meta_uses_readable_values(self):
        import json

        import modules.secondclass as sc_mod

        row = _row(
            module=json.dumps({"value": "5", "text": "劳"}),
            department=json.dumps({"id": "d1", "name": "计算机学院", "level": 2}),
            labels=json.dumps([{"id": "L1", "name": "体育"}], ensure_ascii=False),
            conceive="构想内容",
        )
        meta = sc_mod._extract_activity_meta(from_db_row(row))
        # module 要文本「劳」而不是 value「5」
        self.assertEqual(meta["module"], "劳")
        self.assertEqual(meta["department"], "计算机学院")
        self.assertEqual(meta["labels"], "体育")
        self.assertEqual(meta["conceive"], "构想内容")
        self.assertEqual(meta["name"], "测试活动")

    def test_meta_none_for_empty(self):
        import modules.secondclass as sc_mod
        self.assertIsNone(sc_mod._extract_activity_meta(None))


if __name__ == "__main__":
    unittest.main()

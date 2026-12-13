"""学时公示结论测试（`mobile/item/queryItemHoursById`）。

2026-11-08 抓包确认的语义：
- 参数名是 `itemId`（用 `id` 会返回「服务器开小差了」）
- 只支持 GET（POST 返回「没有权限」）
- `result.booleanPublicity`：1 = 公示名单中有我，0 = 没有，null = 还没到学时流程
- `result.flag`：公示窗口是否仍开着
- `result.publicitySt/Et`：公示起止时间

为什么要这一层：项目进入「学时公示中」**不等于**你拿到学时 —— 公示名单
里可能压根没有你（缺签到、漏交作品、名单录错）。这才是要申诉的情形，
只看 itemStatus 是看不出来的。
"""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock

from pyustc.young.second_class import Status

from modules.secondclass.item_hours import (
    ItemHours,
    describe,
    fetch_one,
    needs_query,
)


def _ys(result: dict | None = None, *, success: bool = True,
        message: str = "操作成功！", raise_exc: Exception | None = None):
    """构造一个假的 YouthService，记录被调用的参数。"""
    ys = MagicMock()
    if raise_exc is not None:
        ys.request = AsyncMock(side_effect=raise_exc)
    else:
        ys.request = AsyncMock(return_value={
            "success": success, "message": message, "result": result,
        })
    return ys


class FetchOneTest(unittest.IsolatedAsyncioTestCase):
    async def test_uses_itemId_param_and_get(self) -> None:
        """参数名必须是 itemId —— 用 id 服务端会 500。"""
        ys = _ys({"booleanPublicity": 1, "flag": True,
                  "publicitySt": "2026-11-08 01:01:43",
                  "publicityEt": "2026-11-11 01:01:43"})
        hours = await fetch_one(ys, "a1")

        args, kwargs = ys.request.call_args
        self.assertEqual(args[0], "mobile/item/queryItemHoursById")
        self.assertEqual(args[1], "get")
        self.assertEqual(kwargs["params"], {"itemId": "a1"})
        self.assertEqual(hours.in_publicity, 1)
        self.assertTrue(hours.granted)
        self.assertTrue(hours.active)
        self.assertTrue(hours.known)

    async def test_not_in_list(self) -> None:
        ys = _ys({"booleanPublicity": 0, "flag": True})
        hours = await fetch_one(ys, "a1")
        self.assertEqual(hours.in_publicity, 0)
        self.assertFalse(hours.granted)
        self.assertTrue(hours.known)

    async def test_null_means_not_started(self) -> None:
        """报名中的项目返回 booleanPublicity=null，不能当成"未获得"。"""
        ys = _ys({"booleanPublicity": None, "flag": False})
        hours = await fetch_one(ys, "a1")
        self.assertIsNone(hours.in_publicity)
        self.assertFalse(hours.known, "null 不能当成未获得")

    async def test_server_error_is_recorded_not_raised(self) -> None:
        ys = _ys({"anything": 1}, success=False, message="服务器开小差了")
        hours = await fetch_one(ys, "a1")
        self.assertFalse(hours.known)
        self.assertIn("服务器开小差", hours.error)

    async def test_network_exception_is_swallowed(self) -> None:
        ys = _ys(raise_exc=RuntimeError("timeout"))
        hours = await fetch_one(ys, "a1")
        self.assertFalse(hours.known)
        self.assertIn("timeout", hours.error)

    async def test_missing_item_id(self) -> None:
        ys = _ys({})
        hours = await fetch_one(ys, "")
        self.assertFalse(hours.known)


class DescribeTest(unittest.TestCase):
    """项目阶段 + 名单结论 → 一句人话。"""

    def _note(self, status, in_pub, valid_hour=1.5, end=None, active=True):
        return describe(status, ItemHours("a1", in_pub, active, None, end), valid_hour)

    def test_publicity_with_me(self) -> None:
        text = self._note(Status.HOUR_PUBLIC, 1, end="2026-11-11 01:01:43")
        self.assertIn("已在学时公示名单", text)
        self.assertIn("1.5 学时", text)
        self.assertIn("公示至 11-11", text)
        self.assertNotIn("申诉", text)

    def test_publicity_without_me_is_appealable(self) -> None:
        text = self._note(Status.HOUR_PUBLIC, 0, end="2026-11-11 01:01:43")
        self.assertIn("不在学时公示名单", text)
        self.assertIn("可申诉", text)

    def test_append_publicity_same_handling(self) -> None:
        self.assertIn("不在学时公示名单",
                      self._note(Status.HOUR_APPEND_PUBLIC, 0))

    def test_public_ended(self) -> None:
        self.assertIn("等待学时审核", self._note(Status.PUBLIC_ENDED, 1))
        self.assertIn("可申诉", self._note(Status.PUBLIC_ENDED, 0))

    def test_hour_applying(self) -> None:
        self.assertIn("学时审核中", self._note(Status.HOUR_APPLYING, 1))
        self.assertIn("可申诉", self._note(Status.HOUR_APPLYING, 0))

    def test_approved(self) -> None:
        self.assertIn("已获得", self._note(Status.HOUR_APPROVED, 1))
        self.assertIn("请申诉", self._note(Status.HOUR_APPROVED, 0))

    def test_finished(self) -> None:
        self.assertIn("已获得", self._note(Status.FINISHED, 1))
        self.assertIn("未获得", self._note(Status.FINISHED, 0))

    def test_rejected_always_appeal(self) -> None:
        """学时驳回：无论名单里有没有你，都要申诉。"""
        for in_pub in (0, 1):
            text = self._note(Status.HOUR_REJECTED, in_pub)
            self.assertIn("驳回", text)
            self.assertIn("申诉", text)

    def test_abnormal(self) -> None:
        self.assertIn("异常结项", self._note(Status.ABNORMAL, 0))

    def test_not_in_hour_flow_hidden(self) -> None:
        """报名中/已报名未开始时不该冒出一句学时结论。"""
        for status in (Status.APPLYING, Status.PUBLISHED, Status.APPLY_ENDED):
            self.assertEqual(self._note(status, None), "")

    def test_unknown_result_hidden(self) -> None:
        """接口没给结论（None）时不显示，避免误报"没拿到"。"""
        self.assertEqual(describe(Status.HOUR_PUBLIC, None, 1.0), "")
        self.assertEqual(self._note(Status.HOUR_PUBLIC, None), "")

    def test_no_hour_amount(self) -> None:
        """validHour 缺失时不要显示 "None 学时"。"""
        text = self._note(Status.HOUR_APPROVED, 1, valid_hour=None)
        self.assertNotIn("None", text)
        self.assertIn("已获得", text)


class NeedsQueryTest(unittest.TestCase):
    def test_skips_pre_apply_states(self) -> None:
        for status in (Status.APPLYING, Status.PUBLISHED):
            self.assertFalse(needs_query(status), f"{status.name} 不该查询")

    def test_queries_hour_flow_states(self) -> None:
        for status in (Status.HOUR_PUBLIC, Status.HOUR_APPEND_PUBLIC,
                       Status.PUBLIC_ENDED, Status.HOUR_APPLYING,
                       Status.HOUR_APPROVED, Status.HOUR_REJECTED,
                       Status.FINISHED, Status.ABNORMAL):
            self.assertTrue(needs_query(status), f"{status.name} 应该查询")


if __name__ == "__main__":
    unittest.main()


class FetchMyParticipationsTest(unittest.IsolatedAsyncioTestCase):
    """`/sc_info` 的主数据源：平台「我的参与」列表。

    快照不能胜任：它的 status 是活动目录的状态（活动还开着就一直是 26），
    而且会按「举办结束超 24 小时」清理已报名项目 —— 学时公示中的那批正好
    被删掉。
    """

    async def test_builds_objects_and_marks_enrolled(self) -> None:
        import modules.secondclass as sc
        from unittest.mock import patch

        records = [
            {"id": "r1", "itemName": "力学讲座", "itemStatus": 30,
             "booleanRegistration": 0, "validHour": 1.5},
            {"id": "r2", "itemName": "万佛湖骑游", "itemStatus": 30,
             "booleanRegistration": 0, "validHour": 4.5},
        ]
        ys = MagicMock()
        ys.get_result = AsyncMock(return_value={"records": records, "total": 2})
        ys.__aexit__ = AsyncMock()

        with patch.object(sc, "_auth", MagicMock(
                create_youth_service=AsyncMock(return_value=ys))):
            acts = await sc._fetch_my_participations()

        self.assertEqual([a.id for a in acts], ["r1", "r2"])
        # 平台这个字段恒为 0，必须自己补上，否则卡片不显示【已报名】
        self.assertTrue(all(a.applied for a in acts))
        # 状态来自参与记录（30 = 学时公示中），不是活动目录
        self.assertEqual(acts[0].status, Status.HOUR_PUBLIC)
        self.assertEqual(acts[0].valid_hour, 1.5)

    async def test_dedupes_by_id(self) -> None:
        import modules.secondclass as sc
        from unittest.mock import patch

        records = [{"id": "r1", "itemName": "A", "itemStatus": 30}] * 3
        ys = MagicMock()
        ys.get_result = AsyncMock(return_value={"records": records, "total": 3})
        ys.__aexit__ = AsyncMock()

        with patch.object(sc, "_auth", MagicMock(
                create_youth_service=AsyncMock(return_value=ys))):
            acts = await sc._fetch_my_participations()

        self.assertEqual(len(acts), 1)

    async def test_returns_empty_without_auth(self) -> None:
        import modules.secondclass as sc
        from unittest.mock import patch

        with patch.object(sc, "_auth", None):
            self.assertEqual(await sc._fetch_my_participations(), [])

    async def test_returns_empty_on_api_failure(self) -> None:
        import modules.secondclass as sc
        from unittest.mock import patch

        ys = MagicMock()
        ys.get_result = AsyncMock(side_effect=RuntimeError("boom"))
        ys.__aexit__ = AsyncMock()

        with patch.object(sc, "_auth", MagicMock(
                create_youth_service=AsyncMock(return_value=ys))):
            self.assertEqual(await sc._fetch_my_participations(), [])

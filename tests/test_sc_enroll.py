"""报名预检与补位队列测试。

对应规格 docs/secondclass_behavior_spec.md §5（检查顺序）、§7（补位队列）。
重点锁住：
  - 满员一定进监控；「满员 + 冲突」同时汇报且仍进监控；
  - 只有冲突（不满员）不进监控；
  - 课表冲突要用户确认，不能自动报；
  - 服务端说"名额已满"时也要转成监控态；
  - 队列落库、去重、重试计数、状态流转。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from pyustc.young import SecondClass
from pyustc.young.second_class import Status

from modules.secondclass.enroll_queue import (
    CONFIRMED,
    EXPIRED,
    WAITING,
    EnrollQueueStore,
)
from modules.secondclass.enroll_service import (
    Conflict,
    EnrollmentService,
    EnrollStatus,
)


def _activity(
    aid: str = "a1",
    name: str = "编程工作坊",
    *,
    status: int = Status.APPLYING.code,
    apply_num: int = 5,
    limit: int = 100,
    applied: bool = False,
    need_sign_info: bool = False,
    hold: tuple[str, str] | None = ("2026-11-05 19:00:00", "2026-11-05 21:00:00"),
) -> SecondClass:
    data = {
        "itemName": name,
        "itemStatus": status,
        "itemCategory": "0",
        "module": "1",
        "moduleName": "创新创业",
        "bussinessDeptName": "测试部门",
        "validHour": 2,
        "applyNum": apply_num,
        "peopleNum": limit,
        "booleanRegistration": 1 if applied else 0,
        "needSignInfo": "1" if need_sign_info else "0",
        "conceive": "",
        "description": "",
    }
    if hold:
        data["st"], data["et"] = hold
    obj = SecondClass(aid, data=data)
    # pyustc 的 SecondClass 是按 id 缓存单例，跨用例复用同一 id 会拿到旧数据，
    # 这里强制刷新 data，保证每个用例看到的是自己构造的活动。
    obj.data = data
    return obj


class FakeYouthService:
    async def __aexit__(self, *args):
        return False


class FakeAuth:
    async def create_youth_service(self):
        return FakeYouthService()


class EnrollQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = EnrollQueueStore(Path(self._tmp.name) / "prefs.db")
        await self.store.initialize()

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def test_add_and_list(self) -> None:
        await self.store.add("a1", reason="full")
        items = await self.store.list_waiting()
        self.assertEqual([i.activity_id for i in items], ["a1"])
        self.assertEqual(items[0].state, WAITING)
        self.assertEqual(items[0].reason, "full")

    async def test_add_twice_keeps_state_but_updates_reason(self) -> None:
        await self.store.add("a1", reason="full", now=100)
        await self.store.add("a1", reason="full_conflict", now=200)
        item = await self.store.get("a1")
        self.assertEqual(item.reason, "full_conflict")
        self.assertEqual(item.added_at, 100, "重复加入不应刷新加入时间")

    async def test_record_try_increments(self) -> None:
        await self.store.add("a1")
        await self.store.record_try("a1", now=300)
        await self.store.record_try("a1", now=400)
        item = await self.store.get("a1")
        self.assertEqual(item.tries, 2)
        self.assertEqual(item.last_try_at, 400)

    async def test_mark_notified_dedupes_by_key(self) -> None:
        await self.store.add("a1")
        self.assertTrue(await self.store.mark_notified("a1", "conflict:b2"))
        self.assertFalse(await self.store.mark_notified("a1", "conflict:b2"))
        self.assertTrue(await self.store.mark_notified("a1", "conflict:c3"))

    async def test_state_transitions_and_stats(self) -> None:
        await self.store.add("a1")
        await self.store.add("a2")
        await self.store.update_state("a1", CONFIRMED)
        await self.store.update_state("a2", EXPIRED, reason="deadline")

        stats = await self.store.stats()
        self.assertEqual(stats[CONFIRMED], 1)
        self.assertEqual(stats[EXPIRED], 1)
        self.assertEqual(stats[WAITING], 0)
        self.assertEqual([i.activity_id for i in await self.store.list_waiting()], [])

    async def test_remove(self) -> None:
        await self.store.add("a1")
        await self.store.remove("a1")
        self.assertIsNone(await self.store.get("a1"))


class EnrollmentServiceTest(unittest.IsolatedAsyncioTestCase):
    def _service(self, *, conflict=None, schedule=None) -> EnrollmentService:
        async def finder(_activity):
            return conflict

        def checker(_activity):
            return schedule

        return EnrollmentService(
            FakeAuth(),
            conflict_finder=finder,
            schedule_checker=checker,
        )

    async def test_already_applied(self) -> None:
        out = await self._service().attempt(_activity(applied=True))
        self.assertIs(out.status, EnrollStatus.ALREADY)
        self.assertFalse(out.should_monitor)

    async def test_not_applyable_status(self) -> None:
        out = await self._service().attempt(_activity(status=Status.APPLY_ENDED.code))
        self.assertIs(out.status, EnrollStatus.NOT_APPLYABLE)
        self.assertIn("不可报名", out.message)
        self.assertFalse(out.should_monitor)

    async def test_need_sign_info(self) -> None:
        out = await self._service().attempt(_activity(need_sign_info=True))
        self.assertIs(out.status, EnrollStatus.NEED_SIGN_INFO)
        self.assertIn("签署", out.message)
        self.assertFalse(out.should_monitor)

    async def test_full_goes_to_monitor(self) -> None:
        out = await self._service().attempt(_activity(apply_num=100, limit=100))
        self.assertIs(out.status, EnrollStatus.FULL)
        self.assertTrue(out.should_monitor)
        self.assertIn("名额已满", out.message)

    async def test_full_and_conflict_reports_both_and_monitors(self) -> None:
        conflict = Conflict("b1", "羽毛球赛", "11-05 18:00~20:00")
        out = await self._service(conflict=conflict).attempt(_activity(apply_num=100, limit=100))
        self.assertIs(out.status, EnrollStatus.FULL_CONFLICT)
        self.assertTrue(out.should_monitor, "满员且冲突仍然要进监控")
        self.assertIn("名额已满", out.message)
        self.assertIn("羽毛球赛", out.message)
        self.assertIn("11-05 18:00~20:00", out.message)

    async def test_conflict_only_does_not_monitor(self) -> None:
        conflict = Conflict("b1", "羽毛球赛")
        out = await self._service(conflict=conflict).attempt(_activity())
        self.assertIs(out.status, EnrollStatus.CONFLICT)
        self.assertIn("羽毛球赛", out.message)
        self.assertFalse(out.should_monitor)

    async def test_schedule_conflict_requires_confirmation(self) -> None:
        out = await self._service(schedule="周一 07:00-19:00").attempt(_activity())
        self.assertIs(out.status, EnrollStatus.SCHEDULE_CONFLICT)
        self.assertIn("确认", out.message)
        self.assertFalse(out.should_monitor)

    async def test_schedule_confirmed_proceeds_to_apply(self) -> None:
        with patch.object(SecondClass, "apply", AsyncMock(return_value=True)):
            out = await self._service(schedule="周一 07:00-19:00").attempt(
                _activity(), confirm_schedule=True
            )
        self.assertIs(out.status, EnrollStatus.OK)

    async def test_apply_success(self) -> None:
        with patch.object(SecondClass, "apply", AsyncMock(return_value=True)):
            out = await self._service().attempt(_activity())
        self.assertIs(out.status, EnrollStatus.OK)
        self.assertIn("已报名", out.message)
        self.assertIn("11-05", out.message)

    async def test_server_says_full_goes_to_monitor(self) -> None:
        with patch.object(SecondClass, "apply",
                          AsyncMock(side_effect=RuntimeError("报名名额已满"))):
            out = await self._service().attempt(_activity())
        self.assertIs(out.status, EnrollStatus.FULL)
        self.assertTrue(out.should_monitor)

    async def test_server_rejects_other_reason(self) -> None:
        with patch.object(SecondClass, "apply",
                          AsyncMock(side_effect=RuntimeError("活动已结束"))):
            out = await self._service().attempt(_activity())
        self.assertIs(out.status, EnrollStatus.SERVER_REJECTED)
        self.assertIn("活动已结束", out.message)
        self.assertFalse(out.should_monitor)

    async def test_network_error(self) -> None:
        with patch.object(SecondClass, "apply",
                          AsyncMock(side_effect=TimeoutError("timed out"))):
            out = await self._service().attempt(_activity())
        self.assertIs(out.status, EnrollStatus.NETWORK_ERROR)
        self.assertIn("接口异常", out.message)
        self.assertFalse(out.should_monitor)

    async def test_unlimited_capacity_never_full(self) -> None:
        """applyLimit=0 表示不限名额，不能判成满员。"""
        with patch.object(SecondClass, "apply", AsyncMock(return_value=True)):
            out = await self._service().attempt(_activity(apply_num=999, limit=0))
        self.assertIs(out.status, EnrollStatus.OK)

    async def test_refresher_failure(self) -> None:
        async def refresher(_aid):
            return None

        service = EnrollmentService(FakeAuth(), refresher=refresher)
        out = await service.attempt(_activity())
        self.assertIs(out.status, EnrollStatus.NO_INFO)


if __name__ == "__main__":
    unittest.main()

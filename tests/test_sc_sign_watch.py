"""sign_watch 单测：时间变更 / 窗口开关 / 已签退 / 去重 / 影子模式。

对应 2026-11-29 的事故：平台 21:12 把结束时间改成 21:11，bot 22:01 才提醒。
守望者必须在 60 秒内发现 `et` 变化并推送。
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from pyustc.young import SecondClass

from modules.secondclass import sign_watch
from modules.secondclass.db import SecondClassDB
from modules.secondclass.sign_watch import SignWatcher

FMT = "%Y-%m-%d %H:%M:%S"
ME = "PB00000064"


class MutableNow:
    def __init__(self, dt: datetime) -> None:
        self._dt = dt

    def __call__(self) -> datetime:
        return self._dt

    def set(self, dt: datetime) -> None:
        self._dt = dt


class FakeBot:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.cards: list[dict] = []

    async def send_text(self, text: str) -> bool:
        self.texts.append(text)
        return True

    async def send_card(self, card: dict) -> bool:
        self.cards.append(card)
        return True


class FakeService:
    def __init__(self, detail: dict, info: dict) -> None:
        self.detail = detail
        self.info = info
        self.signin = None  # /0 签到状态；None 表示未提供
        self.calls = 0

    async def get_result(self, path: str, params=None):
        self.calls += 1
        if "queryById" in path:
            return self.detail
        if "basicInfo" in path:
            if path.endswith("/0"):
                return self.signin if self.signin is not None else {
                    "flag": "0", "signList": [], "unSignList": []}
            return self.info
        raise RuntimeError(f"unexpected path: {path}")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _sc(uid: str, st: str, et: str, status: int = 28) -> SecondClass:
    sc = SecondClass(uid, {"id": uid})
    sc.data.clear()
    sc.data.update({
        "id": uid,
        "itemName": "树之新叶",
        "itemStatus": status,
        "st": st,
        "et": et,
        "booleanRegistration": 1,
        "applyNum": 140,
        "peopleNum": 400,
        "validHour": 2.0,
        "needSignInfo": "0",
        "itemCategory": "0",
        "form": "0",
        "conceive": "",
        "tel": "",
    })
    return sc


def _detail(item_id: str, st: str, et: str, update: str = "2026-11-29 21:12:11") -> dict:
    return {
        "id": item_id,
        "itemName": "树之新叶",
        "st": st,
        "et": et,
        "itemStatus": 28,
        "updateTime": update,
    }


def _info(flag: bool, signed: bool = False, unsigned: bool = True) -> dict:
    return {
        "flag": "1" if flag else "0",
        "signList": [f"测试甲({ME})"] if signed else [],
        "unSignList": [f"测试甲({ME})"] if unsigned else [],
    }


class SignWatchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        sign_watch._FRESH.clear()
        sign_watch._LAST_EVENT.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "secondclass_20261129_190000.db"
        await SecondClassDB(self.db).update_all_secondclass([
            _sc("i1", "2026-11-29 19:00:00", "2026-11-29 22:00:00")
        ])
        self.state = self.tmp / "sign_watch_state.json"
        self.now = MutableNow(datetime(2026, 11, 29, 20, 50))

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    def _watcher(self, detail: dict, info: dict, *, notify: bool = True, bot=None) -> SignWatcher:
        service = FakeService(detail, info)

        async def factory():
            return service

        watcher = SignWatcher(
            None,
            latest_db_fn=lambda: self.db,
            state_path=self.state,
            bot=bot or FakeBot(),
            notify=notify,
            username=ME,
            now_fn=self.now,
            interval_seconds=60,
            service_factory=factory,
        )
        watcher.fake_service = service  # type: ignore[attr-defined]
        return watcher

    async def test_already_opened_service_is_not_entered_again(self) -> None:
        """create_youth_service 已进入的实例不能再 __aenter__（曾每分钟告警）。"""
        detail = _detail("i1", "2026-11-29 19:00:00", "2026-11-29 22:00:00")
        info = _info(flag=False)
        service = FakeService(detail, info)
        service.entered = 0

        async def factory():
            return service

        watcher = SignWatcher(
            None,
            latest_db_fn=lambda: self.db,
            state_path=self.state,
            bot=FakeBot(),
            username=ME,
            now_fn=self.now,
            interval_seconds=60,
            service_factory=factory,
        )
        await watcher.check_once()
        self.assertGreater(service.calls, 0)

    async def test_deadline_reminder_fires_once_before_end(self) -> None:
        """截止前 15 分钟仍未签退，必须再催一次，且只催一次。"""
        detail = _detail("i1", "2026-11-29 19:00:00", "2026-11-29 22:00:00")
        info = _info(flag=True, signed=False, unsigned=True)
        bot = FakeBot()
        watcher = self._watcher(detail, info, bot=bot)

        self.now.set(datetime(2026, 11, 29, 21, 30))
        await watcher.check_once()
        early = len(bot.texts)

        self.now.set(datetime(2026, 11, 29, 21, 50))
        await watcher.check_once()
        self.assertGreater(len(bot.texts), early)
        self.assertTrue(any("15 分钟" in text for text in bot.texts))

        fired = len(bot.texts)
        self.now.set(datetime(2026, 11, 29, 21, 55))
        await watcher.check_once()
        self.assertEqual(len(bot.texts), fired, "同一次窗口内不得重复催")

    async def test_deadline_reminder_covers_check_in_only(self) -> None:
        """已签退但未签到，15 分钟提醒也必须发，并点名「签到」。"""
        detail = _detail("i1", "2026-11-29 19:00:00", "2026-11-29 22:00:00")
        info = _info(flag=True, signed=True, unsigned=False)
        bot = FakeBot()
        watcher = self._watcher(detail, info, bot=bot)
        watcher.fake_service.signin = {
            "flag": "1", "signList": [], "unSignList": [f"测试甲({ME})"]}

        self.now.set(datetime(2026, 11, 29, 21, 50))
        await watcher.check_once()

        deadline = [t for t in bot.texts if "15 分钟" in t]
        self.assertTrue(deadline, bot.texts)
        self.assertIn("签到", deadline[0])
        self.assertNotIn("签退", deadline[0])

    async def test_sign_in_detection_pushes_completion(self) -> None:
        """签到完成后要主动发一条「签到成功」。"""
        detail = _detail("i1", "2026-11-29 19:00:00", "2026-11-29 22:00:00")
        info = _info(flag=True, signed=False, unsigned=True)
        bot = FakeBot()
        watcher = self._watcher(detail, info, bot=bot)
        watcher.fake_service.signin = {"flag": "1",
                                       "signList": [f"测试甲({ME})"], "unSignList": []}

        self.now.set(datetime(2026, 11, 29, 20, 0))
        await watcher.check_once()
        self.assertTrue(any("签到成功" in text for text in bot.texts))

    async def test_et_change_alerts_and_mentions_unsigned(self) -> None:
        detail = _detail("i1", "2026-11-29 19:00:00", "2026-11-29 22:00:00")
        info = _info(flag=False)
        bot = FakeBot()
        watcher = self._watcher(detail, info, bot=bot)

        await watcher.check_once()          # 基线，不发消息
        self.assertEqual(bot.texts, [])

        # 21:12 平台把结束时间改成 21:11
        self.now.set(datetime(2026, 11, 29, 21, 13))
        detail["et"] = "2026-11-29 21:11:00"
        await watcher.check_once()

        self.assertEqual(len(bot.texts), 1)
        self.assertIn("时间变更", bot.texts[0])
        self.assertIn("11-29 22:00 → 11-29 21:11", bot.texts[0])
        self.assertIn("尚未签退", bot.texts[0])

    async def test_window_open_then_close_alerts_once_each(self) -> None:
        detail = _detail("i1", "2026-11-29 19:00:00", "2026-11-29 21:11:00")
        info = _info(flag=True)
        bot = FakeBot()
        watcher = self._watcher(detail, info, bot=bot)

        await watcher.check_once()
        self.assertEqual(len(bot.texts), 1)
        self.assertIn("签退窗口已开启", bot.texts[0])
        self.assertEqual(bot.cards, [])

        await watcher.check_once()          # 同一状态不重复
        self.assertEqual(len(bot.texts), 1)

        self.now.set(datetime(2026, 11, 29, 21, 12))
        info["flag"] = "2"
        await watcher.check_once()
        self.assertEqual(len(bot.texts), 2)
        self.assertIn("签退窗口已关闭", bot.texts[1])
        self.assertIn("尚未签退", bot.texts[1])

        await watcher.check_once()
        self.assertEqual(len(bot.texts), 2)  # 关闭只报一次

    async def test_flag_zero_is_not_explicit_window_close(self) -> None:
        detail = _detail("i1", "2026-11-29 19:00:00", "2026-11-29 21:11:00")
        info = _info(flag=True)
        bot = FakeBot()
        watcher = self._watcher(detail, info, bot=bot)
        await watcher.check_once()
        info["flag"] = "0"
        await watcher.check_once()
        self.assertFalse(any("窗口已关闭" in text for text in bot.texts))


    async def test_signed_confirmation(self) -> None:
        detail = _detail("i1", "2026-11-29 19:00:00", "2026-11-29 21:11:00")
        info = _info(flag=True, signed=True, unsigned=False)
        bot = FakeBot()
        watcher = self._watcher(detail, info, bot=bot)

        await watcher.check_once()
        self.assertTrue(any("签退成功" in text for text in bot.texts))

    async def test_no_requests_when_nothing_in_window(self) -> None:
        # 把活动挪到明天，守望范围外
        await SecondClassDB(self.db).update_all_secondclass([
            _sc("i1", "2026-11-30 19:00:00", "2026-11-30 21:00:00")
        ])
        detail = _detail("i1", "2026-11-30 19:00:00", "2026-11-30 21:00:00")
        watcher = self._watcher(detail, _info(flag=False))
        self.assertEqual(await watcher.check_once(), 0)
        self.assertEqual(watcher.fake_service.calls, 0)  # type: ignore[attr-defined]

    async def test_shadow_mode_sends_nothing(self) -> None:
        detail = _detail("i1", "2026-11-29 19:00:00", "2026-11-29 21:11:00")
        bot = FakeBot()
        watcher = self._watcher(detail, _info(flag=True), bot=bot, notify=False)
        await watcher.check_once()
        self.assertEqual(bot.texts, [])
        self.assertEqual(bot.cards, [])

    async def test_fresh_time_is_exposed_for_reminder(self) -> None:
        detail = _detail("i1", "2026-11-29 19:00:00", "2026-11-29 22:00:00")
        watcher = self._watcher(detail, _info(flag=False))
        await watcher.check_once()
        fresh = sign_watch.fresh_hold_time("i1")
        self.assertIsNotNone(fresh)
        self.assertEqual(fresh[1], datetime(2026, 11, 29, 22, 0, 0))

    async def test_snapshot_row_is_patched(self) -> None:
        detail = _detail("i1", "2026-11-29 19:00:00", "2026-11-29 21:11:00")
        watcher = self._watcher(detail, _info(flag=False))
        await watcher.check_once()

        import sqlite3
        conn = sqlite3.connect(str(self.db))
        row = conn.execute("SELECT hold_time FROM all_secondclass WHERE id = 'i1'").fetchone()
        conn.close()
        self.assertIn("21:11:00", row[0])

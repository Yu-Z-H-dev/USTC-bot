"""Tests for the final EAMS timetable parser/cache behind /course_list."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, time
from types import SimpleNamespace

import httpx
import pytest

from modules.course_assist import course_list as cl
from modules.course_assist.course_list import (
    SemesterTimetable,
    format_all,
    format_week,
    load_cache,
    parse_timetable,
    save_cache,
)


_TEST_ACCOUNT = "TEST1001"


def _vm():
    return {"activities": [
        {
            "courseName": "示例课程甲", "lessonCode": "A1", "weekday": 1,
            "startDate": "08:00", "endDate": "09:40", "weeksArray": list(range(1, 9)),
            "room": "一教101", "campus": "东区", "credits": 3,
        },
        {
            "courseName": "示例课程乙", "lessonCode": "B2", "weekday": 3,
            "startDate": "10:00", "endDate": "11:40", "weeksArray": [1, 3, 5, 7],
            "room": "二教202", "campus": "西区", "credits": 2,
        },
        {
            "courseName": "示例课程丙", "lessonCode": "C3", "weekday": 7,
            "startDate": "14:00", "endDate": "15:40", "weeksArray": [2, 4, 6, 8],
            "room": "", "campus": "", "credits": 1,
        },
        {
            "courseName": "无周次课程", "lessonCode": "D4", "weekday": 2,
            "startDate": "16:00", "endDate": "17:40", "weeksArray": [],
        },
        {
            "courseName": "自定义日期课程", "lessonCode": "E5", "weekday": 5,
            "startDate": "18:00", "endDate": "19:40", "weeksArray": [1],
            "selfDefineDate": True,
        },
    ]}


def test_parse_timetable():
    tt = parse_timetable(
        _vm(), semester_id=42, teach_week=2,
        anchor_monday=date(2026, 9, 7),
    )
    assert len(tt.meetings) == 3
    assert tt.warnings.count("weeks_missing_or_bad_time") == 1
    assert tt.warnings.count("self_defined_skipped") == 1
    first = tt.meetings[0]
    assert (first.weekday, first.start, first.end) == (0, time(8, 0), time(9, 40))
    assert first.weeks == tuple(range(1, 9))
    assert tt.week_of(date(2026, 9, 7)) == 1
    assert tt.week_of(date(2026, 9, 14)) == 2


def test_format_week_and_all():
    tt = parse_timetable(
        _vm(), semester_id=42, teach_week=1,
        anchor_monday=date(2026, 9, 7),
    )
    text = format_week(tt, 1)
    assert "第1周" in text
    assert "示例课程甲" in text
    assert "08:00-09:40" in text
    # 第 3 周有单周课，双周课不应出现
    text3 = format_week(tt, 3)
    assert "示例课程乙" in text3
    assert "示例课程丙" not in text3
    assert "示例课程甲" in format_all(tt)


def test_cache_roundtrip(tmp_path):
    tt = SemesterTimetable(
        semester_id=42,
        anchor_monday=date(2026, 9, 7),
        teach_week_at_fetch=3,
        fetched_at="2026-09-21T10:00:00",
        meetings=parse_timetable(
            _vm(), semester_id=42, teach_week=3,
            anchor_monday=date(2026, 9, 7),
        ).meetings,
    )
    path = tmp_path / "timetable.json"
    save_cache(tt, path)
    assert path.stat().st_mode & 0o777 == 0o600
    loaded = load_cache(path, today=date(2026, 9, 21))
    assert loaded is not None
    assert loaded.semester_id == 42
    assert loaded.meetings == tt.meetings


def test_cache_stale_or_bad(tmp_path):
    path = tmp_path / "timetable.json"
    path.write_text("not json", encoding="utf-8")
    assert load_cache(path) is None


def test_load_cache_defaults_to_campus_date(tmp_path, monkeypatch):
    path = tmp_path / "timetable.json"
    tt = SemesterTimetable(42, date(2026, 9, 7), 1, "2026-09-06T16:00:00+00:00")
    save_cache(tt, path)  # Campus time: 2026-09-07 00:00
    monkeypatch.setattr(cl, "campus_today", lambda: date(2026, 9, 14))
    assert load_cache(path) is not None
    monkeypatch.setattr(cl, "campus_today", lambda: date(2026, 9, 15))
    assert load_cache(path) is None
    assert load_cache(path, max_age_days=None) == tt
    assert load_cache(path, today=date(2026, 9, 6), max_age_days=None) is None


# A cached EAMS client can still hold the login-time selected semester (42).
# Only the fresh page and the existing teaching-week method are authoritative.
class _FakeEAMS:
    _current_semester = 42

    def __init__(self):
        self.username = _TEST_ACCOUNT
        self._client = self
        self.semester = 42
        self.teach_week = 1
        self.page_down = False
        self.print_down = False
        self.bad_print_payload = False
        self.print_requests = []

    def _get_student_id_and_semesters(self):
        return 100001, {}

    async def get_current_teach_week(self):
        if isinstance(self.teach_week, Exception):
            raise self.teach_week
        return self.teach_week

    async def run_eams(self, fn):
        return await fn(self)

    async def get(self, path, *, params=None):
        request = httpx.Request("GET", "https://eams.example.test" + path)
        if path == "/for-std/course-table":
            if self.page_down:
                return httpx.Response(503, request=request)
            return httpx.Response(200, request=request, text=(
                '<select><option value="999">2027年秋季学期</option>'
                f'<option value="{self.semester}" selected="selected">2026年秋季学期</option>'
                '</select><select><option value="2" selected>其他</option></select>'
            ))
        assert path == f"/for-std/course-table/semester/{self.semester}/print-data/100001"
        assert params == {"weekIndex": ""}
        self.print_requests.append(self.semester)
        if self.print_down:
            return httpx.Response(503, request=request)
        vm = _vm()
        vm["activities"][0]["courseName"] = f"示例学期{self.semester}课程"
        payload = {} if self.bad_print_payload else {"studentTableVm": vm}
        return httpx.Response(200, request=request, json=payload)


@pytest.fixture
def timetable_command(tmp_path, monkeypatch):
    clock = SimpleNamespace(today=date(2026, 9, 7))
    monkeypatch.setattr(cl, "campus_today", lambda: clock.today)

    class ClockedDatetime(cl.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.combine(clock.today, time(12), tzinfo=tz)

    monkeypatch.setattr(cl, "datetime", ClockedDatetime)
    monkeypatch.setattr("src.accounts.split_account_arg", lambda args, **kw: (None, args, None))
    eams = _FakeEAMS()
    handler = cl.CourseListHandler(lambda: eams, tmp_path)
    return eams, clock, handler, cl.cache_path(tmp_path)


def _seed(path, *, at="2026-09-07T08:00:00", anchor=date(2026, 9, 7), username=_TEST_ACCOUNT):
    tt = parse_timetable(_vm(), semester_id=42, teach_week=1, anchor_monday=anchor, fetched_at=at)
    tt = replace(tt, owner_tag=cl.cache_owner_tag(username))
    save_cache(tt, path)
    return tt


def test_recent_cache_reused_but_expired_cache_refetched(timetable_command):
    eams, clock, handler, path = timetable_command
    old = _seed(path)
    text = asyncio.run(handler.handle([]))
    assert "示例课程甲" in text and "学期编号 42" in text
    assert "课表更新：2026-09-07 08:00" in text
    text = asyncio.run(handler.handle(["all"]))
    assert "全部周次" in text and "学期编号 42" in text
    assert "课表更新：2026-09-07 08:00" in text
    assert eams.print_requests == []
    assert load_cache(path) == old
    clock.today = date(2026, 9, 15)
    eams.teach_week = 2
    text = asyncio.run(handler.handle(["all"]))
    assert "示例学期42课程" in text and "课表更新：2026-09-15 12:00" in text
    assert eams.print_requests == [42]


@pytest.mark.parametrize("former_username", [_TEST_ACCOUNT, None])
def test_default_account_change_or_legacy_cache_never_falls_back(timetable_command, former_username):
    eams, _, handler, path = timetable_command
    _seed(path, username=former_username)
    eams.username = "TEST1002"
    eams.page_down = True
    failure = asyncio.run(handler.handle(["all"]))
    assert "无法确认教务当前学期" in failure
    assert "旧缓存" not in failure and "示例课程甲" not in failure
    assert not path.exists()
    eams.page_down = False
    text = asyncio.run(handler.handle(["all"]))
    assert "示例学期42课程" in text and "示例课程甲" not in text
    assert eams.print_requests == [42]
    assert load_cache(path).owner_tag == cl.cache_owner_tag(eams.username)
    assert eams.username not in path.read_text(encoding="utf-8")


def test_selected_semester_switch_replaces_fresh_snapshot(timetable_command):
    eams, _, handler, path = timetable_command
    _seed(path)
    eams.semester = 39  # New selected ID is not necessarily numerically largest.
    text = asyncio.run(handler.handle([]))
    assert "第1周" in text and "示例学期39课程" in text
    assert "示例课程甲" not in text
    assert eams.print_requests == [39]
    assert load_cache(path).semester_id == 39
    assert list(path.parent.iterdir()) == [path]


def test_known_switch_with_failed_print_discards_previous_snapshot(timetable_command):
    eams, _, handler, path = timetable_command
    _seed(path)
    eams.semester = 39
    eams.print_down = True
    text = asyncio.run(handler.handle(["all"]))
    assert "已切换到学期 39" in text
    assert "示例课程甲" not in text
    assert not path.exists()
    eams.page_down = True
    assert "旧缓存" not in asyncio.run(handler.handle([]))


@pytest.mark.parametrize("week", [0, RuntimeError("week unavailable")])
def test_selected_semester_without_teaching_week_is_all_only(timetable_command, week):
    eams, _, handler, path = timetable_command
    _seed(path)
    eams.teach_week = week
    text = asyncio.run(handler.handle(["all"]))
    assert "全部周次" in text and "示例课程甲" in text
    assert "未取得当前教学周" in text
    assert "本周课表不可用" in asyncio.run(handler.handle([]))
    assert load_cache(path).anchor_monday is None
    assert not eams.print_requests


def test_unknown_semester_fallback_uses_requested_view_and_marks_stale(timetable_command):
    eams, clock, handler, path = timetable_command
    _seed(path)
    eams.page_down = True
    text = asyncio.run(handler.handle([]))
    assert "无法确认教务当前学期" in text and "旧缓存推算：第1周" in text
    assert "全部周次" not in text
    assert not load_cache(path).semester_confirmed
    text = asyncio.run(handler.handle(["all"]))
    assert "旧缓存课表（全部周次" in text
    assert "教务当前所选学期课表" not in text
    eams.page_down = False
    assert "教务当前所选学期课表" in asyncio.run(handler.handle(["all"]))
    assert load_cache(path).semester_confirmed and not eams.print_requests
    eams.page_down = True
    clock.today = date(2027, 3, 1)
    text = asyncio.run(handler.handle([]))
    assert "旧缓存" in text and "本周课表不可用" in text
    assert "本周没有课" not in text and "示例课程甲" not in text


def test_malformed_same_semester_refresh_preserves_old_snapshot_marked_stale(timetable_command):
    eams, clock, handler, path = timetable_command
    old = _seed(path)
    eams.bad_print_payload = True
    clock.today = date(2026, 9, 15)
    eams.teach_week = 2
    text = asyncio.run(handler.handle(["all"]))
    assert "刷新失败" in text and "旧缓存课表" in text and "示例课程甲" in text
    assert load_cache(path, max_age_days=None) == old


def test_course_list_all_accepts_student_id(tmp_path, monkeypatch):
    import modules.course_assist.course_list as cl
    from src.config.settings import Account

    calls = []

    async def fake_fetch(auth, *, today=None, account=None, cached=None):
        calls.append(account.username if account else None)
        return parse_timetable(
            _vm(), semester_id=42, teach_week=1,
            anchor_monday=date(2026, 9, 7),
        )

    monkeypatch.setattr(cl, "fetch_timetable", fake_fetch)
    monkeypatch.setattr(
        "src.accounts.split_account_arg",
        lambda args, **kw: (Account("PB00000027", "pw"), [], None),
    )
    handler = cl.CourseListHandler(lambda: object(), tmp_path)
    text = asyncio.run(handler.handle(["all", "PB00000027"]))
    assert "全部周次" in text
    assert calls == ["PB00000027"]


def test_course_list_week_accepts_student_id(tmp_path, monkeypatch):
    import modules.course_assist.course_list as cl
    from src.config.settings import Account

    calls = []

    async def fake_fetch(auth, *, today=None, account=None, cached=None):
        calls.append(account.username if account else None)
        return parse_timetable(
            _vm(), semester_id=42, teach_week=1,
            anchor_monday=date(2026, 9, 7),
        )

    monkeypatch.setattr(cl, "fetch_timetable", fake_fetch)
    monkeypatch.setattr(
        "src.accounts.split_account_arg",
        lambda args, **kw: (Account("PB00000027", "pw"), [], None),
    )
    handler = cl.CourseListHandler(lambda: object(), tmp_path)
    text = asyncio.run(handler.handle(["PB00000027"]))
    assert "周" in text and "全部周次" not in text
    assert calls == ["PB00000027"]

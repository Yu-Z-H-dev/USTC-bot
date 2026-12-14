"""Tests for the final EAMS timetable parser/cache behind /course_list."""
from __future__ import annotations

import asyncio
from datetime import date, time

from modules.course_assist.course_list import (
    SemesterTimetable,
    format_all,
    format_week,
    load_cache,
    parse_timetable,
    save_cache,
)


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

def test_course_list_all_accepts_student_id(tmp_path, monkeypatch):
    import modules.course_assist.course_list as cl
    from src.config.settings import Account

    calls = []

    async def fake_fetch(auth, *, today=None, account=None):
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

    async def fake_fetch(auth, *, today=None, account=None):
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

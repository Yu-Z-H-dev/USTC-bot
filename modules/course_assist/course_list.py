"""EAMS final course table and the /course_list command.

This is the timetable after course selection, not the course-selection system
used by /course_report. Only the default account is read here; the dev-only
"view another account" path is added separately.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

from src.router import CommandHandler
from src.utils.logger import get_logger

logger = get_logger("module.course_assist.course_list")

CACHE_VERSION = 1
CACHE_MAX_AGE_DAYS = 7
_TEACH_WEEK_PATH = "/" + "home" + "/get-current-teach-week"
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


@dataclass(frozen=True)
class CourseMeeting:
    course: str
    code: str
    weekday: int          # 0=Monday
    weeks: tuple[int, ...]
    start: time
    end: time
    room: str = ""
    campus: str = ""
    credits: float = 0.0


@dataclass
class SemesterTimetable:
    semester_id: int
    anchor_monday: date
    teach_week_at_fetch: int
    fetched_at: str
    meetings: list[CourseMeeting] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def week_of(self, day: date) -> int:
        return (day - self.anchor_monday).days // 7 + 1

    def meetings_for_week(self, week: int) -> list[CourseMeeting]:
        return [m for m in self.meetings if week in m.weeks]

    def max_week(self) -> int:
        return max((max(m.weeks) for m in self.meetings if m.weeks), default=0)


def _parse_time(value) -> time | None:
    if not isinstance(value, str):
        return None
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).time()
        except ValueError:
            continue
    return None


def _weekday(value) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if 1 <= n <= 7:
        return n - 1
    if 0 <= n <= 6:
        return n
    return None


def parse_timetable(
    vm: dict,
    *,
    semester_id: int,
    teach_week: int,
    anchor_monday: date,
    fetched_at: str | None = None,
) -> SemesterTimetable:
    """Parse raw EAMS studentTableVm.activities; drop malformed rows with warnings."""
    warnings: list[str] = []
    meetings: list[CourseMeeting] = []
    for item in vm.get("activities") or []:
        if not isinstance(item, dict):
            warnings.append("bad_activity")
            continue
        if item.get("selfDefineDate") is True:
            warnings.append("self_defined_skipped")
            continue
        weekday = _weekday(item.get("weekday"))
        start = _parse_time(item.get("startDate"))
        end = _parse_time(item.get("endDate"))
        weeks_raw = item.get("weeksArray")
        weeks = tuple(sorted({
            int(x) for x in weeks_raw
            if isinstance(x, (int, float)) and 1 <= int(x) <= 30
        })) if isinstance(weeks_raw, list) else ()
        if weekday is None or start is None or end is None or not weeks:
            warnings.append("weeks_missing_or_bad_time")
            continue
        try:
            credits = float(item.get("credits") or 0)
        except (TypeError, ValueError):
            credits = 0.0
        meetings.append(CourseMeeting(
            course=str(item.get("courseName") or item.get("lessonName") or "未命名课程"),
            code=str(item.get("lessonCode") or ""),
            weekday=weekday,
            weeks=weeks,
            start=start,
            end=end,
            room=str(item.get("room") or item.get("customPlace") or ""),
            campus=str(item.get("campus") or ""),
            credits=credits,
        ))
    meetings.sort(key=lambda m: (m.weekday, m.start, m.course))
    return SemesterTimetable(
        semester_id=semester_id,
        anchor_monday=anchor_monday,
        teach_week_at_fetch=teach_week,
        fetched_at=fetched_at or datetime.now().isoformat(timespec="seconds"),
        meetings=meetings,
        warnings=warnings,
    )


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


async def _query_timetable(eams, today: date):
    student_id, _semesters = eams._get_student_id_and_semesters()
    semester_id = int(eams._current_semester)
    url = f"/for-std/course-table/semester/{semester_id}/print-data/{student_id}"
    response = await eams._client.get(url, params={"weekIndex": ""})
    payload = response.json()
    vm = payload.get("studentTableVm") or {}
    week_response = await eams._client.get(_TEACH_WEEK_PATH)
    week_data = week_response.json()
    teach_week = int(week_data.get("weekIndex") or 0)
    if teach_week <= 0:
        raise RuntimeError("EAMS 未返回当前教学周")
    anchor = _monday(today) - timedelta(weeks=teach_week - 1)
    return parse_timetable(
        vm,
        semester_id=semester_id,
        teach_week=teach_week,
        anchor_monday=anchor,
    )


async def fetch_timetable(auth, *, today: date | None = None, account=None) -> SemesterTimetable:
    """Fetch the whole semester timetable with one EAMS print-data request.

    account is None -> default AuthService; account with username/password ->
    dev-only credential backend via SessionFacade (public release degrades).
    """
    today = today or date.today()
    if account is None:
        return await auth.run_eams(lambda eams: _query_timetable(eams, today))
    from src.sessions import SessionFacade
    facade = SessionFacade(auth)
    sctx = await facade.eams_session(
        username=account.username, password=account.password
    )
    async with sctx.cm as eams:
        return await _query_timetable(eams, today)


def cache_path(project_root: Path, account=None) -> Path:
    base = Path(project_root) / "data" / "course_list"
    if account is None:
        return base / "timetable.json"
    tag = hashlib.sha256(str(account.username).encode("utf-8")).hexdigest()[:16]
    return base / f"timetable_{tag}.json"


def save_cache(tt: SemesterTimetable, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": CACHE_VERSION,
        "semester_id": tt.semester_id,
        "anchor_monday": tt.anchor_monday.isoformat(),
        "teach_week_at_fetch": tt.teach_week_at_fetch,
        "fetched_at": tt.fetched_at,
        "warnings": tt.warnings,
        "meetings": [
            {
                "course": m.course, "code": m.code, "weekday": m.weekday,
                "weeks": list(m.weeks),
                "start": m.start.strftime("%H:%M"),
                "end": m.end.strftime("%H:%M"),
                "room": m.room, "campus": m.campus, "credits": m.credits,
            }
            for m in tt.meetings
        ],
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def load_cache(path: Path, *, today: date | None = None,
               max_age_days: int = CACHE_MAX_AGE_DAYS) -> SemesterTimetable | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") != CACHE_VERSION:
            return None
        fetched = datetime.fromisoformat(data["fetched_at"])
        if today is not None and (today - fetched.date()).days > max_age_days:
            return None
        meetings = [
            CourseMeeting(
                course=str(item["course"]),
                code=str(item.get("code") or ""),
                weekday=int(item["weekday"]),
                weeks=tuple(int(x) for x in item["weeks"]),
                start=_parse_time(item["start"]) or time(0, 0),
                end=_parse_time(item["end"]) or time(0, 0),
                room=str(item.get("room") or ""),
                campus=str(item.get("campus") or ""),
                credits=float(item.get("credits") or 0),
            )
            for item in data.get("meetings") or []
        ]
        return SemesterTimetable(
            semester_id=int(data["semester_id"]),
            anchor_monday=date.fromisoformat(data["anchor_monday"]),
            teach_week_at_fetch=int(data["teach_week_at_fetch"]),
            fetched_at=str(data["fetched_at"]),
            meetings=meetings,
            warnings=[str(x) for x in data.get("warnings") or []],
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning(f"读取课表缓存失败：{exc}")
        return None


def _format_weeks(weeks: tuple[int, ...]) -> str:
    if not weeks:
        return "?"
    values = sorted(set(weeks))
    ranges: list[str] = []
    start = prev = values[0]
    for value in values[1:]:
        if value == prev + 1:
            prev = value
            continue
        ranges.append(str(start) if start == prev else f"{start}-{prev}")
        start = prev = value
    ranges.append(str(start) if start == prev else f"{start}-{prev}")
    return ",".join(ranges) + "周"


def _format_meeting(meeting: CourseMeeting) -> str:
    place = " ".join(x for x in (meeting.campus, meeting.room) if x)
    suffix = f" @{place}" if place else ""
    return (
        f"  {meeting.start.strftime('%H:%M')}-{meeting.end.strftime('%H:%M')} "
        f"{meeting.course}{suffix}（{_format_weeks(meeting.weeks)}）"
    )


def format_week(tt: SemesterTimetable, week: int) -> str:
    in_week = tt.meetings_for_week(week)
    start = tt.anchor_monday + timedelta(weeks=week - 1)
    end = start + timedelta(days=6)
    lines = [f"📅 第{week}周（{start:%m-%d} ~ {end:%m-%d}）"]
    if not in_week:
        lines.append("  本周没有课")
        return "\n".join(lines)
    for weekday in range(7):
        day_items = [m for m in in_week if m.weekday == weekday]
        if not day_items:
            continue
        lines.append("")
        lines.append(WEEKDAYS[weekday])
        lines.extend(_format_meeting(m) for m in day_items)
    return "\n".join(lines)


def format_all(tt: SemesterTimetable) -> str:
    lines = ["📅 本学期课表（全部周次）"]
    for weekday in range(7):
        day_items = [m for m in tt.meetings if m.weekday == weekday]
        if not day_items:
            continue
        lines.append("")
        lines.append(WEEKDAYS[weekday])
        lines.extend(_format_meeting(m) for m in day_items)
    if len(lines) == 1:
        lines.append("  暂无课程")
    return "\n".join(lines)


def current_week(tt: SemesterTimetable, today: date | None = None) -> int:
    return tt.week_of(today or date.today())


class CourseListHandler(CommandHandler):
    """Show the final EAMS timetable; cache one semester snapshot.

    Dev builds may pass a student id / -u to read another account through the
    credential backend. The public build's account stub rejects that before the
    credential path is reached.
    """

    def __init__(self, auth_provider, project_root: Path):
        self._auth_provider = auth_provider
        self._root = Path(project_root)

    def _path_for(self, account) -> Path:
        return cache_path(self._root, account)

    async def _get_timetable(self, *, refresh: bool = False, account=None):
        auth = self._auth_provider()
        if auth is None:
            return None, "❌ 认证服务未就绪"
        path = self._path_for(account)
        if not refresh:
            cached = load_cache(path)
            if cached is not None:
                return cached, ""
        try:
            tt = await fetch_timetable(auth, account=account)
            save_cache(tt, path)
            return tt, ""
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"课表刷新失败：{exc}")
            cached = load_cache(path, max_age_days=3650)
            if cached is not None:
                return cached, f"⚠️ 刷新失败，使用缓存课表（{cached.fetched_at[:10]}）"
            return None, f"❌ 课表获取失败：{str(exc)[:80]}"

    async def handle(self, args: list[str]) -> str:
        from src.accounts import split_account_arg

        account, rest, err = split_account_arg(args, allow_bare=True)
        if err:
            return err
        args = rest

        if not args:
            tt, notice = await self._get_timetable(account=account)
            if tt is None:
                return notice
            week = current_week(tt)
            return f"{notice}\n{format_week(tt, week)}".strip()

        sub = args[0].lower()
        if sub == "refresh":
            tt, notice = await self._get_timetable(refresh=True, account=account)
            return notice if tt is None else f"{notice}\n{format_week(tt, current_week(tt))}".strip()
        if sub == "all":
            tt, notice = await self._get_timetable(account=account)
            return notice if tt is None else f"{notice}\n{format_all(tt)}".strip()
        if sub == "next":
            tt, notice = await self._get_timetable(account=account)
            if tt is None:
                return notice
            week = current_week(tt) + 1
            return f"{notice}\n{format_week(tt, week)}".strip()
        if sub == "week" and len(args) == 2:
            sub = args[1]
        try:
            week = int(sub)
        except ValueError:
            return self.get_usage()
        tt, notice = await self._get_timetable(account=account)
        if tt is None:
            return notice
        return f"{notice}\n{format_week(tt, week)}".strip()

    def get_usage(self) -> str:
        return (
            "/course_list              - 本周课表\n"
            "/course_list all          - 本学期全部课表\n"
            "/course_list next         - 下一周\n"
            "/course_list <周次>       - 指定周次\n"
            "/course_list refresh      - 强制刷新课表快照\n"
            "/course_list <学号>       - 开发版：查看指定账号课表"
        )

    def get_usage_simple(self) -> str:
        return "/course_list [all|next|<周次>|refresh]  - 查看最终课表"

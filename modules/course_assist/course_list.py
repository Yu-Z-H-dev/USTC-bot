"""EAMS final course table and the /course_list command.

This is the timetable after course selection, not the course-selection system
used by /course_report. The configured account is used.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from pyustc.eams.client import Semester

from src.router import CommandHandler
from src.utils.logger import get_logger

logger = get_logger("module.course_assist.course_list")

CACHE_VERSION = 1
CACHE_MAX_AGE_DAYS = 7
_CAMPUS_TZ = ZoneInfo("Asia/Shanghai")
_COURSE_TABLE_PATH = "/for-std/course-table"
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def campus_today() -> date:
    return datetime.now(_CAMPUS_TZ).date()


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
    anchor_monday: date | None
    teach_week_at_fetch: int
    fetched_at: str
    meetings: list[CourseMeeting] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    semester_confirmed: bool = True
    owner_tag: str | None = None

    def week_of(self, day: date) -> int | None:
        if self.anchor_monday is None:
            return None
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
    anchor_monday: date | None,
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
        fetched_at=fetched_at or datetime.now(_CAMPUS_TZ).isoformat(timespec="seconds"),
        meetings=meetings,
        warnings=warnings,
    )


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _selected_semester_id(html: str) -> int:
    """Read the same selected course-table option used by pyustc at login."""
    selected = set()
    for option in BeautifulSoup(html, "html.parser").select("option[selected][value]"):
        try:
            Semester.from_text(option.get_text(strip=True))
            identifier = int(option["value"])
        except (TypeError, ValueError):
            continue
        if identifier > 0:
            selected.add(identifier)
    if len(selected) != 1:
        raise RuntimeError("EAMS 未明确返回当前课表所选学期")
    return selected.pop()


class _TimetableRefreshError(RuntimeError):
    def __init__(self, semester_id: int, anchor: date | None):
        super().__init__("EAMS 当前学期课表读取失败")
        self.semester_id = semester_id
        self.anchor = anchor


async def _query_timetable(eams, today: date, cached: SemesterTimetable | None) -> SemesterTimetable:
    student_id, _semesters = eams._get_student_id_and_semesters()
    client = eams._client
    page = await client.get(_COURSE_TABLE_PATH)
    page.raise_for_status()
    # AuthService can reuse an EAMSClient whose _current_semester was captured
    # at login. Read the selected option again; do not guess by ID or month.
    semester_id = _selected_semester_id(page.text)

    try:
        teach_week = max(0, int(await eams.get_current_teach_week() or 0))
        anchor = _monday(today) - timedelta(weeks=teach_week - 1) if teach_week else None
    except Exception as exc:  # noqa: BLE001 - all weeks do not require an anchor
        logger.warning(f"EAMS 教学周不可用：{type(exc).__name__}")
        teach_week, anchor = 0, None

    if cached is not None and cached.semester_id == semester_id and cache_is_fresh(cached, today=today):
        if cached.anchor_monday == anchor and cached.semester_confirmed:
            return cached
        # Record the latest anchor without extending the course data TTL.
        return replace(cached, anchor_monday=anchor, semester_confirmed=True)

    try:
        url = f"{_COURSE_TABLE_PATH}/semester/{semester_id}/print-data/{student_id}"
        response = await client.get(url, params={"weekIndex": ""})
        response.raise_for_status()
        vm = response.json()["studentTableVm"]
        if not isinstance(vm, dict) or not isinstance(vm.get("activities"), list):
            raise ValueError("EAMS 缺少有效课表数据")
        return parse_timetable(vm, semester_id=semester_id, teach_week=teach_week, anchor_monday=anchor)
    except Exception as exc:  # noqa: BLE001 - preserve the confirmed semester for fallback
        raise _TimetableRefreshError(semester_id, anchor) from exc


async def fetch_timetable(
    auth, *, today: date | None = None, account=None, cached: SemesterTimetable | None = None,
) -> SemesterTimetable:
    """Confirm the selected semester and fetch print-data only when needed.

    account is None -> default AuthService; account with username/password ->
    dev-only credential backend via SessionFacade (public release degrades).
    """
    today = today or campus_today()
    if account is None:
        return await auth.run_eams(lambda eams: _query_timetable(eams, today, cached))
    from src.sessions import SessionFacade
    facade = SessionFacade(auth)
    sctx = await facade.eams_session(
        username=account.username, password=account.password
    )
    async with sctx.cm as eams:
        return await _query_timetable(eams, today, cached)


def cache_owner_tag(username: str | None) -> str | None:
    """Tag the snapshot without storing the username in plain text."""
    return hashlib.sha256(username.encode("utf-8")).hexdigest() if username else None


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
        "anchor_monday": tt.anchor_monday.isoformat() if tt.anchor_monday is not None else None,
        "teach_week_at_fetch": tt.teach_week_at_fetch,
        "fetched_at": tt.fetched_at,
        "warnings": tt.warnings,
        "semester_confirmed": tt.semester_confirmed,
        "owner_tag": tt.owner_tag,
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


def _campus_fetched_at(fetched_at: str) -> datetime:
    fetched = datetime.fromisoformat(fetched_at)
    return fetched.astimezone(_CAMPUS_TZ) if fetched.tzinfo is not None else fetched


def _cache_age_days(fetched_at: str, today: date | None) -> int:
    return ((today or campus_today()) - _campus_fetched_at(fetched_at).date()).days


def cache_is_fresh(
    tt: SemesterTimetable, *, today: date | None = None, max_age_days: int = CACHE_MAX_AGE_DAYS,
) -> bool:
    return 0 <= _cache_age_days(tt.fetched_at, today) <= max_age_days


def load_cache(path: Path, *, today: date | None = None,
               max_age_days: int | None = CACHE_MAX_AGE_DAYS) -> SemesterTimetable | None:
    """Read the single snapshot; None max_age_days is for explicit stale fallback."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
            return None
        age_days = _cache_age_days(data["fetched_at"], today)
        if age_days < 0 or (max_age_days is not None and age_days > max_age_days):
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
        anchor = data["anchor_monday"]
        return SemesterTimetable(
            semester_id=int(data["semester_id"]),
            anchor_monday=date.fromisoformat(anchor) if anchor is not None else None,
            teach_week_at_fetch=int(data["teach_week_at_fetch"]),
            fetched_at=str(data["fetched_at"]),
            meetings=meetings,
            warnings=[str(x) for x in data.get("warnings") or []],
            semester_confirmed=data.get("semester_confirmed", True) is True,
            owner_tag=data.get("owner_tag"),
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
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


def format_week(tt: SemesterTimetable, week: int | None, *, stale: bool = False) -> str:
    if tt.anchor_monday is None or week is None or week < 1 or (stale and week > tt.max_week()):
        return "本周课表不可用：缺少可用的教学周数据。可用 /course_list all 查看全部周次。"
    in_week = tt.meetings_for_week(week)
    start = tt.anchor_monday + timedelta(weeks=week - 1)
    end = start + timedelta(days=6)
    prefix = "旧缓存推算：" if stale else ""
    lines = [f"📅 {prefix}第{week}周（{start:%m-%d} ~ {end:%m-%d}）"]
    if not in_week:
        lines.append("  缓存中没有匹配课次" if stale else "  本周没有课")
        return "\n".join(lines)
    for weekday in range(7):
        day_items = [m for m in in_week if m.weekday == weekday]
        if not day_items:
            continue
        lines.append("")
        lines.append(WEEKDAYS[weekday])
        lines.extend(_format_meeting(m) for m in day_items)
    return "\n".join(lines)


def format_all(tt: SemesterTimetable, *, stale: bool = False) -> str:
    title = "旧缓存课表" if stale else "教务当前所选学期课表"
    lines = [f"📅 {title}（全部周次；学期编号 {tt.semester_id}）"]
    if tt.anchor_monday is None:
        lines.append("  未取得当前教学周，不能定位本周课次。")
    for weekday in range(7):
        day_items = [m for m in tt.meetings if m.weekday == weekday]
        if not day_items:
            continue
        lines.append("")
        lines.append(WEEKDAYS[weekday])
        lines.extend(_format_meeting(m) for m in day_items)
    if not tt.meetings:
        lines.append("  暂无课程")
    return "\n".join(lines)


def current_week(tt: SemesterTimetable, today: date | None = None) -> int | None:
    return tt.week_of(today or campus_today())


class CourseListHandler(CommandHandler):
    """Show the final EAMS timetable; cache one semester snapshot.

    Dev builds may pass a student id / -u to read another account through the
    credential backend. The public build's account stub rejects that before the
    credential path is reached.
    """

    def __init__(self, auth_provider, project_root: Path):
        self._auth_provider = auth_provider
        self._root = Path(project_root)
        self._refresh_lock = asyncio.Lock()

    def _path_for(self, account) -> Path:
        return cache_path(self._root, account)

    async def _get_timetable(
        self, *, today: date, refresh: bool = False, account=None,
    ) -> tuple[SemesterTimetable | None, str]:
        # Serialize reads and writes so an older refresh cannot replace a newer one.
        async with self._refresh_lock:
            path = self._path_for(account)
            auth = self._auth_provider()
            identity = account if account is not None else auth
            owner = cache_owner_tag(identity.username) if identity is not None else None
            previous = load_cache(path, today=today, max_age_days=None)
            cached = None
            if previous is not None and owner is not None:
                if previous.owner_tag == owner:
                    cached = previous
                else:
                    # Legacy unowned snapshots cannot be safely attributed.
                    self._discard_cache(path)
            try:
                if auth is None:
                    raise RuntimeError("认证服务未就绪")
                tt = await fetch_timetable(
                    auth, today=today, account=account, cached=None if refresh else cached,
                )
            except _TimetableRefreshError as exc:
                logger.warning(f"课表刷新失败：{type(exc.__cause__).__name__}")
                if cached is not None and cached.semester_id != exc.semester_id:
                    self._discard_cache(path)
                    return None, f"❌ 教务已切换到学期 {exc.semester_id}，新课表获取失败；不再使用上一份课表。"
                if cached is not None:
                    fallback = replace(cached, anchor_monday=exc.anchor, semester_confirmed=True)
                    if fallback != cached:
                        self._save_timetable(fallback, path, cached)
                    return fallback, f"⚠️ 教务课表刷新失败，以下是 {cached.fetched_at[:10]} 的旧缓存。"
                return None, f"❌ 课表获取失败：{exc}"
            except Exception as exc:  # noqa: BLE001 - EAMS could not confirm the semester
                logger.warning(f"课表学期确认失败：{type(exc).__name__}")
                if cached is not None:
                    if cached.semester_confirmed:
                        self._save_timetable(replace(cached, semester_confirmed=False), path, cached)
                    return cached, (
                        f"⚠️ 无法确认教务当前学期，以下是 {cached.fetched_at[:10]} 的旧缓存，仅供参考。"
                    )
                detail = "认证服务未就绪" if auth is None else "无法确认教务当前学期"
                return None, f"❌ 课表获取失败：{detail}"
            if owner is not None and tt is not cached:
                self._save_timetable(replace(tt, owner_tag=owner), path, previous)
            return tt, ""

    @staticmethod
    def _discard_cache(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(f"旧课表缓存清理失败：{type(exc).__name__}")

    def _save_timetable(self, tt: SemesterTimetable, path: Path, cached: SemesterTimetable | None) -> None:
        try:
            save_cache(tt, path)
        except OSError as exc:
            logger.warning(f"课表缓存写入失败：{type(exc).__name__}")
            if cached is not None and (
                cached.semester_id != tt.semester_id
                or cached.owner_tag != tt.owner_tag
                or cached.anchor_monday != tt.anchor_monday
                or not tt.semester_confirmed
            ):
                self._discard_cache(path)

    async def handle(self, args: list[str]) -> str:
        from src.accounts import split_account_arg

        raw = list(args)
        mode = "week"
        if raw and raw[0].lower() == "all":
            mode = "all"
            raw = raw[1:]

        account, rest, err = split_account_arg(raw, allow_bare=True)
        if err:
            return err
        if rest:
            # 兼容 /course_list -u <学号> all / /course_list <学号> all
            if mode == "week" and len(rest) == 1 and rest[0].lower() == "all":
                mode = "all"
            else:
                return self.get_usage()

        today = campus_today()
        tt, notice = await self._get_timetable(today=today, account=account)
        if tt is None:
            return notice
        if mode == "all":
            body = format_all(tt, stale=bool(notice))
        else:
            body = format_week(tt, current_week(tt, today), stale=bool(notice))
        if not notice:
            fetched = _campus_fetched_at(tt.fetched_at)
            semester = f" · 学期编号 {tt.semester_id}" if mode == "week" else ""
            return f"{body}\n课表更新：{fetched:%Y-%m-%d %H:%M}（北京时间）{semester}"
        return f"{notice}\n{body}".strip()

    def get_usage(self) -> str:
        return (
            "/course_list       - 本周课表\n"
            "/course_list all   - 本学期全部课表"
        )

    def get_usage_simple(self) -> str:
        return "/course_list [all]  - 查看最终课表"

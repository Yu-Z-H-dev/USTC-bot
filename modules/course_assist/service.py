"""
选课辅助服务 — 封装 EAMS 选课系统交互 + icourse.club 评分爬取，支持自动重试。
"""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from pyustc import EAMSClient
from pyustc.eams import Lesson
from pyustc.eams.select import AddDropResponse

logger = logging.getLogger("module.course_assist.service")

_RETRY_MAX = 3
_RETRY_DELAY = 1.5


async def _run_with_retry(fn, *args, **kwargs):
    """带自动重试的异步调用，遇到网络错误时自动重试。"""
    import httpx
    last_exc = None
    for attempt in range(1, _RETRY_MAX + 1):
        try:
            return await fn(*args, **kwargs)
        except (TimeoutError, OSError, httpx.RequestError) as e:
            last_exc = e
            msg = f"网络错误 (尝试 {attempt}/{_RETRY_MAX}): {type(e).__name__}"
            logger.warning(msg)
            if attempt < _RETRY_MAX:
                await asyncio.sleep(_RETRY_DELAY * attempt)
        except Exception as e:
            raise e
    raise last_exc


@dataclass
class CourseInfo:
    """单门课程的详细信息。"""
    code: str                     # 教学班代码，如 MATH1006.01
    name: str                     # 课程名称
    teachers: list[str] = field(default_factory=list)
    schedule: str = ""            # 上课时间地点描述
    limit: int = 0                # 容量上限
    enrolled: int | None = None   # 当前已选人数（None 表示未知）
    is_selected: bool = False     # 当前是否已选（待抽签）
    intro: str = ""               # 中文简介（从教务系统课程详情页获取）
    lesson_id: int = 0            # Lesson ID，用于获取课程简介


@dataclass
class SelectedCourse:
    """已选课程及人数信息。"""
    code: str
    name: str
    limit: int
    enrolled: int | None
    oversubscribed: bool  # True 如果 enrolled > limit
    pinned: bool  # True=教务处安排(已选中), False=自主选的(待抽签)
    credits: float = 0.0


class CourseAssistService:
    """选课辅助服务，封装 EAMS 选课系统操作。

    会话来源统一经 `src.sessions.SessionFacade` 分派：
      - 无账密参数 → 路线① 缓存 token 会话（AuthService）；
      - 带账密参数 → 路线② 账号密码登录（src/credential_auth，可整体裁剪）。
    带账密时会话上下文在实例内缓存复用，网络重试不重复登录。
    """

    def __init__(
        self,
        *,
        auth=None,
        username: str | None = None,
        password: str | None = None,
        status_callback=None,
    ):
        self._auth = auth
        self._username = username
        self._password = password
        self._status_callback = status_callback
        # 账密登录的会话上下文缓存（同一次服务实例内复用，避免重试重复登录）
        self._cred_sctx = None
        if (username or password) and not (username and password):
            raise ValueError("选课服务的账号密码必须同时提供")

    async def _eams_cm(self):
        """返回 EAMSClient 的 async context manager，经门面分派会话来源。"""
        if self._username is None:
            return await self._auth.create_eams()
        if self._cred_sctx is None:
            from src.sessions import get_facade
            self._cred_sctx = await get_facade().eams_session(
                username=self._username,
                password=self._password,
                status_callback=self._status_callback,
            )
        return self._cred_sctx.cm

    async def get_selected_with_counts(self) -> list[SelectedCourse]:
        """获取已选课程列表及每门课的已选人数/容量。"""

        async def _query():
            async with await self._eams_cm() as eams:
                turns = await eams.get_open_turns()
                if not turns:
                    return []
                cs = eams.get_course_selection_system(turns[0])
                raw_data = await cs._get("selected-lessons")
                if not raw_data:
                    return []
                lessons = [Lesson(i) for i in raw_data]

                # 从原始数据提取学分
                credits_map: dict[int, float] = {}
                for item in raw_data:
                    lid = item.get("id")
                    cr = (item.get("course") or {}).get("credits", 0)
                    if lid:
                        credits_map[lid] = float(cr) if cr else 0.0

                counts = await cs.get_student_counts(lessons)
                count_map = {lesson.id: count for lesson, count in counts}

                result = []
                for lesson in lessons:
                    enrolled = count_map.get(lesson.id)
                    result.append(SelectedCourse(
                        code=lesson.code,
                        name=lesson.course.name,
                        limit=lesson.limit,
                        enrolled=enrolled,
                        oversubscribed=(enrolled is not None and enrolled > lesson.limit),
                        pinned=lesson.pinned,
                        credits=credits_map.get(lesson.id, 0.0),
                    ))
                return result

        return await _run_with_retry(_query)

    async def get_course_details(self, lesson_code: str) -> CourseInfo | None:
        """获取某门课程的详细信息（含是否已选）。"""

        async def _query():
            async with await self._eams_cm() as eams:
                turns = await eams.get_open_turns()
                if not turns:
                    return None
                cs = eams.get_course_selection_system(turns[0])

                # 先查已选列表
                selected = await cs.get_selected_lessons()
                selected_map = {s.code: s for s in selected}

                if lesson_code in selected_map:
                    lesson = selected_map[lesson_code]
                    return self._lesson_to_info(lesson, is_selected=True)

                # 再查可选列表
                lesson = await cs.get_lesson(lesson_code)
                if lesson:
                    return self._lesson_to_info(lesson, is_selected=False)

                return None

        return await _run_with_retry(_query)

    async def get_batch_course_details(self, lesson_codes: list[str]) -> list[CourseInfo]:
        """批量获取课程详细信息。"""

        async def _query():
            async with await self._eams_cm() as eams:
                turns = await eams.get_open_turns()
                if not turns:
                    return []
                cs = eams.get_course_selection_system(turns[0])

                # 获取已选和可选
                selected = await cs.get_selected_lessons()
                selected_map = {s.code: s for s in selected}

                result = []
                for code in lesson_codes:
                    if code in selected_map:
                        result.append(self._lesson_to_info(selected_map[code], is_selected=True))
                    else:
                        lesson = await cs.get_lesson(code)
                        if lesson:
                            result.append(self._lesson_to_info(lesson, is_selected=False))
                        else:
                            result.append(CourseInfo(code=code, name=f"[未找到: {code}]"))

                # 批量查已选人数
                lesson_objects = []
                for info in result:
                    lesson = selected_map.get(info.code) or await cs.get_lesson(info.code)
                    if lesson:
                        lesson_objects.append(lesson)

                if lesson_objects:
                    counts = await cs.get_student_counts(lesson_objects)
                    count_map = {lesson.id: count for lesson, count in counts}
                    for info in result:
                        # 从 lesson_objects 中找到对应的 lesson 来查 count
                        for lesson in lesson_objects:
                            if lesson.code == info.code:
                                info.enrolled = count_map.get(lesson.id)
                                info.lesson_id = lesson.id
                                break

                return result

        return await _run_with_retry(_query)

    async def add_course(self, lesson_code: str) -> AddDropResponse:
        """尝试报名某门课程。"""

        async def _query():
            async with await self._eams_cm() as eams:
                turns = await eams.get_open_turns()
                if not turns:
                    raise RuntimeError("当前没有开放的选课轮次")
                cs = eams.get_course_selection_system(turns[0])
                return await cs.add(lesson_code)

        return await _run_with_retry(_query)

    async def drop_course(self, lesson_code: str) -> AddDropResponse:
        """退课。"""

        async def _query():
            async with await self._eams_cm() as eams:
                turns = await eams.get_open_turns()
                if not turns:
                    raise RuntimeError("当前没有开放的选课轮次")
                cs = eams.get_course_selection_system(turns[0])
                return await cs.drop(lesson_code)

        return await _run_with_retry(_query)

    async def search_lessons(
        self,
        keyword: str,
        weekday: int | None = None,
        period_start: int | None = None,
        period_end: int | None = None,
    ) -> list[CourseInfo]:
        """搜索可选课程，支持关键词 + 时间筛选。"""
        import re

        async def _query():
            async with await self._eams_cm() as eams:
                turns = await eams.get_open_turns()
                if not turns:
                    return []
                cs = eams.get_course_selection_system(turns[0])

                # 同时搜索可选列表和已选列表
                addable = await cs.find_lessons(name=keyword, fuzzy=True)
                if not addable:
                    addable = await cs.find_lessons(teacher=keyword, fuzzy=True)

                selected = await cs.get_selected_lessons()
                selected_filtered = [l for l in selected if keyword in l.course.name or keyword in l.course.code]

                # 合并，去重（按 code）
                seen = set()
                all_lessons = []
                for l in addable + selected_filtered:
                    if l.code not in seen:
                        seen.add(l.code)
                        all_lessons.append(l)

                result = []
                for lesson in all_lessons:
                    if weekday and not self._check_weekday(lesson.weekday, weekday):
                        continue
                    if period_start and period_end:
                        if not self._check_unit_overlap(lesson.unit, period_start, period_end):
                            continue
                    result.append(lesson)

                # 批量查已选人数
                if result:
                    counts = await cs.get_student_counts(result)
                    count_map = {lesson.id: count for lesson, count in counts}
                    info_list = []
                    for lesson in result:
                        info = self._lesson_to_info(lesson)
                        info.enrolled = count_map.get(lesson.id)
                        info.lesson_id = lesson.id
                        info_list.append(info)
                    return info_list

                return []

        return await _run_with_retry(_query)

    # ── 搜索时间筛选辅助方法 ─────────────────────

    @staticmethod
    def _check_weekday(weekday_text: str, target_weekday: int) -> bool:
        """检查课程时间文本是否包含指定星期。

        lesson.weekday 格式如 "5204: 3(1,2);5204: 5(3,4)"，数字 1-7 表示周一到周日。
        """
        import re
        return re.search(rf"\b{target_weekday}\b", weekday_text) is not None

    @staticmethod
    def _check_unit_overlap(unit_text: str, start: int, end: int) -> bool:
        """检查课程节次文本是否与目标节次区间重叠。

        lesson.unit 格式如 "1~2;3~4"，表示多段连续节次。
        """
        import re
        target = set(range(start, end + 1))
        for m in re.finditer(r"(\d+)[~–—](\d+)", unit_text):
            s, e = int(m.group(1)), int(m.group(2))
            lesson_set = set(range(s, e + 1))
            if target.intersection(lesson_set):
                return True
        return False

    # ── 空闲时间查课 ──────────────────────────

    @staticmethod
    def _parse_weekday_str(weekday_str: str) -> set[tuple[int, int]]:
        """解析课程时间文本，返回 {(weekday, period), ...}。

        输入格式如 "5204: 3(1,2);5306: 5(3,4)" 或 "GT-B212: 1(8,9,10)"。
        """
        import re
        slots = set()
        for m in re.finditer(r"(\d)\(([\d,]+)\)", weekday_str):
            w = int(m.group(1))
            nums = [int(p) for p in m.group(2).split(",") if p.strip().isdigit()]
            if not nums:
                continue
            s, e = min(nums), max(nums)
            for p in range(s, e + 1):
                slots.add((w, p))
        return slots

    @staticmethod
    def _parse_lesson_slots(lesson: Lesson) -> set[tuple[int, int]]:
        """解析一门课的所有上课时段，返回 {(weekday, period), ...}。"""
        return CourseAssistService._parse_weekday_str(lesson.weekday)

    @staticmethod
    def _schedule_fits_slots(
        schedule_str: str,
        free_slots: dict[int, set[int]],
    ) -> bool:
        """检查课程时间文本是否都在空闲时段内。

        :param schedule_str: 如 "5301: 1(8,9,10)"（与 lesson.weekday 同格式）
        :param free_slots: {weekday: {period, ...}}
        :return: True 如果所有时段都在空闲内
        """
        slots = CourseAssistService._parse_weekday_str(schedule_str)
        for w, p in slots:
            if w not in free_slots or p not in free_slots[w]:
                return False
        return True

    @staticmethod
    def _lesson_fits_slots(
        lesson: Lesson,
        free_slots: dict[int, set[int]],
    ) -> bool:
        """检查课程的所有上课时段是否都在空闲时段内。"""
        return CourseAssistService._schedule_fits_slots(lesson.weekday, free_slots)

    async def compute_free_slots(self) -> dict[int, set[int]]:
        """从已选课程计算空闲时段。

        返回 {weekday: {period, ...}}，如 {1: {1,2,3,4,5,6,7, ...}, 3: {1,2, ...}}。
        """

        async def _query():
            async with await self._eams_cm() as eams:
                turns = await eams.get_open_turns()
                if not turns:
                    return {}
                cs = eams.get_course_selection_system(turns[0])

                selected = await cs.get_selected_lessons()
                occupied: set[tuple[int, int]] = set()
                for lesson in selected:
                    occupied.update(self._parse_lesson_slots(lesson))

                slots = {}
                for w in range(1, 8):
                    free = set()
                    for p in range(1, 14):
                        if (w, p) not in occupied:
                            free.add(p)
                    if free:
                        slots[w] = free
                return slots

        return await _run_with_retry(_query)

    async def search_fit_lessons(
        self,
        free_slots: dict[int, set[int]] | None = None,
    ) -> list[CourseInfo]:
        """搜索适合空闲时间的可选课程。

        :param free_slots: 用户指定的空闲时段 {weekday: {period, ...}}
                          为 None 时自动根据已选课程计算空闲时间
        """
        async def _query():
            async with await self._eams_cm() as eams:
                turns = await eams.get_open_turns()
                if not turns:
                    return []
                cs = eams.get_course_selection_system(turns[0])

                selected = await cs.get_selected_lessons()
                occupied: set[tuple[int, int]] = set()
                for lesson in selected:
                    occupied.update(self._parse_lesson_slots(lesson))

                if free_slots is None:
                    slots = {}
                    for w in range(1, 8):
                        free = set()
                        for p in range(1, 14):
                            if (w, p) not in occupied:
                                free.add(p)
                        if free:
                            slots[w] = free
                else:
                    slots = {}
                    for w, periods in free_slots.items():
                        free = {p for p in periods if (w, p) not in occupied}
                        if free:
                            slots[w] = free

                addable = await cs.get_addable_lessons()
                result = []
                for lesson in addable:
                    if self._lesson_fits_slots(lesson, slots):
                        result.append(lesson)

                if result:
                    counts = await cs.get_student_counts(result)
                    count_map = {lesson.id: count for lesson, count in counts}
                    info_list = []
                    for lesson in result:
                        info = self._lesson_to_info(lesson)
                        info.enrolled = count_map.get(lesson.id)
                        info.lesson_id = lesson.id
                        info_list.append(info)
                    return info_list
                return []

        return await _run_with_retry(_query)

    async def fetch_course_intro(
        self,
        lesson_id: int,
        eams_client: EAMSClient | None = None,
    ) -> dict:
        """从教务系统API获取课程详情，带本地 JSON 持久化缓存。

        通过 POST /ws/course-select/lesson-info?lessonId={lesson_id}
        返回中的 introduction.nameZh（中文简介）和 scoreMarkStyle.nameZh（评分制）。

        缓存策略：
          - 本地 JSON 文件（config/course_intros_cache.json）
          - 30 天 TTL
          - "未找到"也会缓存，避免反复请求

        :returns: {"intro": "中文简介", "score_mark_style": "百分制|五分制|二分制"}
        """
        import json
        import os
        import re
        import time as time_module

        cache_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "config",
            "course_assist",
            "course_intros_cache.json",
        )
        cache_ttl = 2592000  # 30 天

        # ── 读缓存 ──
        cache: dict = {}
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            pass

        key = str(lesson_id)
        entry = cache.get(key)
        if entry is not None:
            fetched_at = entry.get("fetched_at", 0)
            age = int(time_module.time()) - fetched_at
            if age < cache_ttl:
                return {"intro": entry.get("intro", ""), "score_mark_style": entry.get("score_mark_style", "")}

        # ── 爬取 ──
        intro = ""
        score_mark_style = ""

        try:
            async def _do_fetch(client: EAMSClient) -> dict:
                nonlocal intro, score_mark_style
                res = await client._client.post(
                    "/ws/course-select/lesson-info",
                    data={"lessonId": lesson_id},
                )
                if res.is_success:
                    data = res.json()
                    # 简介
                    intro_data = data.get("introduction", {}) or {}
                    zh_intro = intro_data.get("nameZh", "")
                    if zh_intro:
                        intro = re.sub(r"<[^>]+>", "", zh_intro).strip()
                    # 评分制
                    style_data = data.get("scoreMarkStyle", {}) or {}
                    score_mark_style = style_data.get("nameZh", "")
                return {"intro": intro, "score_mark_style": score_mark_style}

            if eams_client:
                await _do_fetch(eams_client)
            else:
                async with await self._eams_cm() as eams:
                    await _do_fetch(eams)

            # ── 写缓存 ──
            cache[key] = {
                "fetched_at": int(time_module.time()),
                "intro": intro,
                "score_mark_style": score_mark_style,
            }
            try:
                os.makedirs(os.path.dirname(cache_file), exist_ok=True)
                with open(cache_file, "w", encoding="utf-8") as f:
                    json.dump(cache, f, indent=2, ensure_ascii=False)
            except OSError:
                pass

            return {"intro": intro, "score_mark_style": score_mark_style}

        except Exception as e:
            logger.debug(f"获取课程简介失败 lessonId={lesson_id}: {e}")
        return ""

    async def fetch_rating(
        self,
        course_name: str,
        teacher: str = "",
        use_cache: bool = True,
    ) -> Optional[dict]:
        """从 USTC 评课社区 (icourse.club) 获取课程评分。

        完整流程: 课程名+教师 → 搜索 icourse.club → 匹配 → 获取评分。
        内置模块级缓存，同一 course_name+teacher 组合只请求一次。

        :param course_name: 教务系统课程名
        :param teacher: 教师名
        :param use_cache: 是否使用缓存（默认 True）
        :return: {"score": "9.4", "ratingCount": 37, "icourseId": "13776", "url": "..."}
                 或 None（未找到）
        """
        from .icourse_rating import fetch_async
        try:
            rating = await fetch_async(course_name, teacher, use_cache=use_cache)
            if rating is None:
                return None
            return {
                "score": rating.score or "",
                "ratingCount": rating.rating_count or 0,
                "icourseId": rating.icourse_id,
                "url": rating.url,
            }
        except Exception as e:
            logger.debug(f"获取评课社区评分失败: {course_name}/{teacher}: {e}")
            return None

    async def fetch_ratings_for_lesson(
        self,
        course_name: str,
        teachers: list[str],
    ) -> list[dict]:
        """获取某教学班的多条评课社区评分。

        当教学班有多个教师时，同时搜索：
          1. 全体教师合授（"课程名 教师A 教师B"）
          2. 每位教师单独

        :return: [{"label": "侯中怀、李群祥", "score": "9.7", "ratingCount": 70, ...},
                   {"label": "侯中怀", "score": "9.5", "ratingCount": 34, ...}, ...]
        """
        results = []

        # 1. 全体合授搜索
        all_teachers = "、".join(teachers)
        combined = await self.fetch_rating(course_name, all_teachers)
        if combined and combined.get("score"):
            combined["label"] = all_teachers
            results.append(combined)

        # 2. 每位教师单独
        for t in teachers:
            single = await self.fetch_rating(course_name, t)
            if single and single.get("score"):
                # 去重：如果和合授结果相同（同 icourseId）则跳过
                if not results or single.get("icourseId") != results[0].get("icourseId"):
                    single["label"] = t
                    results.append(single)

        return results

    @staticmethod
    def _lesson_to_info(lesson: Lesson, is_selected: bool = False) -> CourseInfo:
        """将 Lesson 对象转换为 CourseInfo。

        schedule 只显示地点和星期节次（如 "5306: 1(3,4);5306: 3(1,2)"），
        不包含冗余的节次和周数信息。
        """
        schedule = lesson.weekday or ""

        return CourseInfo(
            code=lesson.code,
            name=lesson.course.name,
            teachers=lesson.teachers,
            schedule=schedule,
            limit=lesson.limit,
            is_selected=is_selected,
        )

"""
成绩查询服务 — 封装 EAMS 教务系统成绩查询，支持自动重试。

会话来源统一经 `src.sessions.SessionFacade` 分派：
  - 无账密参数 → 路线① 缓存 token 会话（src.auth.AuthService）；
  - 带账密参数 → 路线② 账号密码登录（src/credential_auth，可整体裁剪）。
  卡片回调与带参查询同走路线②：grade 模块在内存中按 session_id
  暂存凭据与会话句柄；回调优先复用已建立的保活连接，凭据不落盘。

登录策略（票据缓存/分类重试/锁）已全部迁至 src/credential_auth，
本模块不再实现任何登录逻辑。
"""

import asyncio
import logging

import httpx

from src.sessions import SessionContext, get_facade

from .card_builder import CourseGrade, SemesterGrades

logger = logging.getLogger("module.grade.service")

# 成绩数据请求的网络重试。
_RETRY_MAX = 3
_RETRY_DELAY = 1.5


async def _run_with_retry(fn, *args, **kwargs):
    """带自动重试的异步调用，遇到网络错误时自动重试。"""
    last_exc = None
    for attempt in range(1, _RETRY_MAX + 1):
        try:
            return await fn(*args, **kwargs)
        except (TimeoutError, OSError, httpx.RequestError) as e:
            last_exc = e
            logger.warning("成绩数据网络错误 attempt=%s/%s error=%s", attempt, _RETRY_MAX, type(e).__name__)
            if attempt < _RETRY_MAX:
                await asyncio.sleep(_RETRY_DELAY * attempt)
    raise last_exc


class _PersistentCM:
    """会话句柄保活包装：__aexit__ 不关闭底层连接，供成绩卡片回调复用。

    首次查询结束时真实连接保持打开（CAS + EAMS 均存活），
    后续回调直接用同一连接查询，避免账密/TGC 重复登录。
    """

    def __init__(self, handle):
        self._handle = handle

    async def __aenter__(self):
        return await self._handle.__aenter__()

    async def __aexit__(self, *args):
        pass  # 保活：不关闭，由持有方显式 close()

    async def close(self) -> None:
        await self._handle.__aexit__(None, None, None)


class GradeService:
    """成绩查询服务。

    构造参数三种形态：
      - 仅 auth                  → 路线① 默认会话（无参 /get_grade）
      - auth + username/password → 路线② 账密登录（带参 /get_grade 或卡片回调）
      - auth + reuse_cm          → 复用已建立的账密会话句柄（卡片回调）
    账密凭据仅保存在内存（本实例与 grade 模块的 session 表），不落盘。
    """

    def __init__(
        self,
        *,
        auth=None,
        username: str | None = None,
        password: str | None = None,
        status_callback=None,
        reuse_cm=None,
    ):
        self._auth = auth
        self._username = username
        self._password = password
        self._status_callback = status_callback
        self._reuse_cm = reuse_cm
        self._facade = get_facade()
        self._cred_cm = None  # 账号密码登录成功后的保活句柄
        if (username or password) and not (username and password):
            raise ValueError("成绩查询的账号密码必须同时提供")

    @property
    def persistent_cm(self):
        """账密登录成功后的保活会话句柄（供卡片回调复用）；无则 None。"""
        return self._cred_cm

    async def _session_context(self):
        """获取会话上下文（门面分派：无账密走路线①，有账密走路线②）。"""
        if self._reuse_cm is not None:
            return SessionContext(cm=self._reuse_cm)
        sctx = await self._facade.eams_session(
            username=self._username,
            password=self._password,
            status_callback=self._status_callback,
        )
        keep = _PersistentCM(sctx.cm)
        self._cred_cm = keep
        return SessionContext(cm=keep)

    async def _run_query(self, query):
        """执行查询并分派到对应会话路径。

        route①（无账密且无复用句柄）→ 经 auth.run_eams：查询期会话失效时
        自动作废缓存 + 刷新会话 + 重建后重跑一次（Phase B）；
        route②（账密 / 卡片回调复用句柄）→ credential 后端自带分类重试。
        """
        if self._username is None and self._reuse_cm is None:
            if self._auth is None:
                raise RuntimeError("SessionFacade 未初始化：缺少 AuthService")
            return await self._auth.run_eams(query)
        sctx = await self._session_context()
        async with sctx.cm as eams:
            return await query(eams)

    async def get_semesters(self) -> list[tuple[int, str]]:
        """获取该学生有成绩的学期列表，返回 [(semester_id, semester_name), ...]。"""

        async def _query(eams):
            gm = eams.get_grade_manager()
            semesters = await gm.get_semesters()
            sorted_items = sorted(
                semesters.items(),
                key=lambda x: x[1][1],
                reverse=True,
            )
            return [(sid, name) for sid, (name, _) in sorted_items]

        return await _run_with_retry(self._run_query, _query)

    async def get_grade_by_semester(
        self, semester_id: int,
    ) -> SemesterGrades:
        """查询指定学期的成绩。"""

        async def _query(eams):
            gm = eams.get_grade_manager()
            semesters = await gm.get_semesters()
            semester_name = semesters.get(semester_id, (f"学期{semester_id}",))[0]
            sheet = await gm.get_grade_sheet(semesters=semester_id)
            courses = [
                CourseGrade(
                    name=c.name, credits=c.credits,
                    gpa=c.gpa, score=c.score,
                )
                for c in sheet.courses if not c.abandoned
            ]
            return SemesterGrades(
                semester_name=semester_name,
                semester_id=semester_id,
                courses=courses,
            )

        return await _run_with_retry(self._run_query, _query)

    async def get_all_grades(self) -> list[SemesterGrades]:
        """查询全部学期的成绩（单次会话，一并获取学期列表和成绩）。"""

        async def _query(eams):
            gm = eams.get_grade_manager()
            # 一次会话同时获取学期列表 + 全部成绩
            semesters = await gm.get_semesters()
            sorted_items = sorted(
                semesters.items(),
                key=lambda x: x[1][1],
                reverse=True,
            )
            semester_order = [(sid, name) for sid, (name, _) in sorted_items]
            sheet = await gm.get_grade_sheet()

            sem_courses: dict[int, list[CourseGrade]] = {}
            for c in sheet.courses:
                if c.abandoned:
                    continue
                sem_courses.setdefault(c.semester, []).append(
                    CourseGrade(
                        name=c.name, credits=c.credits,
                        gpa=c.gpa, score=c.score,
                    )
                )

            return [
                SemesterGrades(
                    semester_name=sname,
                    semester_id=sid,
                    courses=sem_courses.get(sid, []),
                )
                for sid, sname in semester_order
            ]

        return await _run_with_retry(self._run_query, _query)

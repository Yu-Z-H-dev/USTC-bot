import importlib
import unittest
from unittest.mock import patch


grade_module = importlib.import_module("modules.grade")


class _FakeBot:
    def __init__(self):
        self.cards = []
        self.texts = []

    async def send_card(self, card):
        self.cards.append(card)

    async def send_text(self, text):
        self.texts.append(text)


class _FakeGradeService:
    """模拟 GradeService：默认 / 账密两条登录路径。"""
    created = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.__class__.created.append(kwargs)
        self.persistent_cm = None

    async def get_semesters(self):
        return [(202501, "2025-2026 秋季学期")]

    async def get_grade_by_semester(self, semester_id):
        from modules.grade.card_builder import CourseGrade, SemesterGrades
        return SemesterGrades(
            semester_name="2025-2026 秋季学期",
            semester_id=semester_id,
            courses=[CourseGrade(name="测试课程", credits=2.0, gpa=4.0, score="95")],
        )

    async def get_all_grades(self):
        from modules.grade.card_builder import CourseGrade, SemesterGrades
        return [
            SemesterGrades(
                semester_name="2025-2026 秋季学期",
                semester_id=202501,
                courses=[CourseGrade(name="测试课程", credits=2.0, gpa=4.0, score="95")],
            ),
        ]


class GradeCommandRoutingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = _FakeBot()
        self.previous_bot = grade_module._bot
        self.previous_auth = grade_module._auth
        grade_module._bot = self.bot
        grade_module._auth = object()
        grade_module._grade_sessions.clear()
        grade_module._grade_session_handles.clear()
        for task in list(grade_module._grade_session_timers.values()):
            if not task.done():
                task.cancel()
        grade_module._grade_session_timers.clear()
        _FakeGradeService.created.clear()

    def tearDown(self):
        grade_module._bot = self.previous_bot
        grade_module._auth = self.previous_auth
        grade_module._grade_sessions.clear()
        grade_module._grade_session_handles.clear()
        for task in list(grade_module._grade_session_timers.values()):
            if not task.done():
                task.cancel()
        grade_module._grade_session_timers.clear()

    async def test_default_query_uses_default_auth_path(self):
        with patch.object(grade_module, "GradeService", _FakeGradeService):
            await grade_module._do_get_grade()

        self.assertEqual(_FakeGradeService.created, [{"auth": grade_module._auth}])
        # 默认账号卡片同样登记（值为 None），用于区分「默认卡片」与「已过期卡片」
        self.assertEqual(len(grade_module._grade_sessions), 1)
        self.assertIsNone(list(grade_module._grade_sessions.values())[0])
        self.assertEqual(len(self.bot.cards), 1)

    async def test_parameter_query_persists_credentials_in_memory(self):
        """带参登录成功后 _grade_sessions 只保存账密（内存），不落盘任何文件。"""
        with patch.object(grade_module, "GradeService", _FakeGradeService):
            await grade_module._do_get_grade("PB00000025", "secret")

        # 验证 GradeService 创建参数
        self.assertEqual(
            _FakeGradeService.created,
            [{
                "auth": grade_module._auth,
                "username": "PB00000025",
                "password": "secret",
                "status_callback": grade_module._send_auth_status,
            }],
        )

        # 验证 _grade_sessions 存的是 (username, password) 而不是文件路径
        session_id = self.bot.cards[0]["elements"][2]["actions"][0]["value"]["session_id"]
        self.assertEqual(
            grade_module._grade_sessions[session_id],
            ("PB00000025", "secret"),
        )
        # 注册的同时挂上过期定时器（当前 TTL = 2 小时）
        self.assertEqual(len(grade_module._grade_session_timers), 1)

    async def test_card_callback_uses_credentials_route(self):
        """卡片回调应凭内存账密走路线②（门面内 TGC 命中免重登）。"""
        with patch.object(grade_module, "GradeService", _FakeGradeService):
            await grade_module._do_get_grade("PB00000025", "secret")

        session_id = self.bot.cards[0]["elements"][2]["actions"][0]["value"]["session_id"]
        creds = grade_module._grade_sessions.get(session_id)
        self.assertIsNotNone(creds)

        _FakeGradeService.created.clear()

        with patch.object(grade_module, "GradeService", _FakeGradeService):
            await grade_module._query_and_send_grades(
                semester_id="202501",
                mode="single",
                semester_name="2025-2026 秋季学期",
                session_id=session_id,
                creds=creds,
            )

        # 验证回调用的 GradeService 构造参数包含账密（不再有任何 cookie 路径）
        self.assertEqual(len(_FakeGradeService.created), 1)
        kwargs = _FakeGradeService.created[0]
        self.assertEqual(kwargs["username"], "PB00000025")
        self.assertEqual(kwargs["password"], "secret")
        self.assertNotIn("cas_cookies_path", kwargs)
        self.assertNotIn("eams_cookies_path", kwargs)

        # 验证查询完成后 session 记录与过期定时器均已清理
        self.assertNotIn(session_id, grade_module._grade_sessions)
        self.assertNotIn(session_id, grade_module._grade_session_timers)

    async def test_card_callback_unknown_action(self):
        """非 grade_select 操作应返回 toast 而不触发后台查询。"""
        with patch.object(grade_module, "GradeService", _FakeGradeService),              patch("asyncio.create_task") as create_task:
            response = await grade_module._on_grade_card_action(
                {"action": "unknown_action", "session_id": "test"},
                "message-id",
            )

        self.assertEqual(response["toast"]["type"], "info")
        self.assertIn("未知操作", response["toast"]["content"])
        create_task.assert_not_called()

    async def test_card_callback_expired_session(self):
        """无 session_id 应提示过期。"""
        response = await grade_module._on_grade_card_action(
            {"action": "grade_select", "session_id": ""},
            "message-id",
        )

        self.assertEqual(response["toast"]["type"], "error")
        self.assertIn("过期", response["toast"]["content"])

    async def test_query_and_send_with_none_creds_uses_default_path(self):
        """内部函数 creds=None → 默认认证路径（默认账号卡片回调用）。"""
        with patch.object(grade_module, "GradeService", _FakeGradeService):
            await grade_module._query_and_send_grades(
                semester_id="202501",
                mode="single",
                semester_name="2025-2026 秋季学期",
                session_id="nonexistent_session",
                creds=None,
            )

        # 应使用默认认证路径（无 username/password）
        self.assertEqual(_FakeGradeService.created, [{"auth": grade_module._auth}])

    async def test_card_action_unknown_session_returns_expired_toast(self):
        """卡片回调时 session_id 不在登记表 → 明确提示过期，不误走默认账号。"""
        with patch.object(grade_module, "GradeService", _FakeGradeService), \
             patch("asyncio.create_task") as create_task:
            response = await grade_module._on_grade_card_action(
                {
                    "action": "grade_select",
                    "session_id": "never_registered",
                    "semester_id": "202501",
                    "mode": "single",
                    "semester_name": "2025-2026 秋季学期",
                },
                "message-id",
            )

        self.assertEqual(response["toast"]["type"], "error")
        self.assertIn("过期", response["toast"]["content"])
        create_task.assert_not_called()

    async def test_default_card_callback_uses_default_path(self):
        """默认账号卡片回调：registered None → 默认认证路径。"""
        with patch.object(grade_module, "GradeService", _FakeGradeService):
            await grade_module._do_get_grade()
        session_id = self.bot.cards[0]["elements"][2]["actions"][0]["value"]["session_id"]
        self.assertIsNone(grade_module._grade_sessions.get(session_id))

        _FakeGradeService.created.clear()
        with patch.object(grade_module, "GradeService", _FakeGradeService):
            await grade_module._query_and_send_grades(
                semester_id="202501",
                mode="single",
                semester_name="2025-2026 秋季学期",
                session_id=session_id,
                creds=grade_module._grade_sessions.get(session_id),
            )

        self.assertEqual(_FakeGradeService.created, [{"auth": grade_module._auth}])


class _FakeHandle:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class _HandleFakeService(_FakeGradeService):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.persistent_cm = _FakeHandle()


class GradeCardHandleReuseTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._patch = patch.object(grade_module, 'GradeService', _HandleFakeService)
        self._patch.start()
        grade_module._grade_sessions.clear()
        grade_module._grade_session_handles.clear()
        grade_module._bot = _FakeBot()
        _HandleFakeService.created.clear()

    def tearDown(self):
        self._patch.stop()
        grade_module._grade_session_handles.clear()
        grade_module._grade_sessions.clear()
        grade_module._bot = None

    async def test_callback_reuses_kept_handle_and_closes_it(self):
        await grade_module._do_get_grade('PB00000025', 'secret')
        session_id = grade_module._bot.cards[0]['elements'][2]['actions'][0]['value']['session_id']
        handle = grade_module._grade_session_handles.get(session_id)
        self.assertIsNotNone(handle)

        _HandleFakeService.created.clear()
        await grade_module._query_and_send_grades(
            semester_id='202501',
            mode='single',
            semester_name='2025-2026 秋季学期',
            session_id=session_id,
            creds=grade_module._grade_sessions.get(session_id),
            handle=handle,
        )

        self.assertEqual(len(_HandleFakeService.created), 1)
        self.assertIs(_HandleFakeService.created[0].get('reuse_cm'), handle)
        self.assertFalse(_HandleFakeService.created[0].get('username'))

        self.assertTrue(handle.closed)
        self.assertNotIn(session_id, grade_module._grade_sessions)
        self.assertNotIn(session_id, grade_module._grade_session_handles)


if __name__ == '__main__':
    unittest.main()

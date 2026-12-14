"""
选课辅助模块 — 选课人数报告、空位监控、抽签结果链处理。

命令说明：
  /course_report start          → 每 6h 报告已选课程人数/容量
  /course_report stop           → 停止
  /course_report status         → 查看状态
  /course_report once [学号 密码] → 立即生成一次报告（可选指定账号账密登录）

  /course_list                    → 查看选课结束后的最终课表（本周）
  /course_list all                → 本学期全部课表
  /course_list next               → 下一周
  /course_list <周次>             → 指定周次
  /course_list <学号>             → 开发版：查看指定账号课表

  /course_vacancy add CODE,...  → 添加空位监控课程
  /course_vacancy remove CODE   → 移除
  /course_vacancy list          → 查看监控列表
  /course_vacancy start         → 启动后台监控（每分钟检测）
  /course_vacancy stop          → 停止

  /course_lottery "时间" CODE1,CODE2,...  → 配置抽签结果链
  /course_lottery cancel        → 取消
  /course_lottery status        → 查看状态
"""

import asyncio
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from src.config.settings import get_settings
from src.context import AppContext
from src.health import health
from src.router import CommandHandler, RouteRegistry
from src.sessions import FeatureNotAvailable, SessionAuthError
from src.utils.logger import get_logger

from .course_list import CourseListHandler
from .card_builder import (
    build_lottery_confirm_card,
    build_lottery_result_card,
    build_report_card,
    build_vacancy_card,
)
from .scheduler import (
    CourseReportScheduler,
    LotteryScheduler,
    VacancyScheduler,
    get_lottery_chain,
    get_vacancy_courses,
    get_vacancy_courses_with_names,
    save_lottery_chain,
    set_vacancy_courses,
    update_vacancy_course_name,
)
from .service import CourseAssistService

logger = get_logger("module.course_assist")

_bot = None
_auth = None

# 抽签链确认会话缓存: session_id → {lottery_time, course_codes, pre_selected}
_lottery_sessions: dict[str, dict] = {}

# 调度器实例
_report_scheduler: CourseReportScheduler | None = None
_vacancy_scheduler: VacancyScheduler | None = None
_lottery_scheduler: LotteryScheduler | None = None

def set_bot(bot) -> None:
    global _bot
    _bot = bot

def set_auth(auth) -> None:
    global _auth
    _auth = auth

def _init_from_ctx(ctx: AppContext = None) -> None:
    """从 AppContext 设置 _auth（bot 在 bot 创建后通过 set_bot 注入）。"""
    global _auth
    if ctx is None:
        from src.context import get_context
        ctx = get_context()
    if ctx.auth:
        _auth = ctx.auth

def get_card_action_handler():
    """返回卡片交互处理器，供 main.py 注册到 BotClient。"""
    return _on_course_card_action

# ── 辅助函数 ──────────────────────────────────

def _get_service() -> CourseAssistService:
    """使用统一认证服务创建服务实例。"""
    return CourseAssistService(auth=_auth)


async def _send_auth_status(message: str) -> None:
    """登录重试等进度推送（bot 在线时发到飞书）。"""
    if _bot:
        try:
            await _bot.send_text(message)
        except Exception:
            logger.debug("选课登录状态通知失败", exc_info=True)


async def _do_report(
    username: str | None = None,
    password: str | None = None,
) -> str | None:
    """执行一次选课人数报告并发送卡片。返回 "sent" 或 None。

    无账密参数走默认会话（路线①）；带账密参数走账密登录（路线②，
    发布版未打包 src/credential_auth 时收到 FeatureNotAvailable 提示）。
    """
    if not _bot:
        return None
    try:
        service = CourseAssistService(
            auth=_auth,
            username=username,
            password=password,
            status_callback=_send_auth_status,
        )
        courses = await service.get_selected_with_counts()
        if not courses:
            await _bot.send_text("📊 当前未查询到已选课程，或无开放选课轮次")
            return "sent"
        card = build_report_card(courses)
        await _bot.send_card(card)
        return "sent"
    except FeatureNotAvailable as error:
        logger.warning("账号密码登录不可用: %s", error)
        await _bot.send_text(f"❌ {error}")
        return "failed"
    except SessionAuthError as error:
        logger.error("选课报告认证失败 category=%s", error.category, exc_info=True)
        if error.category == "invalid_credentials":
            await _bot.send_text("❌ CAS 登录失败：用户名或密码错误，请检查学号密码后重试。")
        else:
            await _bot.send_text("❌ 选课报告登录失败，请稍后重试。")
        return "failed"
    except Exception as error:
        logger.error(f"选课报告生成失败: {error}", exc_info=True)
        await _bot.send_text("❌ 选课人数报告失败，教务系统暂时不可用，请稍后重试。")
        return "failed"


def _get_or_create_report_scheduler() -> CourseReportScheduler:
    global _report_scheduler
    if _report_scheduler is None:

        async def _check_and_report():
            """定时检测：查询已选课程人数并发送报告卡片。"""
            return await _do_report()

        _report_scheduler = CourseReportScheduler(_check_and_report)
    return _report_scheduler

async def _fetch_ratings_for_courses(
    courses: list,
    service: CourseAssistService,
) -> dict[str, list[dict]]:
    """并发获取多个教学班的评课社区评分（合授+单人），按教学班代码返回。

    icourse.club 是外部站点，用 Semaphore(5) 限流避免被封。
    返回 {code: [{"label": "侯中怀、李群祥", "score": "9.7", ...}, ...]}
    """
    sem = asyncio.Semaphore(5)

    async def _fetch_one(c):
        async with sem:
            try:
                return (c.code, await service.fetch_ratings_for_lesson(c.name, c.teachers))
            except Exception:
                return None

    results = await asyncio.gather(*[_fetch_one(c) for c in courses])
    ratings: dict[str, list[dict]] = {}
    for item in results:
        if item and item[1]:
            ratings[item[0]] = item[1]
    return ratings

def _get_or_create_vacancy_scheduler() -> VacancyScheduler:
    global _vacancy_scheduler
    if _vacancy_scheduler is None:

        async def _check_vacancy():
            """检测所有监控课程是否有空位，每门课只尝试报名一次后移除。"""
            if not _bot:
                return []
            courses = get_vacancy_courses()
            if not courses:
                return []
            service = _get_service()
            details = await service.get_batch_course_details(courses)
            for c in details:
                if c.name.startswith("[未找到"):
                    # 无效代码 → 移除
                    remaining = [x for x in get_vacancy_courses() if x != c.code]
                    set_vacancy_courses(remaining)
                    continue

                if c.enrolled is not None and c.enrolled < c.limit:
                    # 发现空位 → 尝试报名一次，无论成败移除
                    try:
                        result = await service.add_course(c.code)
                    except Exception as e:
                        result_text = f"❌ **{c.name}**（{c.code}）报名异常：{str(e)[:100]}"
                    else:
                        if result.success:
                            result_text = f"🎉 **报名成功！**\n{c.code} {c.name}\n已成功抢到名额！✅"
                        else:
                            err = result.error or "未知原因"
                            result_text = f"⚠️ **{c.name}**（{c.code}）有空位，但报名失败\n原因：{err}"

                    # 无论成功失败，尝试后都从监控列表移除
                    remaining = [x for x in get_vacancy_courses() if x != c.code]
                    set_vacancy_courses(remaining)
                    await _bot.send_text(result_text)

            return []

        _vacancy_scheduler = VacancyScheduler(_check_vacancy)
    return _vacancy_scheduler

def _get_or_create_lottery_scheduler() -> LotteryScheduler:
    global _lottery_scheduler
    if _lottery_scheduler is None:

        async def _lottery_chain_handler(
            course_codes: list[str],
            pre_selected: dict[str, bool],
            _post_selected_placeholder: set[str],
        ) -> list[dict]:
            """检测抽签结果并执行链式处理。

            通过 pinned: False→True 检测中签：
            - 抽签前在已选列表（pinned=False）→ 抽签后 pinned=True → 中签 ✅
            - 抽签前在已选列表（pinned=False）→ 抽签后不在已选列表 → 未中签 ❌
            - 抽签前不在已选列表 → 替补，尝试报名
            - 抽签前已确认（pinned=True）→ 跳过（不是本次抽签的关注对象）
            """
            if not _bot:
                return [{"finalized": True}]
            service = _get_service()

            # 获取当前已选课程（含 pinned 状态）
            selected_courses = await service.get_selected_with_counts()
            post_status: dict[str, bool] = {c.code: c.pinned for c in selected_courses}

            changed = False
            chain_results = []
            stop_chain = False

            for code in course_codes:
                if stop_chain:
                    break

                pre_pinned = pre_selected.get(code)
                post_pinned = post_status.get(code)

                if pre_pinned is not None:
                    # ── 该课程在抽签前就在已选列表中 ──
                    if pre_pinned is True:
                        # 抽签前就已经是"已选中"（教务处安排），不是本次抽签的关注对象
                        # 跳过不处理，继续检测后续课程
                        continue

                    # 抽签前是"待抽签"（pinned=False）
                    if post_pinned is True:
                        # pinned: False → True → 真正中签！
                        chain_results.append({
                            "code": code,
                            "name": next(
                                (c.name for c in selected_courses if c.code == code),
                                code,
                            ),
                            "success": True,
                            "is_lottery": True,
                            "message": "✅ 抽签选中！",
                            "finalized": True,
                        })
                        stop_chain = True
                        changed = True
                    elif post_pinned is False:
                        # 仍在已选列表但 pinned 还是 False → 抽签结果未出
                        pass
                    else:
                        # 从已选列表消失 → 未中签
                        chain_results.append({
                            "code": code,
                            "name": code,
                            "success": False,
                            "is_lottery": True,
                            "message": "❌ 未中签",
                            "finalized": False,
                        })
                        changed = True
                else:
                    # ── 替补课程：不在已选列表中，尝试报名 ──
                    try:
                        response = await service.add_course(code)
                        try:
                            info = await service.get_course_details(code)
                            name = info.name if info else code
                        except Exception:
                            name = code
                        if response.success:
                            chain_results.append({
                                "code": code,
                                "name": name,
                                "success": True,
                                "is_lottery": False,
                                "message": "✅ 报名成功！",
                                "finalized": True,
                            })
                            stop_chain = True
                            changed = True
                        else:
                            err = response.error or "失败"
                            chain_results.append({
                                "code": code,
                                "name": name,
                                "success": False,
                                "is_lottery": False,
                                "message": f"❌ {err}",
                                "finalized": False,
                            })
                            changed = True
                    except Exception as e:
                        chain_results.append({
                            "code": code,
                            "name": code,
                            "success": False,
                            "is_lottery": False,
                            "message": f"❌ 异常: {str(e)[:30]}",
                            "finalized": False,
                        })
                        changed = True

            # 没有任何变化 → 抽签结果还没出来，继续轮询
            if not changed:
                return []

            # 构造更友好的结果（补充课程名）
            all_info = await service.get_batch_course_details(
                [r["code"] for r in chain_results]
            )
            info_map = {info.code: info.name for info in all_info}
            for r in chain_results:
                if r["name"] == r["code"] and r["code"] in info_map:
                    r["name"] = info_map[r["code"]]

            total_failed = all(not r["success"] for r in chain_results) and bool(chain_results)

            # 发送结果卡片
            result_card = build_lottery_result_card(
                results=chain_results,
                total_failed=total_failed,
            )
            await _bot.send_card(result_card)

            # 全部返回 finalized 标记
            for r in chain_results:
                r["finalized"] = True
            return chain_results

        async def _refresh_snapshot() -> dict[str, bool]:
            """抽签前 5 分钟刷新基准快照，确保快照反映最新的已选状态。"""
            try:
                service = _get_service()
                courses = await service.get_selected_with_counts()
                return {c.code: c.pinned for c in courses}
            except Exception as e:
                logger.warning(f"刷新基准快照失败: {e}")
                return {}

        async def _send_notification(card: dict):
            if _bot:
                await _bot.send_card(card)

        _lottery_scheduler = LotteryScheduler(
            _lottery_chain_handler, _send_notification,
            refresh_snapshot_fn=_refresh_snapshot,
        )
    return _lottery_scheduler

# ── 卡片交互回调 ──────────────────────────────

async def _on_course_card_action(action_value: dict, open_message_id: str, operator_open_id: str = "") -> dict:
    """处理选课辅助相关的卡片交互。"""
    action = action_value.get("action")

    if action == "lottery_confirm":
        return await _handle_lottery_confirm(action_value)

    if action == "enroll_lesson":
        return await _handle_enroll_lesson(action_value)

    if action == "drop_lesson":
        return await _handle_drop_lesson(action_value)

    if action == "course_fit_quick":
        return await _handle_fit_quick(action_value)

    return {"toast": {"type": "info", "content": "未知操作"}}


async def _handle_fit_quick(action_value: dict) -> dict:
    """处理「查看教学班详情」按钮点击，快速执行 /course_fit 课程名。"""
    course_name = action_value.get("course_name", "")
    if not course_name:
        return {"toast": {"type": "error", "content": "无效的课程名"}}
    if not _bot:
        return {"toast": {"type": "error", "content": "机器人未就绪"}}
    try:
        handler = CourseFitHandler()
        # 后台执行（_do_fit 需要爬评分、简介，超过 2.5s 卡片回调限制）
        asyncio.create_task(handler._do_fit(free_slots=None, course_name=course_name))
        return {"toast": {"type": "info", "content": f"正在查询 {course_name} 的详情..."}}
    except Exception as e:
        logger.error(f"课程快捷查询失败: {e}")
        return {"toast": {"type": "error", "content": f"查询失败: {str(e)[:30]}"}}


async def _handle_enroll_lesson(action_value: dict) -> dict:
    code = action_value.get("code", "")
    name = action_value.get("name", code)
    if not code:
        return {"toast": {"type": "error", "content": "无效的课程代码"}}
    try:
        service = _get_service()
        result = await service.add_course(code)
        if result.success:
            if _bot:
                asyncio.create_task(_bot.send_text(f"🎉 报名成功！{code} {name}"))
            return {"toast": {"type": "success", "content": f"{name} 报名成功！"}}
        else:
            err = (result.error or "未知原因")[:30]
            return {"toast": {"type": "error", "content": f"报名失败: {err}"}}
    except Exception as e:
        return {"toast": {"type": "error", "content": f"异常: {str(e)[:30]}"}}

async def _handle_drop_lesson(action_value: dict) -> dict:
    code = action_value.get("code", "")
    name = action_value.get("name", code)
    if not code:
        return {"toast": {"type": "error", "content": "无效的课程代码"}}
    try:
        service = _get_service()
        result = await service.drop_course(code)
        if result.success:
            if _bot:
                asyncio.create_task(_bot.send_text(f"✅ 退课成功！{code} {name}"))
            return {"toast": {"type": "success", "content": f"{name} 退课成功！"}}
        else:
            err = (result.error or "未知原因")[:30]
            return {"toast": {"type": "error", "content": f"退课失败: {err}"}}
    except Exception as e:
        return {"toast": {"type": "error", "content": f"异常: {str(e)[:30]}"}}

async def _handle_lottery_confirm(action_value: dict) -> dict:
    """处理抽签链确认/取消按钮。"""
    session_id = action_value.get("session_id")
    confirm = action_value.get("confirm")

    if not session_id:
        return {"toast": {"type": "error", "content": "会话已过期"}}

    session = _lottery_sessions.pop(session_id, None)
    if not session:
        return {"toast": {"type": "error", "content": "会话已过期，请重新配置"}}

    if confirm != "true":
        return {"toast": {"type": "info", "content": "已取消抽签链调度"}}

    # 确认调度
    lottery_time = session["lottery_time"]
    course_codes = session["course_codes"]
    pre_selected: dict[str, bool] = session.get("pre_selected", {})

    # 保存配置到文件
    save_lottery_chain(lottery_time, course_codes)

    # 启动调度器
    scheduler = _get_or_create_lottery_scheduler()
    scheduler.set_pre_snapshot(pre_selected)
    msg = scheduler.schedule(lottery_time, course_codes)

    if _bot:
        asyncio.create_task(_bot.send_text(msg))

    return {"toast": {"type": "success", "content": "抽签链已调度！到期自动执行"}}

# ── 命令处理器 ──────────────────────────────────

class CourseReportHandler(CommandHandler):
    """选课人数报告命令。"""

    async def handle(self, args: list[str]) -> str:
        if not args:
            scheduler = _get_or_create_report_scheduler()
            return scheduler.get_status() + (
                "\n\n用法:\n"
                "  /course_report start         - 启动（每6小时）\n"
                "  /course_report stop          - 停止\n"
                "  /course_report status        - 查看状态\n"
                "  /course_report once [学号] - 立即生成一次报告（密码从配置读取）"
            )

        sub = args[0].lower()

        if sub == "once":
            # 立即执行一次报告：无参走默认会话；带学号走账密登录（路线②）
            from src.accounts import split_account_arg

            account, rest, err = split_account_arg(args[1:])
            if err:
                return err
            if rest:
                return "用法: /course_report once [学号]\n（密码从 config.yaml 读取，无需输入）"
            if account is not None:
                asyncio.create_task(_do_report(account.username, account.password))
            else:
                asyncio.create_task(_do_report())
            return "⏳ 正在生成选课人数报告，请稍候..."

        scheduler = _get_or_create_report_scheduler()

        if sub == "start":
            return scheduler.start()
        if sub == "stop":
            return scheduler.stop()
        if sub == "status":
            return scheduler.get_status()
        return f"未知子命令: {sub}"

    def get_usage(self) -> str:
        return (
            "/course_report start          - 每6h报告已选课程人数/容量\n"
            "/course_report stop           - 停止\n"
            "/course_report status         - 查看状态\n"
            "/course_report once           - 立即生成一次报告（默认账号）\n"
            "/course_report once 学号  - 立即生成一次报告（指定账号，密码从配置读取）"
        )

    def get_usage_simple(self) -> str:
        return "/course_report [start|stop|status|once]  - 管理选课人数报告"

class CourseVacancyHandler(CommandHandler):
    """空位监控命令。"""

    async def handle(self, args: list[str]) -> str:
        if not args:
            courses = get_vacancy_courses()
            scheduler = _get_or_create_vacancy_scheduler()
            status = scheduler.get_status()
            return status + (
                f"\n\n监控课程: {', '.join(courses) or '无'}\n"
                "\n用法:\n"
                "  /course_vacancy add CODE1,CODE2,...  - 添加监控课程\n"
                "  /course_vacancy remove CODE          - 移除\n"
                "  /course_vacancy list                 - 查看列表\n"
                "  /course_vacancy start                - 启动监控（每分钟）\n"
                "  /course_vacancy stop                 - 停止"
            )

        sub = args[0].lower()
        scheduler = _get_or_create_vacancy_scheduler()

        if sub == "add":
            if len(args) < 2:
                return "❌ 请提供课程代码，如: /course_vacancy add MATH1006.01,MATH1007.01"
            # 支持逗号分隔和空格分隔两种方式
            raw = " ".join(args[1:])
            new_codes = [c.strip() for c in raw.replace(",", " ").split() if c.strip()]
            existing = get_vacancy_courses()
            existing_set = set(existing)
            added = [c for c in new_codes if c not in existing_set]
            if not added:
                return "ℹ️ 这些课程已在监控列表中"

            # 在线验证课程代码是否存在，并获取课程名
            invalid = []
            valid = []
            name_map = {}
            try:
                service = _get_service()
                for code in added:
                    info = await service.get_course_details(code)
                    if info and not info.name.startswith("[未找到"):
                        valid.append(code)
                        name_map[code] = info.name
                    else:
                        invalid.append(code)
            except Exception:
                valid = added

            if invalid:
                msg = f"❌ 以下课程代码不存在，已跳过：\n" + "\n".join(f"  {c}" for c in invalid)
            else:
                msg = ""

            if valid:
                # 先存代码，再逐个更新名称
                all_courses = existing + valid
                set_vacancy_courses(all_courses)
                for code in valid:
                    if code in name_map:
                        update_vacancy_course_name(code, name_map[code])
                name_list = ", ".join(f"{c}{' ' + name_map[c] if c in name_map else ''}" for c in valid)
                msg += f"\n✅ 已添加 {len(valid)} 门课：{name_list}\n当前共 {len(all_courses)} 门"

            return msg or "❌ 所有课程代码均无效"

        if sub == "remove":
            if len(args) < 2:
                return "❌ 请提供要移除的课程代码"
            target = args[1].strip()
            existing = get_vacancy_courses()
            if target not in existing:
                return f"❌ 课程 {target} 不在监控列表中"
            new_list = [c for c in existing if c != target]
            set_vacancy_courses(new_list)
            return f"✅ 已移除 {target}\n当前共 {len(new_list)} 门"

        if sub == "list":
            items = get_vacancy_courses_with_names()
            if not items:
                return "📋 监控列表为空"
            lines = [f"📋 共 {len(items)} 门监控课程："]
            for i, (code, name) in enumerate(items, 1):
                name_str = f"（{name}）" if name else ""
                lines.append(f"  {i}. {code} {name_str}")
            return "\n".join(lines)

        if sub == "start":
            courses = get_vacancy_courses()
            if not courses:
                return "❌ 监控列表为空，请先用 add 添加课程"
            return scheduler.start()

        if sub == "stop":
            return scheduler.stop()

        return f"未知子命令: {sub}"

    def get_usage(self) -> str:
        return (
            "/course_vacancy add CODE1,CODE2,...  - 添加监控课程\n"
            "/course_vacancy remove CODE          - 移除\n"
            "/course_vacancy list                 - 查看列表\n"
            "/course_vacancy start                - 启动监控\n"
            "/course_vacancy stop                 - 停止"
        )

    def get_usage_simple(self) -> str:
        return "/course_vacancy [add|remove|list|start|stop]  - 管理空位监控"

class CourseLotteryHandler(CommandHandler):
    """抽签结果链命令。"""

    async def handle(self, args: list[str]) -> str:
        if not args:
            scheduler = _get_or_create_lottery_scheduler()
            return scheduler.get_status() + (
                "\n\n用法:\n"
                '  /course_lottery "时间" CODE1,CODE2,...\n'
                "    示例: /course_lottery \"2026-07-29 18:00\" MATH1006.01,MATH1007.01\n"
                "  /course_lottery cancel          - 取消调度\n"
                "  /course_lottery status          - 查看状态"
            )

        sub = args[0].lower()

        if sub == "cancel":
            scheduler = _get_or_create_lottery_scheduler()
            return scheduler.cancel()

        if sub == "status":
            scheduler = _get_or_create_lottery_scheduler()
            return scheduler.get_status()

        return f"未知子命令: {sub}"

    async def _handle_schedule(self, args: list[str]) -> str:
        """处理抽签链配置。"""
        if len(args) < 2:
            return (
                "❌ 参数不完整\n"
                '用法: /course_lottery "2026-07-29 18:00" CODE1,CODE2,...\n'
                "示例: /course_lottery \"2026-07-29 18:00\" MATH1006.01,MATH1007.01"
            )

        # 处理引号被空格分割的问题：
        # /course_lottery "2026-07-29 18:00" MATH1006.01
        # → args = ['"2026-07-29', '18:00"', 'MATH1006.01']
        if args[0].startswith('"') and not args[0].endswith('"'):
            if len(args) < 3:
                return (
                    "❌ 参数不完整\n"
                    '用法: /course_lottery "2026-07-29 18:00" CODE1,CODE2,...'
                )
            lottery_time = (args[0] + " " + args[1]).strip('" ')
            course_args = args[2:]
        else:
            lottery_time = args[0].strip("\"' ")
            course_args = args[1:]

        # 合并所有剩余参数作为课程代码（支持逗号分隔和空格分隔）
        course_codes = []
        for part in course_args:
            for code in part.split(","):
                code = code.strip()
                if code:
                    course_codes.append(code)

        if not course_codes:
            return "❌ 请提供至少一门课程代码"

        # 验证时间格式
        try:
            datetime.strptime(lottery_time, "%Y-%m-%d %H:%M")
        except ValueError:
            return (
                "❌ 时间格式错误，请使用 YYYY-MM-DD HH:MM 格式\n"
                '  正确示例: /course_lottery "2026-07-29 18:00" MATH1006.01'
            )

        # 查询当前已选课程 + 各课程详细信息
        if _bot:
            asyncio.create_task(
                _do_lottery_preview(lottery_time, course_codes)
            )

        return "⏳ 正在查询课程详情，请稍候..."

    def get_usage(self) -> str:
        return (
            '/course_lottery "时间" CODE1,CODE2,...\n'
            "  示例: /course_lottery \"2026-07-29 18:00\" MATH1006.01\n"
            '/course_lottery cancel  - 取消调度\n'
            '/course_lottery status  - 查看状态'
        )

async def _do_lottery_preview(
    lottery_time: str,
    course_codes: list[str],
) -> None:
    """查询课程详情并发送确认卡片。"""
    if not _bot:
        return

    try:
        service = _get_service()

        # 获取当前已选课程列表（作为抽签基准快照）
        # 保存每门课的 pinned 状态，后续通过 pinned: False→True 判定中签
        selected_courses = await service.get_selected_with_counts()
        pre_selected: dict[str, bool] = {c.code: c.pinned for c in selected_courses}

        # 获取所有课程的详细信息
        details = await service.get_batch_course_details(course_codes)

        if not details:
            await _bot.send_text("❌ 未查询到任何课程信息")
            return

        # 创建确认会话
        session_id = str(uuid.uuid4())
        _lottery_sessions[session_id] = {
            "lottery_time": lottery_time,
            "course_codes": course_codes,
            "pre_selected": pre_selected,
        }

        # 构建确认卡片
        card = build_lottery_confirm_card(
            lottery_time=lottery_time,
            courses=details,
            session_id=session_id,
        )
        await _bot.send_card(card)

    except Exception as e:
        logger.error(f"抽签链预览失败: {e}", exc_info=True)
        if _bot:
            await _bot.send_text(f"❌ 查询课程信息失败: {str(e)[:200]}")

    def get_usage_simple(self) -> str:
        return "/course_lottery [cancel|status]  - 管理抽签链"

class CourseEnrollHandler(CommandHandler):
    """手动报名课程命令。"""

    async def handle(self, args: list[str]) -> str:
        if not args:
            return (
                "❌ 请提供课程代码\n"
                "用法: /course_enroll MATH1006.01"
            )

        code = args[0].strip()

        # 先查一下课程名称
        try:
            service = _get_service()
            info = await service.get_course_details(code)
            name = info.name if info else code
        except Exception:
            name = code

        # 异步执行报名（不阻塞响应）
        if _bot:
            asyncio.create_task(self._do_enroll(code, name))

        return f"⏳ 正在尝试报名 {name}（{code}），请稍候..."

    async def _do_enroll(self, code: str, name: str) -> None:
        if not _bot:
            return
        try:
            service = _get_service()
            result = await service.add_course(code)
            if result.success:
                await _bot.send_text(
                    f"🎉 **报名成功！**\n"
                    f"{code} {name}\n"
                    f"恭喜选上这门课！✅"
                )
            else:
                err = result.error or "未知原因"
                await _bot.send_text(
                    f"❌ **报名失败**\n"
                    f"{code} {name}\n"
                    f"原因：{err}"
                )
        except Exception as e:
            await _bot.send_text(
                f"❌ **报名异常**\n"
                f"{code} {name}\n"
                f"错误：{str(e)[:200]}"
            )

    @property
    def is_low_level(self) -> bool:
        return True

    def get_usage(self) -> str:
        return "/course_enroll CODE  - 报名指定课程\n示例: /course_enroll MATH1006.01"

    def get_usage_simple(self) -> str:
        return "/course_enroll <CODE>  - 报名指定课程"

class CourseDropHandler(CommandHandler):
    """退课命令。"""

    async def handle(self, args: list[str]) -> str:
        if not args:
            return "❌ 请提供课程代码\n用法: /course_drop MATH1006.01"

        code = args[0].strip()

        try:
            service = _get_service()
            info = await service.get_course_details(code)
            name = info.name if info and not info.name.startswith("[未找到") else code
        except Exception:
            name = code

        try:
            result = await service.drop_course(code)
            if result.success:
                return f"✅ **退课成功**\n{code} {name}"
            else:
                err = result.error or "未知原因"
                return f"❌ **退课失败**\n{code} {name}\n原因：{err}"
        except Exception as e:
            return f"❌ **退课异常**\n{code} {name}\n错误：{str(e)[:200]}"

    @property
    def is_low_level(self) -> bool:
        return True

    def get_usage(self) -> str:
        return "/course_drop CODE  - 退课\n示例: /course_drop MATH1006.01"

class CourseSearchHandler(CommandHandler):
    """搜索课程命令。"""

    async def handle(self, args: list[str]) -> str:
        if not args:
            return (
                "❌ 请提供搜索关键词\n"
                "用法: /course_search <关键词> [时间]\n"
                '示例: /course_search 数学分析\n'
                '示例: /course_search 数学分析 3(8,9)    ← 筛选周三8-9节'
            )

        keyword = args[0]
        time_filter = args[1] if len(args) >= 2 else ""

        import re
        weekday = None
        period_start = None
        period_end = None
        time_match = re.match(r"(\d)\((\d+),(\d+)\)", time_filter)
        if time_match:
            weekday = int(time_match.group(1))
            period_start = int(time_match.group(2))
            period_end = int(time_match.group(3))

        if _bot:
            asyncio.create_task(
                self._do_search(keyword, time_filter, weekday, period_start, period_end)
            )

        time_desc = f"时间 `{time_filter}` " if time_filter else ""
        return f"⏳ 正在搜索 {keyword} {time_desc}，请稍候..."

    async def _do_search(
        self, keyword, time_filter, weekday, period_start, period_end,
    ) -> None:
        if not _bot:
            return
        try:
            service = _get_service()
            results = await service.search_lessons(
                keyword=keyword, weekday=weekday,
                period_start=period_start, period_end=period_end,
            )

            # 获取课程简介（按课名去重，并发拉取）
            intros = {}
            seen_names = set()
            intro_lessons = []
            for c in results:
                if c.name not in seen_names:
                    seen_names.add(c.name)
                    intro_lessons.append(c)

            async def _fetch_one_intro(c):
                try:
                    _result = await service.fetch_course_intro(c.lesson_id)
                    intro_text = _result.get("intro", "")
                    _style = _result.get("score_mark_style", "")
                    if _style:
                        intro_text += "\n\n📊 评分方式：" + _style
                    return (c.name, intro_text) if intro_text else None
                except Exception:
                    return None

            intro_results = await asyncio.gather(*[_fetch_one_intro(c) for c in intro_lessons])
            for item in intro_results:
                if item:
                    intros[item[0]] = item[1]

            # 获取评课社区评分
            ratings = await _fetch_ratings_for_courses(results, service)

            from .card_builder import build_search_results_card
            card = build_search_results_card(keyword, time_filter, results, intros=intros, ratings=ratings)
            await _bot.send_card(card)
        except Exception as e:
            logger.error(f"搜索课程失败: {e}", exc_info=True)
            await _bot.send_text(f"❌ 搜索失败: {str(e)[:200]}")

    def get_usage(self) -> str:
        return (
            "/course_search <关键词> [时间]  - 搜索可选课程\n"
            '示例: /course_search 数学分析\n'
            '示例: /course_search 数学分析 3(8,9)    ← 筛选周三8-9节'
        )

    def get_usage_simple(self) -> str:
        return "/course_search <关键词> [时间]  - 搜索可选课程"

class CourseFitHandler(CommandHandler):
    """空闲时间查课命令。"""

    async def handle(self, args: list[str]) -> str:
        free_slots = None
        course_name = None

        if args:
            import re
            # 如果第一个参数是时间格式，将全部参数拼接后解析
            if re.match(r"\d\(", args[0]):
                time_text = " ".join(args)
                free_slots = self._parse_free_slots(time_text)
                if free_slots is None:
                    return (
                        "❌ 时间格式错误\n"
                        '正确格式: /course_fit 1(1,2,3,4,5) 3(1,2,3,4,5)\n'
                        "  不加参数自动根据已选课表计算空闲时间"
                    )
            else:
                course_name = " ".join(args)

        if _bot:
            asyncio.create_task(self._do_fit(free_slots, course_name))

        if course_name:
            return f"⏳ 正在查询 {course_name} 的教学班详情..."
        elif free_slots:
            desc = " ".join(f"周{w}({','.join(map(str, sorted(p)))})" for w, p in sorted(free_slots.items()))
            return f"⏳ 正在搜索适合 {desc} 的可选课程，请稍候..."
        else:
            return "⏳ 正在根据已选课表计算空闲时间并搜索可选课程，请稍候..."

    @staticmethod
    def _parse_free_slots(text: str) -> dict[int, set[int]] | None:
        import re
        result = {}
        for m in re.finditer(r"(\d)\(([\d,]+)\)", text):
            w = int(m.group(1))
            if w < 1 or w > 7:
                return None
            periods = set()
            for p in m.group(2).split(","):
                p = p.strip()
                if not p.isdigit():
                    return None
                pi = int(p)
                if pi < 1 or pi > 13:
                    return None
                periods.add(pi)
            if w in result:
                result[w] |= periods
            else:
                result[w] = periods
        return result if result else None

    async def _do_fit(self, free_slots, course_name=None):
        if not _bot:
            return
        try:
            service = _get_service()
            results = await service.search_fit_lessons(free_slots)

            desc = "自动计算空闲时间"
            if free_slots:
                desc = " ".join(f"周{w}({','.join(map(str, sorted(p)))})" for w, p in sorted(free_slots.items()))

            from .card_builder import build_fit_card, build_fit_detail_card

            if course_name:
                # 搜索匹配课程名，然后按空闲时间过滤
                all_matched = await service.search_lessons(keyword=course_name)
                if not all_matched:
                    await _bot.send_text(f"❌ 未找到名为 **{course_name}** 的可选课程")
                    return

                # 如果未指定时间，从已选课程计算空闲时间
                if free_slots is None:
                    free_slots = await service.compute_free_slots()

                # 按空闲时间过滤
                matched = [
                    c for c in all_matched
                    if service._schedule_fits_slots(c.schedule, free_slots)
                ]
                if not matched:
                    await _bot.send_text(
                        f"❌ **{course_name}** 的可用教学班均与你的课表冲突"
                    )
                    return

                groups = {}
                for c in matched:
                    groups.setdefault(c.name, []).append(c)

                for name, lessons in sorted(groups.items()):
                    intro_data = await service.fetch_course_intro(lessons[0].lesson_id)
                    intro = intro_data.get("intro", "")
                    _style = intro_data.get("score_mark_style", "")
                    if _style:
                        intro += "\n\n📊 评分方式：" + _style

                    # 获取评课社区评分
                    ratings = await _fetch_ratings_for_courses(lessons, service)
                    page_size = 20
                    total = len(lessons)
                    pages = (total + page_size - 1) // page_size
                    for p in range(pages):
                        start = p * page_size
                        end = start + page_size
                        card = build_fit_detail_card(
                            lessons[start:end], name, intro, desc,
                            page=p + 1, total_pages=pages,
                            ratings=ratings,
                        )
                        await _bot.send_card(card)
                return

            group_dict = {}
            for c in results:
                group_dict.setdefault(c.name, []).append(c)
            sorted_names = sorted(group_dict.keys())
            all_groups = [(name, group_dict[name]) for name in sorted_names]

            # 批量并发获取课程简介（共享一个EAMS会话，避免重复登录）
            logger.info(f"正在获取 {len(all_groups)} 门课的简介...")
            intros = {}

            # 创建共享EAMS会话
            eams = await _auth.create_eams()
            await eams.__aenter__()
            try:
                async def _fetch_intro(name, lessons):
                    try:
                        _intro_data = await service.fetch_course_intro(
                            lessons[0].lesson_id, eams_client=eams,
                        )
                        intro_text = _intro_data.get("intro", "")
                        _style = _intro_data.get("score_mark_style", "")
                        if _style:
                            intro_text += "\n\n📊 评分方式：" + _style


                        if intro_text:
                            intros[name] = intro_text
                    except Exception:
                        pass

                await asyncio.gather(*[
                    _fetch_intro(name, lessons) for name, lessons in all_groups
                ])
            finally:
                await eams.__aexit__(None, None, None)

            page_size = 15
            total = len(all_groups)
            pages = (total + page_size - 1) // page_size
            for p in range(pages):
                start = p * page_size
                end = start + page_size
                card = build_fit_card(
                    all_groups[start:end], desc,
                    page=p + 1, total_pages=pages,
                    intros=intros,
                )
                await _bot.send_card(card)

        except Exception as e:
            logger.error(f"空闲查课失败: {e}", exc_info=True)
            await _bot.send_text(f"❌ 空闲查课失败: {str(e)[:200]}")

    def get_usage(self) -> str:
        return (
            "/course_fit [时间]  - 根据空闲时间推荐可选课程\n"
            "  不加参数：自动根据已选课表计算空闲时间\n"
            '  示例: /course_fit                     ← 自动推荐\n'
            '  示例: /course_fit 1(1,2,3,4,5)        ← 周一1-5节有空\n'
            '  示例: /course_fit 大学英语交流         ← 查看该课教学班详情'
        )

# ── 模块注册 ──────────────────────────────────

def register(ctx: AppContext) -> None:
    _init_from_ctx(ctx)

    # 注册卡片交互处理器
    for action in ["lottery_confirm", "enroll_lesson", "drop_lesson", "course_fit_quick"]:
        ctx.register_card_handler(action, get_card_action_handler())

    registry = ctx.registry
    registry.register("course_report", CourseReportHandler(), module_name="选课辅助")
    registry.register(
        "course_list",
        CourseListHandler(lambda: _auth, Path(__file__).resolve().parents[2]),
        module_name="选课辅助",
    )
    registry.register("course_vacancy", CourseVacancyHandler(), module_name="选课辅助")
    registry.register("course_lottery", CourseLotteryHandler(), module_name="选课辅助")
    registry.register("course_enroll", CourseEnrollHandler(), module_name="选课辅助")
    registry.register("course_drop", CourseDropHandler(), module_name="选课辅助")
    registry.register("course_search", CourseSearchHandler(), module_name="选课辅助")
    registry.register("course_fit", CourseFitHandler(), module_name="选课辅助")

    # 自动启动空位监控（根据配置）
    from src.config.settings import get_settings
    cfg = get_settings()
    if cfg.course_assist.vacancy_on_start and _auth:
        health.spawn("引导·选课空位监控", _auto_start_vacancy())

    def _course_status() -> str | None:
        parts = []
        for label, sched in (
            ("人数报告", _report_scheduler),
            ("空位监控", _vacancy_scheduler),
            ("定时抢课", _lottery_scheduler),
        ):
            if sched is None:
                continue
            try:
                parts.append(f"{label}：{sched.get_status()}")
            except Exception as e:  # noqa: BLE001 — 单个调度器异常不影响其它
                parts.append(f"{label}：状态获取失败({e})")
        return "\n".join(parts) or None

    health.register_provider("选课辅助", _course_status)

    logger.info("选课辅助模块已注册")


async def _auto_start_vacancy():
    """根据配置自动启动空位监控。"""
    try:
        await asyncio.sleep(3)  # 等 bot 就绪
        if not _bot:
            logger.warning("bot 未就绪，空位监控自动启动中止")
            return

        courses = get_vacancy_courses()
        scheduler = _get_or_create_vacancy_scheduler()
        msg = scheduler.start()
        if _bot:
            await _bot.send_text(msg)
        logger.info(f"空位监控已自动启动（配置 vacancy_on_start=true，{len(courses)} 门课）")
    except Exception as e:
        logger.error(f"自动启动空位监控失败: {e}", exc_info=True)

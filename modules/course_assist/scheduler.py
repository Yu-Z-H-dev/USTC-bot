"""
选课辅助后台调度器 — 人数报告、空位监控、抽签链。

调度器使用纯 asyncio 实现（参考 GradeMonitorScheduler 模式），不依赖 APScheduler。
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Coroutine

from src.health import health

logger = logging.getLogger("module.course_assist.scheduler")

# ── 配置文件路径 ─────────────────────────────

CONFIG_DIR = Path(__file__).resolve().parent.parent.parent / "config" / "course_assist"
CONFIG_FILE = CONFIG_DIR / "course_assist.json"

# ── 默认时间间隔 ─────────────────────────────

DEFAULT_REPORT_INTERVAL_HOURS = 0.5
DEFAULT_VACANCY_INTERVAL_SECONDS = 1
LOTTERY_POLL_INTERVAL_SECONDS = 1
LOTTERY_POLL_MAX_DURATION_MINUTES = 30
LOTTERY_PRE_CHECK_MINUTES = 5  # 抽签前 5 分钟做基准快照


# ── 配置文件管理 ─────────────────────────────

def _load_config() -> dict:
    """加载 course_assist.json 配置。"""
    if not CONFIG_FILE.exists():
        return {"vacancy_courses": [], "lottery_chain": []}
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"vacancy_courses": [], "lottery_chain": []}


def _save_config(data: dict) -> None:
    """保存 course_assist.json 配置。"""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def get_vacancy_courses() -> list[str]:
    """获取监控的空位课程代码列表。"""
    cfg = _load_config()
    raw = cfg.get("vacancy_courses", [])
    if isinstance(raw, dict):
        return list(raw.keys())
    return raw  # 旧格式兼容 list[str]


def get_vacancy_courses_with_names() -> list[tuple[str, str]]:
    """获取监控课程代码 + 名称列表。"""
    cfg = _load_config()
    raw = cfg.get("vacancy_courses", [])
    if isinstance(raw, dict):
        return list(raw.items())
    return [(c, "") for c in raw]


def set_vacancy_courses(courses: list[str]) -> None:
    """设置监控的空位课程代码列表（保留现有名称映射）。"""
    cfg = _load_config()
    old_raw = cfg.get("vacancy_courses", [])
    old_map = old_raw if isinstance(old_raw, dict) else {}
    cfg["vacancy_courses"] = {code: old_map.get(code, "") for code in courses}
    _save_config(cfg)


def update_vacancy_course_name(code: str, name: str) -> None:
    """更新某门课程的名称。"""
    cfg = _load_config()
    raw = cfg.get("vacancy_courses", [])
    course_map = raw if isinstance(raw, dict) else {c: "" for c in raw}
    if code in course_map:
        course_map[code] = name
        cfg["vacancy_courses"] = course_map
        _save_config(cfg)


def get_lottery_chain() -> dict | None:
    """获取已配置的抽签链。"""
    cfg = _load_config()
    chains = cfg.get("lottery_chain", [])
    return chains[0] if chains else None


def save_lottery_chain(lottery_time: str, course_codes: list[str]) -> None:
    """保存抽签链配置。"""
    cfg = _load_config()
    cfg["lottery_chain"] = [{
        "time": lottery_time,
        "courses": course_codes,
        "active": True,
    }]
    _save_config(cfg)


def clear_lottery_chain() -> None:
    """清除抽签链配置（完成后调用）。"""
    cfg = _load_config()
    cfg["lottery_chain"] = []
    _save_config(cfg)


# ─────────────────────────────────────────────
# Feature 1: 选课人数定期报告调度器
# ─────────────────────────────────────────────

class CourseReportScheduler:
    """选课人数定期报告调度器，每 N 小时执行一次检测。"""

    def __init__(
        self,
        check_fn: Callable[[], Coroutine[Any, Any, str | None]],
    ):
        self._check_fn = check_fn
        self._task: asyncio.Task | None = None
        self._interval_hours: float = DEFAULT_REPORT_INTERVAL_HOURS
        self._run_count: int = 0
        self._last_run_time: datetime | None = None
        self._last_message: str = ""

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def interval_hours(self) -> float:
        return self._interval_hours

    def start(self, interval_hours: float = DEFAULT_REPORT_INTERVAL_HOURS) -> str:
        if self.is_running:
            self._task.cancel()
            self._task = None

        self._interval_hours = max(0.5, interval_hours)
        self._run_count = 0
        self._task = health.spawn("选课人数报告", self._run_loop())
        logger.info(f"选课人数报告已启动: 间隔 {self._interval_hours} 小时")
        return (
            f"📊 选课人数报告已启动\n"
            f"间隔: 每 {self._interval_hours} 小时报告一次\n"
            f"立即执行首次检测..."
        )

    def stop(self) -> str:
        if not self.is_running:
            return "📊 选课人数报告未在运行"

        self._task.cancel()
        self._task = None
        return (
            f"📊 选课人数报告已停止\n"
            f"共检测: {self._run_count} 次"
        )

    def get_status(self) -> str:
        if not self.is_running:
            return "📊 选课人数报告: 未启动"

        lines = ["📊 选课人数报告: 运行中"]
        lines.append(f"  检测间隔: 每 {self._interval_hours} 小时")
        lines.append(f"  已检测: {self._run_count} 次")
        if self._last_run_time:
            lines.append(f"  上次检测: {self._last_run_time:%H:%M}")
        return "\n".join(lines)

    async def _run_loop(self) -> None:
        await self._run_check()
        while True:
            await asyncio.sleep(self._interval_hours * 3600)
            await self._run_check()

    async def _run_check(self) -> None:
        self._run_count += 1
        logger.info(f"第 {self._run_count} 次选课人数检测开始...")
        try:
            message = await self._check_fn()
            self._last_run_time = datetime.now()
            if message:
                self._last_message = "✅ 已发送报告"
                logger.info(f"第 {self._run_count} 次检测: 已发送报告")
            else:
                self._last_message = "✅ 无数据（当前无已选课程或无选课轮次）"
                logger.info(f"第 {self._run_count} 次检测: 无数据")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._last_message = f"❌ 检测失败: {str(e)[:50]}"
            logger.error(f"第 {self._run_count} 次检测异常: {e}")


# ─────────────────────────────────────────────
# Feature 2: 空位监控调度器
# ─────────────────────────────────────────────

class VacancyScheduler:
    """空位监控调度器，每 N 秒检测一次指定课程是否有空位。"""

    def __init__(
        self,
        check_fn: Callable[[], Coroutine[Any, Any, list[dict]]],
    ):
        self._check_fn = check_fn
        self._task: asyncio.Task | None = None
        self._interval_seconds: int = DEFAULT_VACANCY_INTERVAL_SECONDS
        self._run_count: int = 0
        self._notified_codes: set[str] = set()  # 已通知过的课程，避免重复提醒
        self._last_run_time: datetime | None = None
        self._last_message: str = ""

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self, interval_seconds: int = DEFAULT_VACANCY_INTERVAL_SECONDS) -> str:
        if self.is_running:
            self._task.cancel()
            self._task = None

        self._interval_seconds = max(1, interval_seconds)
        self._run_count = 0
        self._notified_codes.clear()
        courses = get_vacancy_courses()
        self._task = health.spawn("选课空位监控", self._run_loop())
        logger.info(f"空位监控已启动: {len(courses)} 门课, 间隔 {self._interval_seconds}s")
        return (
            f"🎯 空位监控已启动\n"
            f"监控课程: {', '.join(courses) or '无'}\n"
            f"间隔: 每 {self._interval_seconds} 秒检测一次\n"
            f"发现空位时自动发送通知"
        )

    def stop(self) -> str:
        if not self.is_running:
            return "🎯 空位监控未在运行"

        self._task.cancel()
        self._task = None
        notified = len(self._notified_codes)
        return (
            f"🎯 空位监控已停止\n"
            f"共检测: {self._run_count} 次\n"
            f"发现空位: {notified} 门课"
        )

    def get_status(self) -> str:
        courses = get_vacancy_courses()
        if not self.is_running:
            base = "🎯 空位监控: 未启动"
            if courses:
                base += f"\n  待监控课程: {', '.join(courses)}"
            return base

        lines = ["🎯 空位监控: 运行中"]
        lines.append(f"  监控课程: {', '.join(courses) or '无'}")
        lines.append(f"  检测间隔: {self._interval_seconds}s")
        lines.append(f"  已检测: {self._run_count} 次")
        lines.append(f"  已通知空位: {len(self._notified_codes)} 门")
        if self._last_run_time:
            lines.append(f"  上次检测: {self._last_run_time:%H:%M}")
        return "\n".join(lines)

    def _clear_notified(self) -> None:
        """清除已通知记录（课程有空位后移除，继续监控）。"""
        self._notified_codes.clear()

    async def _run_loop(self) -> None:
        while True:
            await self._run_check()
            await asyncio.sleep(self._interval_seconds)

    async def _run_check(self) -> None:
        self._run_count += 1
        try:
            vacancies = await self._check_fn()
            self._last_run_time = datetime.now()
            # 移除已无空位的课程，允许下次空位再现时重新通知
            current_codes = {v["code"] for v in vacancies} if vacancies else set()
            self._notified_codes &= current_codes
            if vacancies:
                new_vacancies = [
                    v for v in vacancies if v["code"] not in self._notified_codes
                ]
                if new_vacancies:
                    for v in new_vacancies:
                        self._notified_codes.add(v["code"])
                    self._last_message = f"✅ 发现 {len(new_vacancies)} 个空位"
                    logger.info(f"发现空位: {[v['code'] for v in new_vacancies]}")
                    # 通过外部 send_fn 发送通知
            else:
                self._last_message = "✅ 无空位"
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._last_message = f"❌ 检测失败: {str(e)[:50]}"
            logger.error(f"空位检测异常: {e}")


# ─────────────────────────────────────────────
# Feature 3: 抽签结果链调度器（一次性）
# ─────────────────────────────────────────────

class LotteryScheduler:
    """抽签结果链调度器，在指定时间执行抽签检测和链式处理。

    流程：
    1. 调度时：建立基准快照 pre_selected（课程代码 → pinned 状态）
    2. 抽签时间到：密集轮询 get_selected_with_counts()
    3. 检测到 pinned: False→True → 中签；课程消失 → 未中签
    """

    def __init__(
        self,
        chain_callback: Callable[
            [list[str], dict[str, bool], set[str]],
            Coroutine[Any, Any, list[dict]],
        ],
        send_notification: Callable[[dict], Coroutine[Any, Any, None]],
        refresh_snapshot_fn: Callable[[], Coroutine[Any, Any, dict[str, bool]]] | None = None,
    ):
        """
        :param chain_callback: 链式处理回调
            接收 (course_codes, pre_selected: dict[str,bool], post_selected_placeholder)
            通过 pre_selected 中 pinned: False→True 判定中签
        :param send_notification: 发送通知的回调，接收卡片 dict
        :param refresh_snapshot_fn: 可选，在抽签前 5 分钟刷新基准快照
        """
        self._chain_callback = chain_callback
        self._send_notification = send_notification
        self._refresh_snapshot_fn = refresh_snapshot_fn
        self._task: asyncio.Task | None = None
        self._lottery_time: str = ""
        self._course_codes: list[str] = []
        # code → pinned 状态的基准快照，用于检测 pinned: False→True（中签）
        self._pre_selected: dict[str, bool] = {}
        self._status_message: str = ""

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def schedule(
        self,
        lottery_time_str: str,
        course_codes: list[str],
    ) -> str:
        """调度抽签链处理。

        :param lottery_time_str: 抽签时间，格式 "2026-07-29 18:00"
        :param course_codes: 按优先级排序的课程代码列表
        """
        if self.is_running:
            self._task.cancel()
            self._task = None

        self._lottery_time = lottery_time_str
        self._course_codes = course_codes
        self._status_message = "已调度"
        self._task = health.spawn("定时抢课", self._wait_and_execute())

        return (
            f"🎯 抽签结果链已调度\n"
            f"抽签时间: {lottery_time_str}\n"
            f"课程链: {', '.join(course_codes)}\n"
            f"⏳ 到期自动执行..."
        )

    def cancel(self) -> str:
        if not self.is_running:
            return "🎯 抽签结果链未在运行"

        self._task.cancel()
        self._task = None
        self._status_message = "已取消"
        return "🎯 抽签结果链已取消"

    def get_status(self) -> str:
        if not self.is_running:
            return f"🎯 抽签结果链: 未运行 | {self._status_message}"

        return (
            f"🎯 抽签结果链: 等待中\n"
            f"  抽签时间: {self._lottery_time}\n"
            f"  课程链: {', '.join(self._course_codes)}"
        )

    async def _wait_and_execute(self) -> None:
        """等待到抽签时间，然后执行检测。"""
        try:
            lottery_dt = datetime.strptime(self._lottery_time, "%Y-%m-%d %H:%M")
            now = datetime.now()

            # 计算到抽签前 5 分钟的等待时间
            pre_check_dt = lottery_dt - timedelta(minutes=LOTTERY_PRE_CHECK_MINUTES)
            wait_pre = max(0, (pre_check_dt - now).total_seconds())

            if wait_pre > 0:
                logger.info(f"等待 {wait_pre:.0f}s 后建立基准快照...")
                self._status_message = f"等待中（{wait_pre:.0f}s 后建立快照）"
                await asyncio.sleep(wait_pre)

            # 建立基准快照（刷新到最新状态）
            self._status_message = "建立基准快照..."
            if self._refresh_snapshot_fn:
                try:
                    fresh_snapshot = await self._refresh_snapshot_fn()
                    if fresh_snapshot:
                        self._pre_selected = fresh_snapshot
                        logger.info(
                            f"基准快照已刷新: {len(self._pre_selected)} 门已选课程"
                            f"（其中 {sum(1 for p in self._pre_selected.values() if not p)} 门待抽签）"
                        )
                except Exception as e:
                    logger.warning(f"刷新基准快照失败，使用调度时的快照: {e}")
            logger.info(f"基准快照已就绪: {len(self._pre_selected)} 门已选课程")

            # 等待到抽签时间
            now = datetime.now()
            wait_lottery = max(0, (lottery_dt - now).total_seconds())
            if wait_lottery > 0:
                logger.info(f"等待 {wait_lottery:.0f}s 后开始密集轮询...")
                self._status_message = f"等待中（{wait_lottery:.0f}s 后轮询）"
                await asyncio.sleep(wait_lottery)

            # 密集轮询检测抽签结果
            self._status_message = "检测抽签结果中..."
            result = await self._poll_lottery_results()
            if result:
                # 发送结果卡片
                logger.info("抽签结果链处理完成")
                self._status_message = "已完成"
                clear_lottery_chain()
            else:
                logger.warning("抽签结果检测超时或无变化")
                self._status_message = "检测超时（30分钟内无变化）"

        except asyncio.CancelledError:
            logger.info("抽签结果链已取消")
            raise
        except Exception as e:
            self._status_message = f"执行失败: {str(e)[:50]}"
            logger.error(f"抽签结果链执行失败: {e}", exc_info=True)

    def set_pre_snapshot(self, selected_status: dict[str, bool]) -> None:
        """设置抽签前的基准快照（课程代码 → pinned 状态）。

        抽签后通过 pinned: False→True 判定中签。
        在使用 schedule() 前调用。
        """
        self._pre_selected = selected_status

    async def _poll_lottery_results(self) -> bool:
        """密集轮询检测抽签结果变化。

        每 10s 轮询一次，通过 pinned: False→True 判定中签。
        :return: True 如果检测到变化并处理完成
        """
        max_polls = int((LOTTERY_POLL_MAX_DURATION_MINUTES * 60) / LOTTERY_POLL_INTERVAL_SECONDS)

        for poll_count in range(max_polls):
            self._status_message = f"轮询中...（第 {poll_count + 1} 次）"

            if poll_count > 0:
                await asyncio.sleep(LOTTERY_POLL_INTERVAL_SECONDS)

            try:
                results = await self._chain_callback(
                    self._course_codes,
                    self._pre_selected,
                    set(),  # 占位，回调内部会自己查询最新状态
                )
            except Exception as e:
                logger.error(f"链式回调执行失败 (第{poll_count+1}次): {e}")
                continue

            if results and any(r.get("finalized") for r in results):
                return True

        return False

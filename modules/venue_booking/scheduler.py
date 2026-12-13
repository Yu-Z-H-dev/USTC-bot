"""
场馆后台调度器
=============
三个定时任务，启动后自动运行（不依赖用户命令启动）：

1. 邀请检测（5 分钟）     — 扫描订单中的"待同伴确认"，推送邀请卡片
2. 活动提醒（5 分钟）     — 扫描即将开始的订单，提前 30 分钟推送
3. 惩罚监控（每天 12:00） — 对比惩罚快照，有新增时推送通知

参考 GradeMonitorScheduler 模式（纯 asyncio，不依赖 APScheduler）。
"""

import asyncio
import json
import math
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Callable, Coroutine

from src.health import health
from src.utils.logger import get_logger

from .client_wrapper import VenueRefreshPaused

logger = get_logger("module.venue.scheduler")

# ── 配置文件路径 ─────────────────────────────

CONFIG_DIR = Path(__file__).resolve().parent.parent.parent / "config"
VENUE_CONFIG_FILE = CONFIG_DIR / "venue.json"
PENALTY_SNAPSHOT_FILE = CONFIG_DIR / "venue" / "venue_penalty_snapshot.json"

# ── 默认时间配置 ──────────────────────────────

INVITE_CHECK_INTERVAL_SECONDS = 60       # 1 分钟
REMINDER_CHECK_INTERVAL_SECONDS = 60     # 1 分钟
UPCOMING_REMINDER_MINUTES = 30            # 提前 30 分钟提醒
PENALTY_CHECK_HOUR = 12                   # 每天 12:00
PENALTY_CHECK_MINUTE = 0


# ── 场馆配置文件管理 ─────────────────────────

def _load_config() -> dict:
    """加载 venue.json 配置。"""
    if not VENUE_CONFIG_FILE.exists():
        return {
            "penalty_check_time": {"hour": 12, "minute": 0},
            "invite_interval_seconds": 300,
            "reminder_interval_seconds": 300,
            "upcoming_reminder_minutes": 30,
        }
    try:
        return json.loads(VENUE_CONFIG_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


# ── 惩罚快照管理 ─────────────────────────────

def _load_penalty_snapshot() -> dict | None:
    """加载上次惩罚快照。"""
    if not PENALTY_SNAPSHOT_FILE.exists():
        return None
    try:
        return json.loads(PENALTY_SNAPSHOT_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _save_penalty_snapshot(items: list[dict]) -> None:
    """保存惩罚快照。"""
    PENALTY_SNAPSHOT_FILE.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "count": len(items),
        "items": items,
        "updated_at": datetime.now().isoformat(),
    }
    PENALTY_SNAPSHOT_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _compute_item_key(item: dict) -> str:
    """计算惩罚记录的唯一标识（用于检测新增）。"""
    date = item.get("date", "")
    kind = item.get("kind_name", "")
    reason = item.get("reason", item.get("message", ""))
    return f"{date}|{kind}|{reason}"


# ── 通知跟踪（已提醒的订单不重复提醒）───────────

_notified_invite_orders: set[str] = set()     # 已推送过邀请通知的订单号
_notified_upcoming_orders: set[str] = set()   # 已推送过即将开始提醒的订单号


# ── 工具函数：解析订单时间 ────────────────────

def _parse_order_datetime(order: dict) -> datetime | None:
    """从订单的 book_date_short 和 book_time_short 解析出完整时间。

    book_date_short 格式如 "07月28日"
    book_time_short 格式如 "22:00-22:30"
    返回开场的 datetime 对象，解析失败返回 None。
    """
    date_str = order.get("book_date_short", "")
    time_str = order.get("book_time_short", "")
    if not date_str or not time_str:
        return None

    # 解析 "07月28日" → month=7, day=28
    try:
        month = int(date_str[:2])
        day = int(date_str[3:5])
    except (ValueError, IndexError):
        return None

    # 解析 "22:00-22:30" → hour=22, minute=0
    start_time = time_str.split("-")[0].strip()
    try:
        hour = int(start_time[:2])
        minute = int(start_time[3:5])
    except (ValueError, IndexError):
        return None

    now = datetime.now()
    try:
        result = now.replace(month=month, day=day, hour=hour, minute=minute, second=0, microsecond=0)
    except ValueError:
        # 非法日期（如 2 月 30 日）
        return None

    # 场馆预约只能提前 1 天或当天预约，如果用当前年份算出来比现在早超过 1 天，
    # 说明是跨年活动（12 月预约次年 1 月），年份应加 1
    if (result - now).total_seconds() < -86400:
        try:
            result = result.replace(year=now.year + 1)
        except ValueError:
            return None

    return result


# ── 调度器主类 ────────────────────────────────

class VenueScheduler:
    """场馆后台调度器，自动管理三个定时任务。

    在 set_bot() 时自动启动，不需要用户手动开启。
    """

    def __init__(self):
        self._invite_task: asyncio.Task | None = None
        self._reminder_task: asyncio.Task | None = None
        self._penalty_task: asyncio.Task | None = None
        self._bot: Any = None
        self._orders_fn: Callable[[], Coroutine[Any, Any, dict]] | None = None
        self._partner_orders_fn: Callable[[], Coroutine[Any, Any, dict]] | None = None
        self._overflow_fn: Callable[[], Coroutine[Any, Any, dict]] | None = None
        self._started = False

    def set_callbacks(
        self,
        bot: Any,
        orders_fn: Callable[[], Coroutine[Any, Any, dict]],
        overflow_fn: Callable[[], Coroutine[Any, Any, dict]],
        partner_orders_fn: Callable[[], Coroutine[Any, Any, dict]] | None = None,
    ) -> None:
        """设置 bot 引用和数据获取函数，然后启动所有调度器。

        :param bot: BotClient 实例，用于发送卡片
        :param orders_fn: 返回 my_orders() 结果的 async 函数
        :param overflow_fn: 返回 overflow() 结果的 async 函数
        :param partner_orders_fn: 返回 my_partner_orders() 结果的 async 函数
        """
        self._bot = bot
        self._orders_fn = orders_fn
        self._overflow_fn = overflow_fn
        self._partner_orders_fn = partner_orders_fn

        if not self._started:
            self._start_all()
            self._started = True

    def _start_all(self) -> None:
        """启动所有定时任务。"""
        if self._invite_task is None:
            self._invite_task = health.spawn("场馆邀请检测", self._invite_check_loop())
            logger.info("场馆邀请检测调度器已启动（间隔 5 分钟）")

        if self._reminder_task is None:
            self._reminder_task = health.spawn("场馆活动提醒", self._reminder_loop())
            logger.info("场馆活动提醒调度器已启动（间隔 5 分钟）")

        if self._penalty_task is None:
            self._penalty_task = health.spawn("场馆惩罚监控", self._penalty_check_loop())
            logger.info("场馆惩罚监控调度器已启动（每天 12:00）")

    # ── 1. 邀请检测（每 5 分钟） ────────────────

    async def _invite_check_loop(self) -> None:
        """邀请检测主循环：每 5 分钟扫描订单中的"待同伴确认"状态。"""
        if not self._partner_orders_fn:
            logger.warning("邀请检测未启动：partner_orders_fn 未设置")
            return

        while True:
            try:
                await self._check_invites()
            except asyncio.CancelledError:
                raise
            except VenueRefreshPaused as e:
                logger.info(f"邀请检测暂停：{e}")
            except Exception as e:
                logger.error(f"邀请检测异常: {e}")

            await asyncio.sleep(INVITE_CHECK_INTERVAL_SECONDS)

    async def _check_invites(self) -> None:
        """检查是否有新的邀请。

        查询 partner=1 的订单并额外校验 is_invite 字段，
        确保只推送"别人邀请我"的，不推送"我发起的待同伴确认"。
        """
        if not self._partner_orders_fn:
            return

        try:
            result = await self._partner_orders_fn()
        except VenueRefreshPaused as e:
            logger.info(f"邀请查询暂停：{e}")
            return
        except Exception as e:
            logger.error(f"邀请查询失败: {e}")
            return

        data = result.get("data", {}) if result.get("code") == 0 else None
        if not data:
            return

        orders = data.get("list", [])
        for order in orders:
            flag = order.get("order_flag_str", "")
            order_no = order.get("order_no", "")
            # 必须 is_invite=True（别人邀请我），跳过自己发起但有同伴的订单
            is_invite = order.get("is_invite", False)

            if flag == "待同伴确认" and is_invite and order_no and order_no not in _notified_invite_orders:
                _notified_invite_orders.add(order_no)
                logger.info(f"检测到好友邀请: 订单 {order_no}")

                if self._bot:
                    from .card_builder import build_invite_notification_card
                    card = build_invite_notification_card(order)
                    await self._bot.send_card(card)

    # ── 2. 活动提醒（每 5 分钟） ────────────────

    async def _reminder_loop(self) -> None:
        """活动提醒主循环：每 5 分钟检查即将开始的订单。"""
        if not self._orders_fn:
            logger.warning("活动提醒未启动：orders_fn 未设置")
            return

        while True:
            try:
                await self._check_upcoming()
            except asyncio.CancelledError:
                raise
            except VenueRefreshPaused as e:
                logger.info(f"活动提醒检测暂停：{e}")
            except Exception as e:
                logger.error(f"活动提醒检测异常: {e}")

            await asyncio.sleep(REMINDER_CHECK_INTERVAL_SECONDS)

    async def _check_upcoming(self) -> None:
        """检查即将开始的订单，提前 30 分钟推送提醒。"""
        result = await self._orders_fn()
        data = result.get("data", {}) if result.get("code") == 0 else None
        if not data:
            return

        orders = data.get("list", [])
        now = datetime.now()

        for order in orders:
            order_no = order.get("order_no", "")

            # 只提醒"预约成功"且被邀请的订单（自己发起的无需提醒）
            flag = order.get("order_flag_str", "")
            if flag != "预约成功":
                continue

            # 自己发起的订单（非邀请）不提醒
            if not order.get("is_invite", False):
                continue

            # 已提醒过的不重复提醒
            if order_no in _notified_upcoming_orders:
                continue

            start_dt = _parse_order_datetime(order)
            if start_dt is None:
                continue

            # 计算距离开始还有多少分钟
            diff_seconds = (start_dt - now).total_seconds()
            diff_minutes = diff_seconds / 60

            # 如果在 25~35 分钟之间（容差 ±5 分钟），推送提醒
            if UPCOMING_REMINDER_MINUTES - 5 <= diff_minutes <= UPCOMING_REMINDER_MINUTES + 5:
                _notified_upcoming_orders.add(order_no)
                logger.info(f"检测到即将开始的活动: {order_no}（{diff_minutes:.0f} 分钟后）")

                if self._bot:
                    from .card_builder import build_upcoming_reminder_card
                    card = build_upcoming_reminder_card(order)
                    await self._bot.send_card(card)

    # ── 3. 惩罚监控（每天 12:00） ────────────────

    async def _penalty_check_loop(self) -> None:
        """惩罚监控主循环：每天 12:00 检查一次。"""
        if not self._overflow_fn:
            logger.warning("惩罚监控未启动：overflow_fn 未设置")
            return

        # 启动后先执行第一次（建快照）
        try:
            await self._check_penalty()
        except Exception as e:
            logger.error(f"惩罚初始检测异常: {e}")

        while True:
            now = datetime.now()
            target = now.replace(hour=PENALTY_CHECK_HOUR, minute=PENALTY_CHECK_MINUTE, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)

            wait_seconds = (target - now).total_seconds()
            logger.debug(f"距离下次惩罚检查: {wait_seconds:.0f} 秒")
            await asyncio.sleep(wait_seconds)

            try:
                await self._check_penalty()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"惩罚检测异常: {e}")

    async def _check_penalty(self) -> None:
        """检查惩罚记录是否有新增。"""
        result = await self._overflow_fn()
        data = result.get("data", {}) if result.get("code") == 0 else None
        if not data:
            return

        items = data.get("list", [])
        old_snapshot = _load_penalty_snapshot()

        # 首次运行：建快照，不发通知
        if old_snapshot is None:
            _save_penalty_snapshot(items)
            logger.info(f"惩罚监控: 已建立初始快照（{len(items)} 条）")
            return

        old_items = old_snapshot.get("items", [])
        old_keys = {_compute_item_key(item) for item in old_items}
        new_keys = {_compute_item_key(item) for item in items}

        # 找出新增的
        added_keys = new_keys - old_keys
        if not added_keys:
            logger.debug("惩罚监控: 无新增记录")
            return

        added_items = [item for item in items if _compute_item_key(item) in added_keys]
        old_count = len(old_items)

        # 更新快照
        _save_penalty_snapshot(items)
        logger.info(f"惩罚监控: 新增 {len(added_items)} 条记录（原 {old_count} 条）")

        if self._bot:
            from .card_builder import build_penalty_change_card
            card = build_penalty_change_card(added_items, old_count)
            await self._bot.send_card(card)

    # ── 手动触发一次邀请/提醒检查 ────────────────

    async def trigger_invite_check(self) -> str:
        """手动触发一次邀请检测，返回结果摘要。"""
        if not self._orders_fn:
            return "❌ 邀请检测未配置"
        try:
            await self._check_invites()
            return f"✅ 邀请检测完成（已跟踪 {len(_notified_invite_orders)} 个订单）"
        except Exception as e:
            return f"❌ 邀请检测失败: {e}"

    async def trigger_penalty_check(self) -> str:
        """手动触发一次惩罚检测，返回结果摘要。"""
        if not self._overflow_fn:
            return "❌ 惩罚检测未配置"
        try:
            await self._check_penalty()
            snapshot = _load_penalty_snapshot()
            count = snapshot.get("count", 0) if snapshot else 0
            return f"✅ 惩罚检测完成（当前 {count} 条记录）"
        except Exception as e:
            return f"❌ 惩罚检测失败: {e}"


# ── 全局单例 ─────────────────────────────────

_venue_scheduler: VenueScheduler | None = None


def get_scheduler() -> VenueScheduler:
    """获取调度器单例。"""
    global _venue_scheduler
    if _venue_scheduler is None:
        _venue_scheduler = VenueScheduler()
    return _venue_scheduler

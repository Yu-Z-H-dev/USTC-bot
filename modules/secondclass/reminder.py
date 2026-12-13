"""第二课堂参加提醒 —— 开始前 N 分钟 + 结束时推送活动卡片。

设计（通用功能，release 保留、默认关闭，由 config secondclass.reminders.enabled 控制）：
  - 独立轻量 asyncio 循环，每 tick（默认 60s）读一次最新扫描快照；
  - 开始提醒：hold_time.start 距今 ∈ [0, advance_seconds + tick]（容差 1 tick，
    覆盖扫描间隔带来的快照延迟，也避免重复发）；
  - 签退提醒：hold_time.end + 3 分钟（允许 10 分钟补发窗口）时推送；
  - 提交作品提醒：参与形式 form=1 的已报名活动没有现场开始/签退，改为在
    hold_time.end（提交截止）的前一天 12:00 推送提交提醒；判定不依赖 tick
    窗口——过了提醒时刻而截止未到就补发，已过截止则不再提醒；
  - 去重状态持久化到 config/secondclass/reminder_state.json，进程重启不重发，
    过期条目自动清理；
  - 单用户模型：通过模块注入的 bot 发回飞书私聊。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta
from pathlib import Path

from pyustc.young import SecondClass  # noqa: F401 - 类型引用

from src.utils.logger import get_logger

logger = get_logger("module.secondclass.reminder")

TICK_SECONDS = 60

# 提交作品类提醒：窗口开启前 / 截止前各提前 12 小时
SUBMIT_ADVANCE = timedelta(hours=12)
STATE_PRUNE_DAYS = 3
# 签退提醒在活动结束后的固定偏移触发。签退有效窗口是「结束前 15 分钟 ~
# 结束后 45 分钟」，但提醒不必在结束瞬间就发；按用户要求放在结束后 3 分钟，
# 给现场收尾留一点时间，同时仍在签退有效期内。
SIGNOUT_REMINDER_DELAY = timedelta(minutes=3)
# 允许补发的窗口：原实现只有 1 个 tick（60s），一旦某次 tick 被扫描/重启
# 挤掉就永久错过；现在在 +3min 后 10 分钟内都算“刚到点”。
END_REMINDER_WINDOW_SECONDS = 600

_bot = None
_project_root: Path | None = None


def set_bot(bot) -> None:
    global _bot
    _bot = bot


def set_ctx(ctx) -> None:
    global _project_root
    if ctx is not None and ctx.project_root is not None:
        _project_root = Path(ctx.project_root)


# 去重桶：start=开始前，end=已结束（现场参与类），submit=提交截止（作品类）
STATE_KINDS = ("start", "end", "submit_start", "submit_end")


class ReminderState:
    """已提醒状态（JSON 持久化，重启不重发）。"""

    def __init__(self, state_path: Path, now_fn=None):
        self._path = state_path
        self._now_fn = now_fn or datetime.now
        self._data: dict = {kind: {} for kind in STATE_KINDS}
        self._load()

    def _load(self):
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = {
                    kind: dict(raw.get(kind) or {}) for kind in STATE_KINDS
                }
        except Exception:
            self._data = {kind: {} for kind in STATE_KINDS}

    def already_fired(self, activity_id: str, kind: str) -> bool:
        return activity_id in self._data.get(kind, {})

    def mark_fired(self, activity_id: str, kind: str) -> None:
        now = self._now_fn()
        self._data.setdefault(kind, {})[activity_id] = now.strftime("%Y-%m-%d %H:%M:%S")

    def prune(self, keep_activity_ids: set[str]) -> None:
        """清理：活动已不在已报名列表、且记录超过 STATE_PRUNE_DAYS 天的条目。"""
        cutoff = self._now_fn() - timedelta(days=STATE_PRUNE_DAYS)
        for kind in STATE_KINDS:
            bucket = self._data.get(kind, {})
            for aid in list(bucket):
                if aid in keep_activity_ids:
                    continue
                try:
                    fired = datetime.strptime(bucket[aid], "%Y-%m-%d %H:%M:%S")
                except (ValueError, TypeError):
                    del bucket[aid]
                    continue
                if fired < cutoff:
                    del bucket[aid]

    def save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        except Exception as e:
            logger.warning(f"写入提醒状态失败: {e}")


class ReminderScheduler:
    """二课开始/结束提醒调度器。"""

    def __init__(
        self,
        state_path: Path,
        latest_db_fn,
        now_fn=None,
        fresh_time_fn=None,
        recent_event_fn=None,
    ):
        self._state = ReminderState(state_path, now_fn=now_fn)
        self._latest_db_fn = latest_db_fn
        self._now_fn = now_fn or datetime.now
        # 签退守望提供的实时 hold_time（比快照新，最多 60 秒延迟）
        self._fresh_time_fn = fresh_time_fn
        # 守望者最近一次成功推送的时间（避免同一时刻重复发"已结束"）
        self._recent_event_fn = recent_event_fn
        self._task: asyncio.Task | None = None
        self._advance_minutes = 30

    # ── 生命周期 ──

    def start(self, advance_minutes: int = 30, tick_seconds: int = TICK_SECONDS) -> str:
        self._advance_minutes = int(advance_minutes or 30)
        if self._task and not self._task.done():
            return "二课参加提醒已在运行"
        self._task = asyncio.create_task(self._loop(tick_seconds))
        logger.info(
            f"二课参加提醒已启动：提前 {self._advance_minutes} 分钟提醒开始，"
            f"结束后 {int(SIGNOUT_REMINDER_DELAY.total_seconds() // 60)} 分钟签退提醒（每 {tick_seconds}s 检查）"
        )
        return f"二课参加提醒已启动（提前 {self._advance_minutes} 分钟）"

    def stop(self) -> str:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None
        return "二课参加提醒已停用"

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _loop(self, tick_seconds: int) -> None:
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"二课提醒检查异常: {e}")
            await asyncio.sleep(tick_seconds)

    # ── 单次检查 ──

    async def check_once(self) -> None:
        now = self._now_fn()
        db_path = self._latest_db_fn()
        if db_path is None or not Path(db_path).exists():
            return

        from .db import ActivityRepository
        activities = await ActivityRepository().list_enrolled(db_path)
        if not activities:
            return

        self._state.prune({a.id for a in activities})
        fired = await self._check_activities(activities, now)
        if fired:
            self._state.save()

    async def _check_activities(self, activities, now: datetime) -> bool:
        advance_seconds = self._advance_minutes * 60
        tick_seconds = TICK_SECONDS
        fired_any = False

        for act in activities:
            if act.is_series:
                continue  # 系列活动以子活动为准，不入提醒
            if str(act.data.get("form", "")) == "1":
                # 作品提交类无需现场签到签退：不发开始/结束提醒，
                # 改为发「提交截止」提醒（截止前一天 12:00）
                if await self._check_submit_deadline(act, now):
                    fired_any = True
                continue
            try:
                ht = act.hold_time
            except Exception:
                continue
            if ht is None or ht.start is None:
                continue

            # 优先用守望者刚拉到的实时时间：快照里的 hold_time 可能还是上一次
            # 全量扫描时的值，而组织方随时可能改时间/提前结束。
            start_at, end_at = ht.start, ht.end
            if self._fresh_time_fn is not None:
                try:
                    fresh = self._fresh_time_fn(act.id)
                except Exception:
                    fresh = None
                if fresh:
                    start_at, end_at = fresh

            start_fire = 0 <= (start_at - now).total_seconds() <= advance_seconds + tick_seconds
            signout_reminder_at = (
                end_at + SIGNOUT_REMINDER_DELAY if end_at is not None else None
            )
            end_reached = (
                signout_reminder_at is not None
                and 0 <= (now - signout_reminder_at).total_seconds() <= END_REMINDER_WINDOW_SECONDS
            )

            # 守望者刚推过"窗口关闭/时间变更"，这里不再补一条重复的"已结束"
            watched_recently = False
            if self._recent_event_fn is not None and end_at is not None:
                try:
                    last = self._recent_event_fn(act.id)
                    # 只看结束后的事件（窗口关闭/时间变更）；结束前的
                    # 「还剩 10 分钟」等窗口预警不应吞掉结束后 3 分钟的签退提醒。
                    watched_recently = bool(
                        last
                        and last >= end_at
                        and (now - last).total_seconds() < 900
                    )
                except Exception:
                    watched_recently = False

            if start_fire and not self._state.already_fired(act.id, "start"):
                self._state.mark_fired(act.id, "start")
                await self._send_reminder(act, "start", now)
                fired_any = True

            if (
                end_reached
                and not watched_recently
                and not self._state.already_fired(act.id, "end")
            ):
                self._state.mark_fired(act.id, "end")
                await self._send_reminder(act, "end", now)
                fired_any = True

        return fired_any

    # ── 作品提交截止提醒 ──

    async def _check_submit_deadline(self, act, now: datetime) -> bool:
        """作品提交类：窗口开启前 12h、截止前 12h 各提醒一次（规格 §8）。

        不按 tick 窗口判定：过了提醒时刻而目标未到就补发（重启/卡顿错过仍能送达），
        已经过去则不再提醒。
        """
        try:
            ht = act.hold_time
        except Exception:
            return False
        if ht is None or ht.end is None:
            return False
        start = ht.start or ht.end
        fired = False

        if start - SUBMIT_ADVANCE <= now < start and not self._state.already_fired(
            act.id, "submit_start"
        ):
            self._state.mark_fired(act.id, "submit_start")
            await self._send_submit_reminder(act, start, now, kind="start")
            fired = True

        if ht.end - SUBMIT_ADVANCE <= now < ht.end and not self._state.already_fired(
            act.id, "submit_end"
        ):
            self._state.mark_fired(act.id, "submit_end")
            await self._send_submit_reminder(act, ht.end, now, kind="end")
            fired = True

        return fired

    async def _send_submit_reminder(
        self, act, target: datetime, now: datetime, kind: str = "end"
    ) -> None:
        state_key = "submit_start" if kind == "start" else "submit_end"
        if not _bot:
            logger.warning(f"作品提交提醒跳过（bot 未就绪）: {act.name}")
            # 未送达不落去重，下次 tick 重试
            self._state._data.get(state_key, {}).pop(act.id, None)
            return

        from .view import get_display_time

        if kind == "start":
            text = (
                f"📤 作品提交即将开启：「{act.name}」提交窗口将于 "
                f"{target.strftime('%m月%d日 %H:%M')} 开启（约 12 小时后），"
                f"请提前准备作品～\n\n时间：{get_display_time(act, 'hold_time')}"
            )
        else:
            left_hours = (target - now).total_seconds() / 3600
            left_text = f"还有约 {int(left_hours)} 小时" if left_hours >= 1 else "还有不到 1 小时"
            text = (
                f"⏰ 作品提交即将截止：「{act.name}」将于 "
                f"{target.strftime('%m月%d日 %H:%M')} 截止（{left_text}），"
                f"请记得提交作品～\n\n时间：{get_display_time(act, 'hold_time')}"
            )

        from .card_builder import (
            ActivityCardBuilder,
            ActivityListRequest,
            CardButtonConfig,
            CardDisplayConfig,
        )

        button_cfg = CardButtonConfig(
            show_attitude=False,
            show_join=False,
            show_cancel=True,
            show_children=False,
        )
        try:
            request = ActivityListRequest(
                activities=[act],
                title="📝 作品提交截止提醒",
                button_config=button_cfg,
            )
            cards = ActivityCardBuilder().build_cards(request, CardDisplayConfig())
            card = cards[0] if cards else None
            if card is None:
                raise RuntimeError("卡片构建结果为空")
            await _bot.send_text(text)
            await _bot.send_card(card)
            logger.info(f"作品提交提醒已发送: {act.name} ({kind} {target})")
        except Exception as e:
            logger.error(f"作品提交提醒发送失败: {act.name} ({e})")
            # 未送达不落去重，下个 tick 重试
            self._state._data.get(state_key, {}).pop(act.id, None)

    async def _send_reminder(self, act, kind: str, now: datetime) -> None:
        if not _bot:
            logger.warning(f"二课提醒跳过（bot 未就绪）: {act.name}")
            # 未送达不落去重，下次 tick 重试
            self._state._data.get(kind, {}).pop(act.id, None)
            return

        # 卡片/正文里的时间也要用实时值：否则会出现"21:11 触发通知、
        # 正文却写 22:00"的自相矛盾（快照行可能还没被守望者回写）。
        if self._fresh_time_fn is not None:
            try:
                fresh = self._fresh_time_fn(act.id)
            except Exception:
                fresh = None
            if fresh:
                act.data["st"] = fresh[0].strftime("%Y-%m-%d %H:%M:%S")
                act.data["et"] = fresh[1].strftime("%Y-%m-%d %H:%M:%S")

        from .view import get_display_time, get_place_info

        button_cfg = self._card_buttons()
        if kind == "start":
            text = (
                f"⏰ 二课「{act.name}」将于 {self._advance_minutes} 分钟后开始，"
                f"别忘记参加～\n\n时间：{get_display_time(act, 'hold_time')}\n"
                f"地点：{get_place_info(act)}"
            )
            title = "⏰ 二课即将开始"
        else:
            try:
                end_dt = act.hold_time.end
                elapsed = max(1, int((now - end_dt).total_seconds() // 60))
            except Exception:
                elapsed = 3
            text = (
                f"🔔 二课「{act.name}」已结束约 {elapsed} 分钟，"
                f"如项目需要签退，请及时签退～\n\n"
                f"签退有效期：活动结束前 15 分钟至结束后 45 分钟\n"
                f"时间：{get_display_time(act, 'hold_time')}"
            )
            title = "🔔 二课已结束"

        from .card_builder import ActivityCardBuilder, ActivityListRequest, CardDisplayConfig
        # 卡片构建也放进 try：否则构建阶段抛错会跳过下面的撤销逻辑，
        # 而 mark_fired 已在调用方执行 → 提醒被永久标记为已发却从未送达。
        try:
            request = ActivityListRequest(
                activities=[act],
                title=title,
                button_config=button_cfg,
            )
            cards = ActivityCardBuilder().build_cards(request, CardDisplayConfig())
            card = cards[0] if cards else None
            if card is None:
                raise RuntimeError("卡片构建结果为空")
            await _bot.send_text(text)
            await _bot.send_card(card)
            logger.info(f"二课提醒已发送: {act.name} ({kind})")
        except Exception as e:
            logger.error(f"二课提醒发送失败: {act.name} ({e})")
            # 未送达不落去重，下个 tick 重试
            self._state._data.get(kind, {}).pop(act.id, None)

    @staticmethod
    def _card_buttons():
        from .card_builder import CardButtonConfig

        return CardButtonConfig(
            show_attitude=False,
            show_join=False,
            show_cancel=True,
            show_children=False,
        )

"""感兴趣活动空位监测 — 独立 5 分钟轮询。

对用户标记为「感兴趣」且**未报名**的活动，每 N 分钟逐个查询当前报名状态：
  - 报名人数从满→未满（有人退选/名额增加）→ 推送空位提醒。
  - 感兴趣的系列活动发布新子活动 → 推送新活动提醒。

使用 young 平台单活动查询接口 ``/item/scItem/queryById``，每个活动一个请求，
不依赖全量扫描。精度 = 轮询间隔（默认 5 分钟）。
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

from pyustc.young import SecondClass

from src.utils.logger import get_logger

if TYPE_CHECKING:
    from src.auth import AuthService
    from .preferences import UserPreferenceManager

logger = get_logger("module.secondclass.vacancy")

# 默认轮询间隔（秒）
_DEFAULT_INTERVAL = 300  # 5 分钟


class VacancyMonitor:
    """感兴趣活动空位 + 系列新子活动监测。"""

    def __init__(
        self,
        auth: "AuthService",
        preference_manager: "UserPreferenceManager",
        bot=None,
        interval_seconds: int = _DEFAULT_INTERVAL,
    ):
        self._auth = auth
        self._pm = preference_manager
        self._bot = bot
        self._interval = max(60, interval_seconds)
        self._task: asyncio.Task | None = None
        self._running = False
        # 内存状态：activity_id → (apply_num, apply_limit)
        self._last_apply: dict[str, tuple[int, int]] = {}
        # 系列已知子活动：series_id → set[child_id]
        self._known_children: dict[str, set[str]] = {}
        # 上一轮记录过的「不在快照里的感兴趣活动」集合，用于同一情况只告警一次
        self._warned_missing: set[str] = set()

    def set_bot(self, bot) -> None:
        self._bot = bot

    def start(self) -> str:
        if self._running:
            return "空位监测已在运行中"
        self._running = True
        self._task = asyncio.create_task(self._run())
        logger.info(f"感兴趣活动空位监测已启动: 间隔 {self._interval}s")
        return f"✅ 空位监测已启动（间隔 {self._interval // 60} 分钟）"

    def stop(self) -> str:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None
        self._last_apply.clear()
        self._known_children.clear()
        self._warned_missing.clear()
        return "✅ 空位监测已停止"

    @property
    def is_running(self) -> bool:
        return self._running

    async def _run(self) -> None:
        while self._running:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"空位监测轮询异常: {e}", exc_info=True)
            await asyncio.sleep(self._interval)

    async def _poll_once(self) -> None:
        """单次轮询：查所有感兴趣且未报名的活动。"""
        await self._pm.initialize()
        interested_ids = await self._pm.get_all_interested_ids()

        # 清理已不在「感兴趣」集合中的记忆。此前只在 stop() 清理，
        # 状态只增不减；且系列活动的 _known_children 会残留，
        # 导致「移除兴趣 → 再次标记」时把期间新增的子活动全部当成新活动刷屏。
        self._last_apply = {k: v for k, v in self._last_apply.items() if k in interested_ids}
        self._known_children = {k: v for k, v in self._known_children.items() if k in interested_ids}

        # 没有任何「感兴趣」活动 → 本就没有可监测对象，静默返回。
        # 这是正常状态而非异常，不能告警（否则未配置偏好时会一直刷日志）。
        if not interested_ids:
            self._warned_missing.clear()
            return

        # 从快照读出感兴趣活动的 applied 状态和是否系列，筛出需要监测的
        monitor_targets, found_ids = await self._get_monitor_targets(interested_ids)

        # 感兴趣活动查不到 → 监测实际空转。此前直接 return，日志里毫无痕迹，
        # 用户会以为在监测、其实一个活动都没查。这里显式告警（同一集合只报一次）。
        missing = interested_ids - found_ids
        if missing:
            self._warn_missing(missing)
        else:
            self._warned_missing.clear()

        if not monitor_targets:
            return

        ys = None
        try:
            ys = await self._auth.create_youth_service()
            for target in monitor_targets:
                try:
                    await self._check_activity(ys, target)
                except Exception as e:
                    logger.debug(f"查询活动 {target['id']} 失败: {e}")
        finally:
            if ys is not None:
                try:
                    await ys.__aexit__(None, None, None)
                except Exception:
                    pass

    async def _get_monitor_targets(self, interested_ids: set[str]) -> tuple[list[dict], set[str]]:
        """从快照表读出感兴趣活动的元信息，筛出需要监测的。

        返回 (targets, found_ids)：
        - targets: [{id, name, is_series}, ...]，非系列且已报名的不监测；
          系列活动无论报名与否都监测（检测新子活动）。
        - found_ids: 在快照中**确实找到**的感兴趣活动 id 集合。调用方用它区分
          「招到了但都无需监测」与「压根不在快照里（监测空转）」两种情况。
        """
        from .db import ActivityRepository
        from .__init__ import _get_latest_db

        latest_db = _get_latest_db()
        if latest_db is None or not latest_db.exists():
            return [], set()

        repo = ActivityRepository()
        activities = await repo.get_by_ids(latest_db, list(interested_ids))
        targets: list[dict] = []
        found_ids: set[str] = set()
        for a in activities:
            found_ids.add(a.id)
            if a.is_series:
                targets.append({"id": a.id, "name": a.name, "is_series": True})
            elif not a.applied:
                targets.append({"id": a.id, "name": a.name, "is_series": False})
        return targets, found_ids

    def _warn_missing(self, missing: set[str]) -> None:
        """感兴趣活动不在快照中时告警；同一集合只报一次，避免每轮刷屏。"""
        if missing == self._warned_missing:
            return
        self._warned_missing = set(missing)
        shown = ", ".join(sorted(missing)[:5])
        suffix = f" 等 {len(missing)} 个" if len(missing) > 5 else ""
        logger.warning(
            f"空位监测：{len(missing)} 个感兴趣活动不在最新快照中，本轮不会监测它们"
            f"（可能已结束被清理，或尚未进入快照）: {shown}{suffix}。"
            f"如已结束，建议在 /sc valid 中取消标记以免长期空转。"
        )

    async def _check_activity(self, ys, target: dict) -> None:
        """查单个活动的空位或新子活动。"""
        activity_id = target["id"]
        sc = SecondClass(activity_id)
        await sc.update()

        if target["is_series"]:
            await self._check_series_new_children(sc, target)
        else:
            await self._check_vacancy(sc, target)

    async def _check_vacancy(self, sc: SecondClass, target: dict) -> None:
        """检测单个活动空位变化（满→未满）。"""
        activity_id = sc.id
        now_num = int(sc.data.get("applyNum") or 0)
        # 注意：名额上限字段是 peopleNum（见 pyustc：SecondClass.apply_limit -> data["peopleNum"]），
        # 曾误写为不存在的 applyLimit，导致 now_limit 恒为 0、空位提醒永不触发。
        now_limit = int(sc.data.get("peopleNum") or 0)

        prev = self._last_apply.get(activity_id)

        if prev is None:
            self._last_apply[activity_id] = (now_num, now_limit)
            return  # 首次记录，不发通知

        prev_num, prev_limit = prev
        was_full = prev_limit > 0 and prev_num >= prev_limit
        has_spot = now_limit > 0 and now_num < now_limit

        if was_full and has_spot:
            if not self._bot:
                return  # bot 未就绪，保留满员基线以便后续补发
            logger.info(f"空位提醒: {target['name']} ({now_num}/{now_limit})")
            try:
                delivered = await self._send_vacancy_card(sc, now_num, now_limit)
            except Exception as e:
                logger.error(f"空位提醒发送失败（保留原状态以便重试）: {e}")
                return
            if not delivered:
                logger.warning(f"空位提醒未发送成功，保留满员状态以便重试: {sc.name}")
                return

        # 仅在实际送达（或无需发送）时推进状态
        self._last_apply[activity_id] = (now_num, now_limit)

    async def _check_series_new_children(self, sc: SecondClass, target: dict) -> None:
        """检测系列活动是否有新子活动。"""
        series_id = sc.id
        try:
            children = await sc.get_children()
        except Exception:
            return

        current_ids = {c.id for c in children}
        known = self._known_children.get(series_id)

        if known is None:
            self._known_children[series_id] = current_ids
            return  # 首次记录，不发通知

        new_children = [c for c in children if c.id not in known]
        if not new_children:
            self._known_children[series_id] = current_ids
            return

        if not self._bot:
            # bot 未就绪：不推进状态，待其就绪后重试，避免新子活动提醒被吞掉
            return

        logger.info(f"系列新活动提醒: {target['name']} 新增 {len(new_children)} 个子活动")
        notified: set[str] = set()
        for child in new_children:
            try:
                delivered = await self._send_new_child_card(target["name"], child)
            except Exception as e:
                logger.error(f"系列新活动提醒发送失败: {child.name} ({e})")
                continue
            if delivered:
                notified.add(child.id)
            else:
                logger.warning(f"系列新活动提醒未发送成功，下轮重试: {child.name}")

        # 仅记录「已成功通知」的子活动，并与当前集合取交集以保持状态有界
        self._known_children[series_id] = (known | notified) & current_ids

    async def _send_vacancy_card(self, sc: SecondClass, now_num: int, now_limit: int) -> bool:
        """发送空位提醒卡片，返回飞书客户端的结果。"""
        from .card_builder import _build_simple_notification_card

        card = _build_simple_notification_card(
            title="🎯 感兴趣活动有空位了",
            activity_name=sc.name,
            body=f"当前报名：{now_num}/{now_limit}（有空位可报名）",
            activity_id=sc.id,
            action_label="📝 立即报名",
            action_type="sc_join",
        )
        return await self._bot.send_card(card)

    async def _send_new_child_card(self, series_name: str, child: SecondClass) -> bool:
        """发送系列新子活动提醒，返回飞书客户端的结果。"""
        from .card_builder import _build_simple_notification_card
        from .view import get_display_time

        hold_time = get_display_time(child, "hold_time") or "时间待定"
        card = _build_simple_notification_card(
            title="🔔 感兴趣系列活动发布新活动",
            activity_name=f"{series_name} — {child.name}",
            body=f"时间：{hold_time}",
            activity_id=child.id,
            action_label="📝 立即报名",
            action_type="sc_join",
        )
        return await self._bot.send_card(card)

"""第二课堂 — 飞书日历同步。

职责：
- 报名成功 → 创建应用日历日程 + 邀请用户（ensure_calendar_event）
- 取消报名 → 删除对应日程（remove_calendar_event）
- 扫描对账 → 让日历与"已报名集合"最终一致（reconcile_calendar）

全部走飞书 tenant_access_token（internal 应用），日历固定使用 primary。
"""

from __future__ import annotations

import datetime as dt
import time
from pathlib import Path
from typing import Any

import httpx

from src.utils.logger import get_logger

from .calendar_store import CalendarStore

logger = get_logger("module.secondclass.calendar")

CALENDAR_SUMMARY_PREFIX = "【第二课堂】"
OPEN_FEISHU = "https://open.feishu.cn/open-apis"

# pending 占位的有效时长。mark_pending 在调飞书 API 前落占位以防并发重复创建，
# 正常路径由 finally 清除；进程被强杀时残留的占位超过此时长即视为陈旧，
# 允许重新创建（否则该活动的日历日程会被永久挡住）。
# 取值远大于一次创建请求的耗时，因此不会削弱并发保护。
PENDING_TTL_SECONDS = 300


def _secondclass_start_end(sc: Any) -> tuple[dt.datetime, dt.datetime] | None:
    """取活动的举办时间；无举办时间回退报名时间；都没有返回 None。"""
    if sc.hold_time and sc.hold_time.start and sc.hold_time.end:
        return sc.hold_time.start, sc.hold_time.end
    if sc.apply_time and sc.apply_time.start and sc.apply_time.end:
        return sc.apply_time.start, sc.apply_time.end
    return None


def _is_submit_work(sc: Any) -> bool:
    """提交作品类活动（form=1）不参与日历同步 —— 无固定举办时间。"""
    return str(sc.data.get("form", "")) == "1"


def _build_description(sc: Any) -> str:
    parts: list[str] = []
    module = getattr(sc, "module", None)
    if module is not None:
        parts.append(f"模块：{module.text}")
    department = getattr(sc, "department", None)
    if department is not None:
        parts.append(f"组织单位：{department.name}")
    place = sc.data.get("placeInfo")
    if place:
        parts.append(f"地点：{place}")
    valid_hour = getattr(sc, "valid_hour", None)
    if valid_hour:
        parts.append(f"学时：{valid_hour}")
    return "\n".join(parts) if parts else "第二课堂活动"


class _CalendarService:
    """飞书日历服务（内部）。带 tenant_access_token 内存缓存。"""

    def __init__(self, app_id: str, app_secret: str):
        self.app_id = app_id
        self.app_secret = app_secret
        self._token: str | None = None
        self._token_expire: float = 0.0

    def _headers(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    async def _get_token(self) -> str | None:
        # tenant_access_token 有效期约 2 小时，提前 60s 刷新。
        if self._token and time.time() < self._token_expire:
            return self._token
        url = f"{OPEN_FEISHU}/auth/v3/tenant_access_token/internal"
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json={"app_id": self.app_id, "app_secret": self.app_secret})
            result = resp.json()
        if result.get("code") == 0:
            self._token = result.get("tenant_access_token")
            self._token_expire = time.time() + 7200 - 60
            return self._token
        logger.error(f"获取 tenant_access_token 失败: {result.get('msg')}")
        return None

    async def create_event_from_secondclass(self, user_id: str, sc) -> dict:
        token = await self._get_token()
        if not token:
            return {"code": 1, "msg": "获取 token 失败"}

        span = _secondclass_start_end(sc)
        if span is None:
            return {"code": 1, "msg": "活动无时间信息"}

        start, end = span
        summary = f"{CALENDAR_SUMMARY_PREFIX}{sc.name}"
        payload = {
            "summary": summary,
            "description": _build_description(sc),
            "start_time": {"timestamp": str(int(start.timestamp())), "timezone": "Asia/Shanghai"},
            "end_time": {"timestamp": str(int(end.timestamp())), "timezone": "Asia/Shanghai"},
            "reminders": [{"minutes": 30}],
        }

        url = f"{OPEN_FEISHU}/calendar/v4/calendars/primary/events"
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json=payload, headers=self._headers(token))
            result = resp.json()

        if result.get("code") == 0:
            event_id = result.get("data", {}).get("event", {}).get("event_id")
            if event_id:
                invite_sent = await self._share_event(user_id, event_id, token)
                result["invite_sent"] = invite_sent
        return result

    async def _share_event(self, user_id: str, event_id: str, token: str) -> bool:
        url = (f"{OPEN_FEISHU}/calendar/v4/calendars/primary"
               f"/events/{event_id}/attendees?user_id_type=open_id")
        payload = {
            "attendees": [{"type": "user", "user_id": user_id, "is_optional": False}],
            "need_notification": True,
        }
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json=payload, headers=self._headers(token))
            result = resp.json()
        if result.get("code") == 0:
            logger.info(f"日程邀请已发送: event_id={event_id}")
            return True
        logger.warning(f"日程邀请失败: {result.get('msg')}")
        return False

    async def delete_event(self, event_id: str) -> dict:
        token = await self._get_token()
        if not token:
            return {"code": 1, "msg": "获取 token 失败"}
        url = (f"{OPEN_FEISHU}/calendar/v4/calendars/primary/events/{event_id}"
               "?need_notification=false")
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.delete(url, headers=self._headers(token))
            result = resp.json()
        return result

    async def update_event_from_secondclass(self, event_id: str, sc: Any) -> dict:
        """PATCH 更新已有日程的时间/地点/描述（活动时间或地点变化时调用）。"""
        token = await self._get_token()
        if not token:
            return {"code": 1, "msg": "获取 token 失败"}

        span = _secondclass_start_end(sc)
        if span is None:
            return {"code": 1, "msg": "活动无时间信息"}

        start, end = span
        payload = {
            "summary": f"{CALENDAR_SUMMARY_PREFIX}{sc.name}",
            "description": _build_description(sc),
            "start_time": {"timestamp": str(int(start.timestamp())), "timezone": "Asia/Shanghai"},
            "end_time": {"timestamp": str(int(end.timestamp())), "timezone": "Asia/Shanghai"},
        }
        url = (f"{OPEN_FEISHU}/calendar/v4/calendars/primary/events/{event_id}"
               "?need_notification=true")
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.patch(url, json=payload, headers=self._headers(token))
            result = resp.json()
        return result


# ── 业务入口 ──────────────────────────────────────

_SERVICE_CACHE: dict[tuple[str, str], "_CalendarService"] = {}


def _service_for(app_id: str, app_secret: str) -> _CalendarService:
    """复用同一个 _CalendarService 实例，使 tenant_access_token 缓存真正生效。

    此前每次调用都新建实例，实例级的 _token 缓存形同虚设：对账循环里调用
    ensure_calendar_event 会为每个活动多打一次飞书 token 接口（N+1），
    容易触发限流。
    """
    key = (app_id, app_secret)
    svc = _SERVICE_CACHE.get(key)
    if svc is None:
        svc = _CalendarService(app_id, app_secret)
        _SERVICE_CACHE[key] = svc
    return svc


async def _find_event_by_summary(app_id: str, app_secret: str, summary: str) -> str | None:
    """在应用主日历按标题找「未删除」事件，返回 event_id（找不到返回 None）。

    创建前查重用：本地 calendar_map 可能因换版本/历史遗留缺失映射，若直接
    创建会对同一活动重复建日程 → 用户收到重复邀请。先按标题复用已有日程。
    """
    if not summary:
        return None
    try:
        svc = _service_for(app_id, app_secret)
        token = await svc._get_token()
        if not token:
            return None
        now = dt.datetime.now()
        start = int((now - dt.timedelta(days=200)).timestamp())
        end = int((now + dt.timedelta(days=200)).timestamp())
        url = (f"{OPEN_FEISHU}/calendar/v4/calendars/primary/events"
               f"?page_size=200&start_time={start}&end_time={end}")
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url, headers=svc._headers(token))
            data = resp.json()
        if data.get("code", -1) != 0:
            return None
        for it in data.get("data", {}).get("items", []):
            if it.get("status") not in ("confirmed", "tentative"):
                continue
            if (it.get("summary") or "") == summary:
                return it.get("event_id")
    except Exception as e:
        logger.error(f"日历查重异常: {e}")
    return None


async def ensure_calendar_event(
    app_id: str,
    app_secret: str,
    user_id: str | None,
    sc: Any,
    store: CalendarStore,
    notify_on_reuse: bool = False,
) -> str:
    """确保活动有对应日历日程；返回用户可见提示文字（空串表示无动作/失败）。

    notify_on_reuse：当飞书侧已有同名日程时（标题查重重用），是否把日程邀请
    补发给 user_id。报名场景传 True（用户刚报名，必须立刻能在日历看到）；
    扫描对账保持默认 False，避免对已存在日程反复发邀请造成重复通知。
    """
    if not user_id:
        return ""
    if _is_submit_work(sc):
        logger.info(f"活动 {sc.name} 为提交作品类，跳过日历同步")
        return ""
    if _secondclass_start_end(sc) is None:
        logger.info(f"活动 {sc.name} 无时间信息，跳过日历同步")
        return ""

    # 已有真实 event_id → 幂等跳过。
    if store.has_event(sc.id):
        return ""
    # 有「处理中」的 pending 占位 → 幂等跳过，防并发重复创建。
    # 必须带 TTL：进程被强杀（SIGKILL/断电）时下面的 finally 不会执行，
    # 占位会永久残留；若无条件按「记录存在」跳过，该活动将再也建不出日历日程。
    if store.is_fresh_pending(sc.id, PENDING_TTL_SECONDS):
        return ""

    # 本地映射可能因换版本/历史遗留缺失：创建前先按标题查一次飞书，
    # 复用已有未删除的同名日程，避免重复建日程 → 重复邀请。
    existing_id = await _find_event_by_summary(
        app_id, app_secret, f"{CALENDAR_SUMMARY_PREFIX}{sc.name}"
    )
    if existing_id:
        # 复用已有日程：报名场景必须把邀请补发给用户，否则事件虽在应用日历里，
        # 用户侧收不到日程（历史教训：4 个已报名活动仅被"查重重用"、从未发过邀请）。
        if notify_on_reuse:
            svc = _service_for(app_id, app_secret)
            token = await svc._get_token()
            invite_sent = await svc._share_event(user_id, existing_id, token) if token else False
            if not invite_sent:
                logger.warning(f"复用日程邀请补发失败: {sc.name} event_id={existing_id}")
                return ""
        store.set_event(sc.id, existing_id)
        logger.info(f"日历查重重用已有日程: {sc.name} event_id={existing_id}")
        if notify_on_reuse:
            return "\n📅 已向你的飞书日历发送日程邀请"
        return ""

    created = False
    try:
        svc = _service_for(app_id, app_secret)
        store.mark_pending(sc.id, sc.name, user_id)
        result = await svc.create_event_from_secondclass(user_id, sc)
        if result.get("code") != 0:
            logger.warning(f"日历同步失败: {sc.name} code={result.get('code')} msg={result.get('msg')}")
            return ""
        event_id = result.get("data", {}).get("event", {}).get("event_id")
        if not event_id:
            logger.warning(f"日历事件创建成功但无 event_id: {sc.name}")
            return ""
        store.set_event(sc.id, event_id)
        created = True
        if not result.get("invite_sent"):
            logger.warning(f"日历事件已创建但邀请未发送: {sc.name}")
        logger.info(f"日历同步成功: {sc.name} event_id={event_id}")
        return "\n📅 已向你的飞书日历发送日程邀请"
    except Exception as e:
        logger.error(f"日历同步异常: {sc.name} error={e}")
        return ""
    finally:
        # 未成功则清掉 pending 占位，避免 exists 守卫把后续重试永久挡住
        if not created and store.exists(sc.id):
            store.remove(sc.id)


async def remove_calendar_event(
    app_id: str,
    app_secret: str,
    activity_id: str,
    activity_name: str,
    store: CalendarStore,
) -> str:
    """删除活动的日历日程；返回用户可见提示文字。"""
    rec = store.get(activity_id)
    svc = _service_for(app_id, app_secret)

    try:
        event_id = (rec or {}).get("event_id")
        if event_id:
            result = await svc.delete_event(event_id)
            if result.get("code") != 0:
                logger.warning(f"日历日程删除失败: {activity_name} code={result.get('code')}")
                return ""
        # 无论是否有 event_id，清掉映射（含 pending 残留）
        store.remove(activity_id)
        logger.info(f"日历日程已删除: {activity_name}")
        return "\n🗑️ 已从飞书日历移除对应日程"
    except Exception as e:
        logger.error(f"日历删除异常: {activity_name} error={e}")
        return ""


async def update_calendar_event(
    app_id: str,
    app_secret: str,
    user_id: str | None,
    sc: Any,
    store: CalendarStore,
) -> str:
    """活动时间/地点变化时更新已有日历日程；无映射则回退创建。

    返回用户可见提示文字（空串表示无动作/失败）。
    仅处理现场参与类活动（提交作品类不会进日历）。
    """
    if not user_id:
        return ""
    if _is_submit_work(sc):
        return ""

    rec = store.get(sc.id)
    event_id = (rec or {}).get("event_id")

    # 无映射或 pending → 回退创建
    if not event_id:
        return await ensure_calendar_event(app_id, app_secret, user_id, sc, store)

    try:
        svc = _service_for(app_id, app_secret)
        result = await svc.update_event_from_secondclass(event_id, sc)
        if result.get("code") != 0:
            logger.warning(f"日历日程更新失败: {sc.name} code={result.get('code')} msg={result.get('msg')}")
            return ""
        logger.info(f"日历日程已更新: {sc.name} event_id={event_id}")
        return "\n📅 已更新飞书日历日程"
    except Exception as e:
        logger.error(f"日历更新异常: {sc.name} error={e}")
        return ""


def _activity_end_datetime(sc: Any) -> dt.datetime | None:
    """活动结束时间：优先举办结束，其次报名结束；都没有返回 None。"""
    if sc.hold_time and sc.hold_time.end:
        return sc.hold_time.end
    if sc.apply_time and sc.apply_time.end:
        return sc.apply_time.end
    return None


async def activity_not_ended(
    db_path: Any, activity_id: str, now: dt.datetime | None = None
) -> bool:
    """能否确认「该活动尚未结束」——用于保护还没参加的活动不被误删日程。

    报名状态来自平台列表接口，可能因平台抖动、或平台把活动移出「我参与的」
    而翻成未报名。若据此立刻删日程，用户会丢掉还没参加的活动
    （历史事故：当天 14:15 才举办的活动，早上就被删了日程）。

    返回 True = 快照里确有该活动且尚未结束（调用方应保留日程）；
    读不到快照或无法判定时间时同样返回 True：宁可多留一条日程，也不误删。
    """
    if db_path is None:
        return False
    try:
        from .db import ActivityRepository

        acts = await ActivityRepository().get_by_ids(Path(db_path), [activity_id])
    except Exception as e:
        logger.warning(f"读取活动时间失败，保守保留日程: {activity_id} {e}")
        return True
    if not acts:
        return False
    end = _activity_end_datetime(acts[0])
    if end is None:
        return True
    return end > (now or dt.datetime.now())


async def reconcile_calendar(
    app_id: str,
    app_secret: str,
    user_id: str | None,
    enrolled_map: dict[str, Any],
    store: CalendarStore,
    allow_delete: bool = True,
    db_path: Any = None,
) -> dict[str, int]:
    """全量对账：让日历与「已报名活动集合」一致。

    enrolled_map: activity_id -> SecondClass（当前已报名活动）
    allow_delete: 是否允许删除「映射表有但已不在已报名集合」的日程。
                  启动早期快照可能未同步好，启动对账应传 False 只补建不删除，
                  删除交给扫描完成后的对账（此时快照新鲜可信）。
    db_path: 当前快照路径，用于在删除前确认活动是否已结束；
             活动「尚未结束」时保留日程（报名状态可能只是平台抖动）。

    返回统计：{"created": n, "removed": n}。
    - 已报名但映射表无 event_id → 创建日程
    - 映射表有、但活动已不在已报名集合、且活动已结束（allow_delete）→ 删除日程并清映射
    - 映射表有、活动不在已报名集合、但活动还没结束 → 保留（防误删还没参加的活动）
    孤儿日程（日历上有但二课未报名且不在映射表）不处理，保持简洁。
    """
    stats = {"created": 0, "removed": 0}
    if not user_id:
        return stats

    svc = _service_for(app_id, app_secret)

    # 1) 已报名但日历里没有 → 创建
    for activity_id, sc in enrolled_map.items():
        if store.has_event(activity_id):
            continue
        msg = await ensure_calendar_event(app_id, app_secret, user_id, sc, store)
        if msg:
            stats["created"] += 1

    if not allow_delete:
        return stats

    # 2) 映射表里有、但活动已不在已报名集合 → 删除（含 pending 残留）
    for activity_id, rec in store.all().items():
        if activity_id in enrolled_map:
            continue
        # 活动还没结束就保留：报名状态可能被平台抖动翻掉，
        # 删了会让用户丢掉还没参加的活动（当天活动的日程曾被误删）。
        if await activity_not_ended(db_path, activity_id):
            logger.info(f"对账保留未结束活动的日程: {rec.get('activity_name') or activity_id}")
            continue
        # 只处理本功能创建的过期映射（避免误删其它用途的 pending 记录）
        try:
            result = await svc.delete_event(rec["event_id"]) if rec.get("event_id") else {"code": 0}
        except Exception as e:
            # 瞬时失败（httpx 超时 / 网关返回非 JSON 导致 resp.json() 抛错 /
            # 取 token 失败）绝不能当作删除成功：否则下面会移除映射，而飞书日程
            # 仍然存在 → 成为永久孤儿，且映射已丢、后续对账再也无法重试删除。
            logger.warning(f"删除日程失败，保留映射待下次对账重试: {e}")
            result = {"code": -1, "msg": str(e)}
        if result.get("code") == 0:
            store.remove(activity_id)
            stats["removed"] += 1
            logger.info(f"对账删除过期日程: {rec.get('activity_name')}")

    return stats

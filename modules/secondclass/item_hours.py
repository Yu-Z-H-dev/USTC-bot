"""学时公示查询 —— 判断「这个项目我到底拿到学时没有」。

背景
----
平台有两层信息，缺一不可：

1. **项目处于哪个阶段**（`item/scParticipateItem/list` 的 `itemStatus`）
   —— 学时公示中 / 公示已结束 / 学时审核中 / 审核通过 / 驳回 / 结项
2. **我是否在那份公示名单里**（`mobile/item/queryItemHoursById` 的
   `booleanPublicity`）—— 1 = 名单中有我，0 = 没有

只有第 1 层会误导人：项目进入「学时公示中」并不等于你拿到学时，因为
组织方公示的名单里可能压根没有你（缺一次签到、漏交作品、名单录错…）。
这正是需要申诉的场景。

2026-11-08 通过抓包确认的接口语义（`itemId` 是参数名，不是 `id`；
用 `id` 会返回「服务器开小差了」，用 POST 会返回「没有权限」）：

    GET mobile/item/queryItemHoursById?requestParams=<加密>{"itemId": "..."}
    → result.booleanPublicity: 1 / 0 / null
      flag:              公示窗口是否仍在进行
      publicitySt/Et:    公示起止时间

`booleanPublicity` 为 null 表示项目还没走到学时流程（报名中 / 报名已结束），
此时不该显示任何学时结论。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from pyustc.young.second_class import Status

from src.utils.logger import get_logger

logger = get_logger("module.secondclass.item_hours")

_QUERY_PATH = "mobile/item/queryItemHoursById"

# 已经进入学时流程的状态 —— 只有这些才值得去查公示名单。
# 注意不含 APPLY_ENDED（报名已结束但活动还没办）：那时公示还没开始，
# 接口会直接返回"服务器开小差了"，查了只是白发请求。
HOUR_FLOW_STATUSES = frozenset({
    Status.HOUR_PUBLIC,
    Status.HOUR_APPEND_PUBLIC,
    Status.PUBLIC_ENDED,
    Status.HOUR_APPLYING,
    Status.HOUR_APPROVED,
    Status.HOUR_REJECTED,
    Status.FINISHED,
    Status.ABNORMAL,
})

# 公示窗口仍在进行的状态
_ACTIVE_PUBLICITY_STATUSES = frozenset({Status.HOUR_PUBLIC, Status.HOUR_APPEND_PUBLIC})


@dataclass
class ItemHours:
    """某个项目对**当前用户**的学时结论。"""

    item_id: str
    # 1 → 公示名单中有我；0 → 没有；None → 项目还没进入学时流程
    in_publicity: Optional[int] = None
    # 公示窗口是否仍开着
    active: bool = False
    start: Optional[str] = None
    end: Optional[str] = None
    # 接口失败时记下原因，避免把"查询失败"当成"未获得"
    error: str = ""

    @property
    def known(self) -> bool:
        """有没有拿到可信结论。"""
        return self.in_publicity in (0, 1)

    @property
    def granted(self) -> bool:
        """名单里有我 = 将获得/已获得学时。"""
        return self.in_publicity == 1


def _parse_dt(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _fmt_window(hours: ItemHours) -> str:
    end = _parse_dt(hours.end)
    if end is None:
        return ""
    return f"公示至 {end:%m-%d %H:%M}"


def describe(status, hours: Optional[ItemHours], valid_hour) -> str:
    """把「项目阶段 + 名单结论」翻成一句给用户看的话。

    返回空串表示不该显示（项目还没进入学时流程，或接口没给出结论）。
    """
    if hours is None or not hours.known:
        return ""

    amount = f"{valid_hour:g} 学时" if isinstance(valid_hour, (int, float)) and valid_hour else "学时"
    window = _fmt_window(hours)

    if status is Status.HOUR_REJECTED:
        return "❌ 学时被驳回，需要申诉"

    if status in _ACTIVE_PUBLICITY_STATUSES:
        if hours.granted:
            tail = f"，{window}" if window else ""
            return f"✅ 已在学时公示名单（{amount}{tail}）"
        tail = f"，{window}" if window else ""
        return f"⚠️ 不在学时公示名单（{amount}{tail}），可申诉"

    if status is Status.PUBLIC_ENDED:
        return ("✅ 公示名单中有你，等待学时审核（" + amount + "）"
                if hours.granted else
                "⚠️ 公示名单中没有你（" + amount + "），可申诉")

    if status is Status.HOUR_APPLYING:
        return ("✅ 学时审核中（" + amount + "）"
                if hours.granted else
                "⚠️ 审核中但你不在名单（" + amount + "），可申诉")

    if status is Status.HOUR_APPROVED:
        return (f"✅ 已获得 {amount}" if hours.granted
                else f"⚠️ 审核通过但没有你（{amount}），请申诉")

    if status is Status.FINISHED:
        return f"✅ 已获得 {amount}" if hours.granted else f"⚠️ 未获得学时（{amount}）"

    if status is Status.ABNORMAL:
        return "⚠️ 异常结项，建议核对学时"

    # 报名中 / 报名已结束：还没到学时流程，接口通常返回 null
    return ""

async def fetch_one(ys, item_id: str) -> ItemHours:
    """查一个项目的公示名单结论。失败不抛异常，返回带 error 的结果。"""
    if not item_id:
        return ItemHours(item_id="", error="缺少 itemId")
    try:
        res = await ys.request(_QUERY_PATH, "get", params={"itemId": item_id})
    except Exception as e:  # noqa: BLE001 — 单个项目失败不影响其余
        logger.warning(f"查询学时公示失败 {item_id}: {e}")
        return ItemHours(item_id=item_id, error=str(e)[:120])

    if not res.get("success"):
        msg = str(res.get("message") or "")[:120]
        logger.warning(f"查询学时公示返回失败 {item_id}: {msg}")
        return ItemHours(item_id=item_id, error=msg)

    r = res.get("result") or {}
    if not isinstance(r, dict):
        return ItemHours(item_id=item_id, error="返回格式异常")

    raw = r.get("booleanPublicity")
    try:
        in_pub = int(raw) if raw is not None else None
    except (TypeError, ValueError):
        in_pub = None

    return ItemHours(
        item_id=item_id,
        in_publicity=in_pub,
        active=bool(r.get("flag")),
        start=r.get("publicitySt"),
        end=r.get("publicityEt"),
    )


async def fetch_many(ys, item_ids: list[str]) -> dict[str, ItemHours]:
    """批量查询（串行，避免触发平台风控）。"""
    out: dict[str, ItemHours] = {}
    for item_id in item_ids:
        out[item_id] = await fetch_one(ys, item_id)
    return out


def needs_query(status) -> bool:
    """这个状态值不值得查公示名单。"""
    return status in HOUR_FLOW_STATUSES

"""第二课堂 — 飞书活动卡片构建。

每个活动使用 collapsible_panel 折叠面板展示，
点击标题展开详情和操作按钮。多个活动整合到一张卡片中。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from pyustc.young import SecondClass
from pyustc.young.second_class import Status

from src.utils.logger import get_logger

from .attitude import MAYBE, SKIP, WANT, VERDICT_LABELS
from .view import (
    get_apply_progress,
    get_conceive_text,
    get_department_name,
    get_description_text,
    get_display_time,
    get_module_name,
    get_participation_form,
    get_place_info,
    get_status_text,
    truncate_text,
)

logger = get_logger("module.secondclass.card")

DEFAULT_MAX_PER_CARD = 20

@dataclass(frozen=True)
class CardDisplayConfig:
    """卡片构建配置。"""
    max_activities_per_card: int = DEFAULT_MAX_PER_CARD


def _can_join(act: SecondClass) -> bool:
    """是否该在这张卡片上直接给「去报名」。

    - 系列项目本身不可报名（要报名得点「查看子活动」进去）；
    - 已报名的再显示「去报名」会误导，那一栏应该是「取消报名」；
    - 状态不是报名中/已发布的，点了也只会失败。
    """
    if act.is_series or act.applied:
        return False
    try:
        return act.status in (Status.APPLYING, Status.PUBLISHED)
    except (KeyError, TypeError, AttributeError):
        return False


# 「取消报名」只在报名还开放时有效。报名一截止名单就锁了，服务端不会受理，
# 按钮留着只会点出一个失败。
_CANCELABLE_STATUSES = frozenset({Status.APPLYING, Status.PUBLISHED})

def _status_in(act: SecondClass, allowed: frozenset) -> bool:
    """状态在集合内则返回 True；状态读取失败时保守返回 True（保持原有行为）。"""
    try:
        return act.status in allowed
    except (KeyError, TypeError, AttributeError):
        return True


def _can_cancel(act: SecondClass) -> bool:
    return _status_in(act, _CANCELABLE_STATUSES)


def abnormal_status_note(act: SecondClass) -> str:
    """异常结项提示。"""
    try:
        if act.status is Status.ABNORMAL:
            return (
                "⚠️ 平台标记为「异常结项」，部分操作可能不可用；"
                "如有疑问请回到第二课堂小程序确认活动状态。"
            )
    except (KeyError, TypeError, AttributeError):
        pass
    return ""


@dataclass
class CardButtonConfig:
    # 三档态度按钮（想去 / 再看看 / 别推了）——本轮把旧的「感兴趣/不感兴趣」合并过来
    show_attitude: bool = True
    # 当前有效值，用于把对应按钮显示成选中态
    attitude: str | None = None
    # 「去报名」：只报名、不改态度。默认给，因为报名和「想去」是两件事
    # （报名了不代表想去，也不该为了报名被迫打标）。是否真的可报名由
    # _can_join 兜底。/sc_info 等已报名视图显式关掉。
    show_join: bool = True
    show_cancel: bool = False
    show_children: bool = True
    is_ignored: bool = False

    def buttons(self, act: SecondClass) -> list[dict]:
        btns = []
        if self.show_attitude:
            for verdict in (WANT, MAYBE, SKIP):
                current = self.attitude == verdict or (verdict == SKIP and self.is_ignored)
                label = VERDICT_LABELS[verdict]
                btns.append({
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": ("✓ " if current else "") + label},
                    "type": "primary" if current else "default",
                    "value": {
                        "action": f"sc_{verdict}",
                        "activity_id": act.id,
                        "activity_name": act.name,
                    },
                })
        if act.is_series and self.show_children:
            btns.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": "查看子活动"},
                "type": "primary",
                "value": {"action": "sc_children", "activity_id": act.id, "activity_name": act.name},
            })
        if self.show_join and _can_join(act):
            btns.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": "去报名"},
                "type": "primary",
                "value": {"action": "sc_join", "activity_id": act.id, "activity_name": act.name},
            })
        if self.show_cancel and _can_cancel(act):
            btns.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": "取消报名"},
                "type": "danger",
                "value": {"action": "sc_cancel", "activity_id": act.id, "activity_name": act.name},
            })
        return btns


@dataclass
class ActivityListRequest:
    activities: list[SecondClass]
    title: str = "活动列表"
    ignored_ids: set[str] = field(default_factory=set)
    start_index: int = 1
    button_config: CardButtonConfig = field(default_factory=CardButtonConfig)
    ai_reasons: dict[str, str] = field(default_factory=dict)
    attitudes: dict[str, str] = field(default_factory=dict)
    overlap_reasons: dict[str, str] = field(default_factory=dict)
    # 学时结论（由 item_hours.describe 生成），仅 /sc_info 使用
    hours_notes: dict[str, str] = field(default_factory=dict)
    # group_by_day=True：系列活动单独成卡，单次活动按举办日期每天一张卡片。
    # 仅 /sc_valid all 等需要按天浏览的场景启用；其余调用方默认 False 走数量分页。
    group_by_day: bool = False


def _page_title(title: str, index: int, total: int) -> str:
    """给分页标题加上页码，避免出现「（31 个）（1/2）」这种双层括号。

    ``📋 系列活动（38 个）`` + 第 1/2 页 → ``📋 系列活动（38 个 · 1/2）``。
    """
    if total <= 1:
        return title
    if title.endswith("）"):
        return f"{title[:-1]} · {index}/{total}）"
    return f"{title}（{index}/{total}）"


class ActivityCardBuilder:
    """构建飞书活动列表卡片（collapsible_panel 折叠样式）。"""

    def build_cards(self, request: ActivityListRequest, config: CardDisplayConfig) -> list[dict]:
        """按分组/分页构建卡片。"""
        activities = request.activities
        max_per = config.max_activities_per_card
        if request.group_by_day:
            return self._build_grouped_by_day(request, max_per)
        # 原逻辑：按数量分页
        if len(activities) <= max_per:
            return [self._build_single_card(request)]
        pages = [activities[i:i + max_per] for i in range(0, len(activities), max_per)]
        cards = []
        for idx, page in enumerate(pages):
            pg_req = ActivityListRequest(
                activities=page,
                title=_page_title(request.title, idx + 1, len(pages)),
                ignored_ids=request.ignored_ids,
                start_index=request.start_index + idx * max_per,
                button_config=request.button_config,
                ai_reasons=request.ai_reasons,
                overlap_reasons=request.overlap_reasons,
                attitudes=request.attitudes,
                hours_notes=request.hours_notes,
            )
            cards.append(self._build_single_card(pg_req))
        return cards

    # ── 按天分组 ──────────────────────────────────────────

    @staticmethod
    def _is_submit_work(act: SecondClass) -> bool:
        """提交作品类活动（form=1）；系列活动不受此判断影响。"""
        return str(act.data.get("form", "")) == "1"

    @staticmethod
    def _hold_day(act: SecondClass) -> str | None:
        """返回活动举办日期 key（YYYY-MM-DD），时间缺失返回 None。"""
        try:
            hold = act.hold_time
            if hold is None or hold.start is None:
                return None
            return hold.start.strftime("%Y-%m-%d")
        except (AttributeError, TypeError, ValueError):
            return None

    def _build_grouped_by_day(
        self, request: ActivityListRequest, max_per: int,
    ) -> list[dict]:
        """按天分组构建卡片。

        分组顺序（单次活动优先——要去决策的基本都是单次活动，
        系列活动按学期挂在那里，放最前会挤掉前面几屏）：
          1. 提交作品类单次  → 单独成卡「📝 提交作品活动」
          2. 现场参与类单次  → 按举办日期每天一张「📅 X月X日」
          3. 时间缺失的现场参与 → 「⏳ 时间待定活动」
          4. 系列活动        → 末尾「📋 系列活动」
        编号跨卡片连续。
        """
        activities = request.activities
        series = [a for a in activities if a.is_series]
        singles = [a for a in activities if not a.is_series]
        # 单次活动再按参与形式拆分
        submit_works = [a for a in singles if self._is_submit_work(a)]
        onsite = [a for a in singles if not self._is_submit_work(a)]

        # 现场参与类按日期分组，时间缺失排到末尾
        day_groups: dict[str, list[SecondClass]] = {}
        no_day: list[SecondClass] = []
        for a in onsite:
            day = self._hold_day(a)
            if day is None:
                no_day.append(a)
            else:
                day_groups.setdefault(day, []).append(a)
        sorted_days = sorted(day_groups.keys())

        cards: list[dict] = []
        global_idx = request.start_index

        def _group(title: str, items: list[SecondClass], max_per_override: int | None = None) -> None:
            nonlocal global_idx
            if not items:
                return
            pg_req = ActivityListRequest(
                activities=items,
                title=title,
                ignored_ids=request.ignored_ids,
                start_index=global_idx,
                button_config=request.button_config,
                ai_reasons=request.ai_reasons,
                overlap_reasons=request.overlap_reasons,
                attitudes=request.attitudes,
                hours_notes=request.hours_notes,
            )
            cards.extend(self._paginate(pg_req, max_per_override or max_per))
            global_idx += len(items)

        # 1. 提交作品类单次活动
        _group(f"📝 提交作品活动（{len(submit_works)} 个）", submit_works)
        # 2. 现场参与类按天
        for day in sorted_days:
            label = self._format_day_title(day)
            _group(f"📅 {label}活动（{len(day_groups[day])} 个）", day_groups[day])
        # 3. 时间缺失的现场参与
        _group(f"⏳ 时间待定活动（{len(no_day)} 个）", no_day)
        # 4. 系列活动（按 20 分页。曾用 80，62 个系列一张卡超过飞书长度上限
        #    → HTTP 400「message content reaches its limit」，系列卡发不出去）
        SERIES_MAX_PER_CARD = 20
        _group(f"📋 系列活动（{len(series)} 个）", series, max_per_override=SERIES_MAX_PER_CARD)

        return cards

    @staticmethod
    def _format_day_title(day: str) -> str:
        """YYYY-MM-DD → '09月10日 '"""
        try:
            dt = datetime.strptime(day, "%Y-%m-%d")
            return f"{dt.month}月{dt.day}日 "
        except ValueError:
            return f"{day} "

    def _paginate(self, request: ActivityListRequest, max_per: int) -> list[dict]:
        """单组内若超过 max_per 张则分页，否则一张。"""
        acts = request.activities
        if len(acts) <= max_per:
            return [self._build_single_card(request)]
        pages = [acts[i:i + max_per] for i in range(0, len(acts), max_per)]
        cards = []
        for idx, page in enumerate(pages):
            pg_req = ActivityListRequest(
                activities=page,
                title=_page_title(request.title, idx + 1, len(pages)),
                ignored_ids=request.ignored_ids,
                start_index=request.start_index + idx * max_per,
                button_config=request.button_config,
                ai_reasons=request.ai_reasons,
                overlap_reasons=request.overlap_reasons,
                attitudes=request.attitudes,
                hours_notes=request.hours_notes,
            )
            cards.append(self._build_single_card(pg_req))
        return cards

    def _build_single_card(self, request: ActivityListRequest) -> dict:
        """构建单张活动列表卡片。

        不再插入「共 N 个活动」的说明行：标题里已经有数量，
        多一行只是把首屏空间吃掉。
        """
        elements: list[dict] = []

        for i, act in enumerate(request.activities, request.start_index):
            is_ignored = act.id in request.ignored_ids
            # 只覆盖 is_ignored，其余字段整体继承。
            # 不要改回逐字段重建：那样每新增一个 CardButtonConfig 字段都必须
            # 手动补齐，避免新增字段时漏改。
            cfg = replace(
                request.button_config,
                is_ignored=is_ignored,
                attitude=request.attitudes.get(act.id),
            )
            elements.append(self._activity_panel(
                act, i, cfg,
                request.ai_reasons.get(act.id),
                request.overlap_reasons.get(act.id),
                request.hours_notes.get(act.id),
            ))

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": request.title},
                "template": "blue",
            },
            "elements": elements,
        }

    def _activity_panel(
        self, act: SecondClass, index: int,
        button_cfg: CardButtonConfig,
        ai_reason: str | None = None,
        overlap_reason: str | None = None,
        hours_note: str | None = None,
    ) -> dict:
        """为单个活动构建 collapsible_panel 折叠面板。"""
        activity_type = "系列活动" if act.is_series else "单次活动"
        prefix = f"[{index}]"
        if overlap_reason:
            prefix += " 【重】"
        if act.applied:
            prefix += " 【已报名】"
        header_title = f"{prefix} {act.name}（{activity_type}）"

        detail_elements = [
            {"tag": "markdown", "content": f"**举办**\n{get_display_time(act, 'hold_time')}"},
        ]
        if not act.is_series:
            detail_elements.append(
                {"tag": "markdown", "content": f"**报名**\n{get_display_time(act, 'apply_time')}"}
            )
        detail_elements.extend([
            {"tag": "markdown", "content": f"**模块**: {get_module_name(act)}"},
            {"tag": "markdown", "content": f"**组织单位**: {get_department_name(act)}"},
            {"tag": "markdown", "content": f"**地点**: {get_place_info(act)}"},
        ])

        form_text = get_participation_form(act)
        if form_text:
            detail_elements.append({"tag": "markdown", "content": f"**参与形式**: {form_text}"})

        if act.is_series:
            detail_elements.append({"tag": "markdown", "content": f"**状态：** {get_status_text(act)}"})
        else:
            detail_elements.extend([
                {"tag": "markdown", "content": f"**状态**: {get_status_text(act)}"},
                {"tag": "markdown", "content": f"**学时**: {act.valid_hour or '未知'}"},
                {"tag": "markdown", "content": f"**报名进度**: {get_apply_progress(act)}"},
            ])

        abnormal_note = abnormal_status_note(act)
        if abnormal_note:
            detail_elements.append({"tag": "markdown", "content": abnormal_note})

        conceive = get_conceive_text(act)
        if conceive:
            detail_elements.append(
                {"tag": "markdown", "content": f"**活动构想**: {truncate_text(conceive)}"}
            )
        description = get_description_text(act)
        if description:
            detail_elements.append(
                {"tag": "markdown", "content": f"**简介**: {truncate_text(description)}"}
            )

        if hours_note:
            detail_elements.append({"tag": "markdown", "content": f"**学时结论**: {hours_note}"})
        if overlap_reason:
            detail_elements.append({"tag": "markdown", "content": f"⚠️ {overlap_reason}"})
        if ai_reason:
            detail_elements.append({"tag": "markdown", "content": f"🤖 {ai_reason}"})

        btns = button_cfg.buttons(act)
        if btns:
            detail_elements.append({"tag": "action", "actions": btns})

        return {
            "tag": "collapsible_panel",
            "expanded": False,
            "background_color": "grey",
            "header": {
                "title": {"tag": "plain_text", "content": header_title},
                "icon": {"tag": "standard_icon", "token": "activity-filled"},
            },
            "elements": detail_elements,
        }


def build_vacancy_choice_card(activity: SecondClass, progress: str) -> dict:
    """「想去」但活动已满时，让用户自己决定是否等空位自动报名。"""
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": "📝 活动已满，是否等空位？"},
            "template": "orange",
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        f"**{activity.name}**\n"
                        f"当前报名已满（{progress}）。\n"
                        "出现空位时，需要我自动帮你报名吗？"
                    ),
                },
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "是，有空位帮我报名"},
                        "type": "primary",
                        "value": {
                            "action": "sc_want_queue",
                            "activity_id": activity.id,
                            "activity_name": activity.name,
                        },
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "不用，只标记想去"},
                        "type": "default",
                        "value": {
                            "action": "sc_want_decline",
                            "activity_id": activity.id,
                            "activity_name": activity.name,
                        },
                    },
                ],
            },
        ],
    }


def _build_simple_notification_card(
    title: str,
    activity_name: str,
    body: str,
    activity_id: str,
    action_label: str = "📝 立即报名",
    action_type: str = "sc_join",
) -> dict:
    """构建简单的通知卡片（空位提醒 / 系列新活动提醒）。

    :param title: 卡片标题（带 emoji）
    :param activity_name: 活动名称
    :param body: 正文描述（如报名进度或时间）
    :param activity_id: 活动 ID（用于按钮回调）
    :param action_label: 按钮文字
    :param action_type: 按钮回调 action 类型
    """
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": "green",
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**{activity_name}**\n{body}",
                },
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": action_label},
                        "type": "primary",
                        "value": {
                            "action": action_type,
                            "activity_id": activity_id,
                            "activity_name": activity_name,
                        },
                    }
                ],
            },
        ],
    }

"""SecondClass 展示字段读取和格式化辅助。"""

import html
import re
from datetime import datetime
from typing import Any

from pyustc.young import SecondClass
from pyustc.young.second_class import Status

# 换行语义的标签：转成真换行，否则多段文字会挤成一行
_BREAK_TAG_RE = re.compile(r"<\s*/?\s*(?:br|p|div|li|tr|h[1-6])\b[^>]*>", re.IGNORECASE)
# 其余标签整体剥掉
_ANY_TAG_RE = re.compile(r"<[^>]+>")
# 行内空白（含 nbsp / 零宽空格 / 全角空格）折叠成单个半角空格
_INLINE_WS_RE = re.compile(r"[ \t\u00a0\u200b\u3000]+")
# 连续空行折叠成一个换行
_BLANK_LINES_RE = re.compile(r"\n[ \t]*\n+")


def to_plain_text(text: Any) -> str:
    """把平台富文本（HTML 片段 + 转义实体）转成可读纯文本。

    二课后端的 `conceive` 字段大量携带 HTML：最新快照 171 个活动里
    89 个含 `<br`、46 个含 `&ldquo;/&rdquo;`、23 个含 `&nbsp;`。
    原样塞进飞书 markdown 会直接显示成乱码。

    处理顺序是有意为之的：
      1. 换行类标签 → 真换行（必须在剥标签之前，否则换行信息丢失）；
      2. 剥掉其余标签；
      3. unescape 实体——必须在剥标签之后，否则 `&lt;b&gt;` 本来是
         要显示成字面量 `<b>`，先 unescape 会被第 2 步当标签删掉；
      4. 折叠行内空白与连续空行。
    """
    if not text:
        return ""
    s = str(text).replace("\r\n", "\n").replace("\r", "\n")
    s = _BREAK_TAG_RE.sub("\n", s)
    s = _ANY_TAG_RE.sub("", s)
    s = html.unescape(s)
    s = _INLINE_WS_RE.sub(" ", s)
    s = _BLANK_LINES_RE.sub("\n", s)
    # 逐行去首尾空白：`&nbsp;一、&nbsp;活动概况` 清洗后仍会留下行首空格
    s = "\n".join(line.strip() for line in s.split("\n"))
    return s.strip()


# 详情文本（活动构想 / 简介）的显示上限。
#
# 200 字是早期随手定的，不是按容量算的：2026-11 实测 281 个活动的构想
# 中位 87 字、最长 507 字，200 字会砍掉 19% 活动的后半段，而被砍的往往
# 正是最有用的部分（参展高校名单、成绩计算规则、提交要求）。
#
# 600 字覆盖现有全部数据并留余量。容量上也安全：最坏情况（20 个构想最长
# 的活动挤一张卡）卡片 JSON 从 47KB 涨到 56KB；当初触发飞书 400
# 「message content reaches its limit」的是 80 个活动一张卡（约 160KB）。
# 保留上限只是兜底，防止将来有人在后台粘贴几千字的长文。
DETAIL_TEXT_LIMIT = 600


def truncate_text(text: str, limit: int = DETAIL_TEXT_LIMIT) -> str:
    """按字符截断，并在末尾标出原文总字数。

    入参应已过 :func:`to_plain_text`——否则截断点可能落在 `&ldquo;`
    这类实体的中间，飞书会把残缺实体原样显示出来。

    截断标记带上总字数（`…（全文 507 字）`）而不是光一个省略号：
    让用户知道后面还有内容、以及值不值得去平台看原文。
    """
    if limit <= 0 or len(text) <= limit:
        return text
    return f"{text[:limit].rstrip()}…（全文 {len(text)} 字）"


def get_display_time(sc: SecondClass, field: str = "hold_time") -> str:
    """获取活动的展示时间文本。"""
    tp = None
    if field == "hold_time":
        tp = sc.hold_time
    elif field == "apply_time":
        tp = sc.apply_time
    elif field == "create_time":
        tp = sc.create_time

    if tp is None:
        return "待定"

    if tp.start is None:
        return "待定"

    weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    start_str = tp.start.strftime("%Y-%m-%d")
    weekday_str = weekdays[tp.start.weekday()]
    start_time_str = tp.start.strftime("%H:%M")

    if tp.end is None:
        return f"{start_str}({weekday_str}) {start_time_str}"

    if tp.end.date() == tp.start.date():
        return f"{start_str}({weekday_str}) {start_time_str}-{tp.end.strftime('%H:%M')}"
    else:
        # 跨天：补出月日。若同时跨年则必须带年份，否则「12-31 ~ 01-01」
        # 会被误读为同年，产生歧义。
        if tp.end.year != tp.start.year:
            return (f"{start_str}({weekday_str}) {start_time_str} ~ "
                    f"{tp.end.strftime('%Y-%m-%d %H:%M')}")
        return f"{start_str}({weekday_str}) {start_time_str} ~ {tp.end.strftime('%m-%d %H:%M')}"


def get_status_text(sc: SecondClass) -> str:
    """获取活动状态的中文文本；已结束已报名项目标注保留期。"""
    if sc.status is None:
        return "未知"
    try:
        if sc.applied and sc.hold_time and sc.hold_time.end and sc.hold_time.end < datetime.now():
            return "已结束（信息保留至次日）"
    except (AttributeError, TypeError, ValueError):
        pass

    status_map = {
        Status.ABNORMAL: "异常",
        Status.PUBLISHED: "已发布",
        Status.APPLYING: "报名中",
        Status.APPLY_ENDED: "报名结束",
        Status.HOUR_PUBLIC: "公示中",
        Status.HOUR_APPEND_PUBLIC: "追加公示中",
        Status.PUBLIC_ENDED: "公示结束",
        Status.HOUR_APPLYING: "学时申请中",
        Status.HOUR_APPROVED: "学时已通过",
        Status.HOUR_REJECTED: "学时驳回",
        Status.FINISHED: "已结项",
    }
    return status_map.get(sc.status, f"状态{sc.status.code}")


def format_change_value(field_name: str, value: Any) -> str:
    """将差异字段转换为适合飞书通知的简短文本。"""
    if value is None:
        return "未提供"
    if field_name == "hold_time" and isinstance(value, dict):
        start = value.get("start") or "待定"
        end = value.get("end")
        return f"{start} ~ {end}" if end else str(start)
    return str(value)


def get_module_name(sc: SecondClass) -> str:
    """获取模块名。"""
    if sc.module and sc.module.text:
        return sc.module.text
    return "未知"


def get_department_name(sc: SecondClass) -> str:
    """获取组织单位名。"""
    if sc.department:
        return sc.department.name
    return "未知"


def get_place_info(sc: SecondClass) -> str:
    """获取活动地点，无地点时返回『未提供』。"""
    if sc.data.get("placeInfo"):
        return sc.data.get("placeInfo")
    return "未提供"


def get_apply_progress(sc: SecondClass) -> str:
    """获取报名进度文本。

    `apply_num` 缺失时不能退化成 "0/300" —— 那是在报告一个假数字。
    「我的参与」列表里的 `applyNum` 恒为 0（不是活动聚合），拿到这种记录
    又没补全时，宁可直接说「未知」。
    """
    try:
        apply_num = sc.apply_num
        apply_limit = sc.apply_limit
    except (KeyError, TypeError, AttributeError):
        return "未知"

    if apply_num is None:
        return "未知"
    if apply_limit is None or apply_limit <= 0:
        return f"{apply_num}/∞"
    return f"{apply_num}/{apply_limit}"


def get_participation_form(sc: SecondClass) -> str:
    """获取参与形式文本。"""
    form = sc.data.get("form")
    if form is None or form == "":
        return ""
    form_map = {"0": "现场参与", "1": "提交作品"}
    return form_map.get(str(form), "")


def get_conceive_text(sc: SecondClass) -> str:
    """获取活动构想文本（已清洗为纯文本）。"""
    if sc.conceive:
        return to_plain_text(sc.conceive)
    return ""


def get_description_text(sc: SecondClass) -> str:
    """获取活动简介文本（已清洗为纯文本）。"""
    desc = sc.data.get("description")
    if desc:
        return to_plain_text(desc)
    return ""


def get_labels_text(sc: SecondClass) -> str:
    """获取标签文本。"""
    if sc.labels:
        labels_str = ", ".join(label.name for label in sc.labels if label.name)
        return labels_str if labels_str else ""
    return ""


def secondclass_to_display_dict(sc: SecondClass) -> dict[str, Any]:
    """将 SecondClass 转为展示用的字典。"""
    return {
        "id": sc.id,
        "name": sc.name,
        "status": get_status_text(sc),
        "status_code": sc.status.code if sc.status else None,
        "module": get_module_name(sc),
        "department": get_department_name(sc),
        "hold_time": get_display_time(sc, "hold_time"),
        "apply_time": get_display_time(sc, "apply_time"),
        "place": get_place_info(sc),
        "progress": get_apply_progress(sc),
        "valid_hour": sc.valid_hour,
        "is_series": sc.is_series,
        "participation_form": get_participation_form(sc),
        "labels": get_labels_text(sc),
        "conceive": get_conceive_text(sc),
        "description": get_description_text(sc),
    }


def format_secondclass_for_list(sc: SecondClass, index: int = 0) -> str:
    """格式化活动为多行文本。"""
    lines = []
    if index:
        lines.append(f"[{index}] {sc.name}")
    else:
        lines.append(sc.name)

    hold_time = get_display_time(sc, "hold_time")
    if hold_time != "待定":
        lines.append(f"  时间: {hold_time}")

    place = get_place_info(sc)
    lines.append(f"  地点: {place}")

    module_name = get_module_name(sc)
    if module_name != "未知":
        lines.append(f"  模块: {module_name}")

    dept_name = get_department_name(sc)
    if dept_name != "未知":
        lines.append(f"  组织: {dept_name}")

    status_text = get_status_text(sc)
    lines.append(f"  状态: {status_text}")

    if not sc.is_series and sc.valid_hour is not None:
        lines.append(f"  学时: {sc.valid_hour}")

    if not sc.is_series:
        lines.append(f"  报名: {get_apply_progress(sc)}")

    form_text = get_participation_form(sc)
    if form_text:
        lines.append(f"  参与形式: {form_text}")

    return "\n".join(lines)

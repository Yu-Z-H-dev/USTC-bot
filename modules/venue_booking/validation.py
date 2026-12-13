"""场馆命令的纯逻辑：参数校验、日期/场景解析、好友匹配。

这里不联网、不读配置、不碰 token，只为「命令参数 → 二次确认卡片 → 写请求」
这条链提供可离线单测的确定性函数。任何写命令（/sport_invite、/sport_update、
/sport_friend_del）都必须先经过本模块校验，再交给 card_builder 出确认卡片。
"""

from __future__ import annotations

import datetime as _dt
import re

# ── /my/update 白名单 ────────────────────────────
# 证据：反编译小程序 pages/setting/index.js 的「设置」页只调用这三个字段
# （见 USTC_Venue_Booking_cli/USTC_Venue_Booking.md §4.1 POST /my/update）。
# nickname 只出现在 /my/current 的 player 对象里，改昵称的入口未在小程序中确认，
# 因此额外放行但只做长度/字符校验后原样透传（服务端可能忽略）。
UPDATE_FIELDS: dict[str, str] = {
    "nickname": "昵称",
    "email": "邮箱",
    "mobile": "手机号",
    "avatar": "头像链接",
}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")
_MOBILE_RE = re.compile(r"^1\d{10}$")
_ORDER_RE = re.compile(r"^BO\d{6,}$", re.IGNORECASE)
_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_MONTH_DAY_RE = re.compile(r"^(\d{1,2})-(\d{1,2})$")

# 统计口径：/chart 的 scene 参数
SCENES: dict[str, str] = {
    "week": "本周",
    "month": "本月",
    "year": "今年",
    "total": "累计",
}
SCENE_ALIASES: dict[str, str] = {
    "week": "week", "w": "week", "周": "week", "本周": "week", "一周": "week", "这周": "week",
    "month": "month", "m": "month", "月": "month", "本月": "month", "一个月": "month", "这月": "month",
    "year": "year", "y": "year", "年": "year", "今年": "year", "本年": "year", "这年": "year",
    "total": "total", "t": "total", "总": "total", "累计": "total", "全部": "total", "all": "total",
}

# 运动项目中文名 → 站点 tag（tag 来自反编译源码的 VENUE_MAP）
SPORT_TAG_ALIASES: dict[str, str] = {
    "网球": "tennis",
    "羽毛球": "badminton",
    "乒乓球": "pingpang",
    "台球": "table-tennis",
    "桌球": "table-tennis",
    "游泳": "swimming",
    "冰场": "ice",
    "滑冰": "ice",
    "足球": "football",
    "健身房": "gym",
    "匹克球": "pickleball",
}

# /chart 的 sport_pie[].kind 是中文场馆名，把 tag 反查成同一个词用于本地过滤。
SPORT_KIND_NAMES: dict[str, str] = {
    "tennis": "网球场",
    "badminton": "羽毛球场",
    "pingpang": "乒乓球",
    "table-tennis": "台球",
    "swimming": "游泳馆",
    "ice": "冰场",
    "football": "足球场",
    "gym": "健身房",
    "pickleball": "匹克球",
}

_DATE_WORDS: dict[str, int] = {
    "今天": 0, "today": 0, "今日": 0, "当天": 0,
    "明天": 1, "tomorrow": 1, "明日": 1, "次日": 1,
    "后天": 2, "dayafter": 2,
}

# 服务端只允许浏览「当天及第二天」的场地状态（见场馆 tips）。
MAX_DATE_OFFSET = 1


def _today(today: _dt.date | None = None) -> _dt.date:
    return today or _dt.date.today()


def normalize_update(field: str, raw: str) -> tuple[str | None, str | None]:
    """校验 /my/update 的单个字段，返回 (规范化后的值, 错误文案)。"""
    key = (field or "").strip().lower()
    if key not in UPDATE_FIELDS:
        allowed = "、".join(f"{k}（{v}）" for k, v in UPDATE_FIELDS.items())
        return None, f"❌ 不支持修改「{field}」。可改字段：{allowed}"

    value = (raw or "").strip()
    if not value:
        return None, f"❌ {UPDATE_FIELDS[key]}不能为空"

    if key == "email":
        if not _EMAIL_RE.match(value):
            return None, "❌ 邮箱格式不正确，例如 zhangsan@mail.ustc.edu.cn"
        return value, None
    if key == "mobile":
        if not _MOBILE_RE.match(value):
            return None, "❌ 手机号应为 11 位数字且以 1 开头"
        return value, None
    if key == "avatar":
        if not value.lower().startswith(("http://", "https://")):
            return None, "❌ 头像需要 http(s) 链接（先在小程序上传图片拿到 URL）"
        if len(value) > 500:
            return None, "❌ 头像链接过长（>500 字符）"
        return value, None

    # nickname
    if len(value) > 20:
        return None, "❌ 昵称最长 20 个字符"
    if any(ch in value for ch in "\r\n\t"):
        return None, "❌ 昵称不能包含换行或制表符"
    return value, None


def mask_value(field: str, value: str) -> str:
    """确认卡片上展示用的脱敏值（手机号/长链接截断），不影响真正提交的值。"""
    key = (field or "").strip().lower()
    text = "" if value is None else str(value)
    if key == "mobile" and len(text) == 11:
        return f"{text[:3]}****{text[-4:]}"
    if key == "avatar" and len(text) > 48:
        return f"{text[:32]}…{text[-8:]}"
    return text


def parse_scene(text: str | None, default: str = "month") -> tuple[str | None, str | None]:
    """解析统计口径；空值回落到 default。"""
    raw = (text or "").strip().lower()
    if not raw:
        return default, None
    scene = SCENE_ALIASES.get(raw)
    if scene is None:
        allowed = "、".join(f"{k}（{v}）" for k, v in SCENES.items())
        return None, f"❌ 不支持的统计口径「{text}」。可用：{allowed}"
    return scene, None


def parse_sport_tag(text: str | None) -> str:
    """运动项目：中文名 → tag；已经是 tag（英文）就原样返回。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    return SPORT_TAG_ALIASES.get(raw, raw.lower())


def parse_order_no(text: str | None) -> tuple[str | None, str | None]:
    """订单号形如 BO00000000000032。"""
    value = (text or "").strip().upper()
    if not value:
        return None, "❌ 请提供订单号，例如 /sport_invite BO00000000000032 张三"
    if not _ORDER_RE.match(value):
        return None, "❌ 订单号格式不对，应为 BO + 数字，例如 BO00000000000032（用 /sport_orders 查看）"
    return value, None


def parse_date(
    text: str | None,
    *,
    today: _dt.date | None = None,
    max_offset: int = MAX_DATE_OFFSET,
) -> tuple[str | None, str | None]:
    """解析日期参数，返回 ISO 日期字符串。

    支持：今天 / 明天 / 后天 / YYYY-MM-DD / MM-DD；空值 = 今天。
    超过 max_offset 天会被拒绝（服务端只提供当天与第二天的场地状态）。
    """
    base = _today(today)
    raw = (text or "").strip()
    if not raw:
        target = base
    elif raw.lower() in _DATE_WORDS:
        target = base + _dt.timedelta(days=_DATE_WORDS[raw.lower()])
    else:
        match = _DATE_RE.match(raw)
        if match:
            try:
                target = _dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except ValueError:
                return None, f"❌ 日期不存在：{raw}"
        else:
            match = _MONTH_DAY_RE.match(raw)
            if not match:
                return None, "❌ 日期格式不对，可用「今天 / 明天 / 2026-12-08 / 12-08」"
            try:
                target = _dt.date(base.year, int(match.group(1)), int(match.group(2)))
            except ValueError:
                return None, f"❌ 日期不存在：{raw}"

    offset = (target - base).days
    if offset < 0:
        return None, f"❌ {target.isoformat()} 已经过去了"
    if offset > max_offset:
        return None, (
            f"❌ 只能查今天或明天（{base.isoformat()} / "
            f"{(base + _dt.timedelta(days=max_offset)).isoformat()}），"
            f"站点只提供当天与第二天的场地状态"
        )
    return target.isoformat(), None


def is_pending_request(item: dict) -> bool:
    """判断 /friend 的 request 条目是否「待处理」。

    实测 request 里同时包含已处理的历史条目（flag_str="已同意"），
    待处理条目的 flag_str 含「待」或 is_wait 为真值，这里两种都认。
    """
    if not isinstance(item, dict):
        return False
    flag_str = str(item.get("flag_str") or "")
    if "待" in flag_str:
        return True
    is_wait = item.get("is_wait")
    if isinstance(is_wait, bool):
        return is_wait
    if isinstance(is_wait, str):
        return is_wait.strip().lower() in ("true", "1", "yes")
    return bool(is_wait)


def _friend_of(item: dict) -> dict:
    """好友条目可能是 {friend: {...}} 包装，也可能本身就是 player 对象。"""
    friend = item.get("friend") if isinstance(item, dict) else None
    return friend if isinstance(friend, dict) else (item if isinstance(item, dict) else {})


def find_friend_matches(keyword: str, items: list) -> list[dict]:
    """按昵称 / 拼音 / 学号匹配好友条目（大小写不敏感）。

    精确命中（昵称或学号完全相等）排在前面，其次是包含匹配；
    只返回原条目，不复制结构，方便调用方继续取 id。
    """
    raw = (keyword or "").strip().lower()
    if not raw:
        return []

    exact: list[dict] = []
    fuzzy: list[dict] = []
    seen: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        friend = _friend_of(item)
        nickname = str(friend.get("nickname") or "")
        pinyin = str(friend.get("pinyin") or "")
        salary_no = str(friend.get("salary_no") or "")
        if not (nickname or salary_no):
            continue
        key = salary_no or nickname
        if key in seen:
            continue
        if raw in (nickname.lower(), salary_no.lower()):
            seen.add(key)
            exact.append(item)
        elif raw and (raw in nickname.lower() or raw in pinyin.lower() or raw in salary_no.lower()):
            seen.add(key)
            fuzzy.append(item)
    return exact + fuzzy

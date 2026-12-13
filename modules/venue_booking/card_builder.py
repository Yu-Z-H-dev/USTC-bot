"""
场馆模块卡片构建器
=================
好友选择卡片、邀请提醒卡片、活动提醒卡片、惩罚详情卡片。
"""

import datetime as _dt
import time


# ── 通用辅助 ─────────────────────────────────

def _build_card(header_title: str, header_template: str, elements: list) -> dict:
	"""构建一张标准飞书卡片。"""
	return {
		"config": {"wide_screen_mode": True},
		"header": {
			"title": {"tag": "plain_text", "content": header_title},
			"template": header_template,
		},
		"elements": elements,
	}


def _md(text: str) -> dict:
	"""快速创建 lark_md 文本元素。"""
	return {
		"tag": "div",
		"text": {"tag": "lark_md", "content": text},
	}


def _hr() -> dict:
	return {"tag": "hr"}


def _col(weight: int, text: str) -> dict:
	"""快速创建 column_set 的一列。"""
	return {
		"tag": "column",
		"width": "weighted",
		"weight": weight,
		"vertical_align": "center",
		"elements": [
			{"tag": "div", "text": {"tag": "lark_md", "content": text}},
		],
	}


# ── 功能二：好友搜索选择卡片 ─────────────────────

def build_friend_search_card(keyword: str, results: list, *,
                              session_id: str = "") -> dict:
    """构建好友搜索结果选择卡片。

    从 friend_search API 返回的 list 中提取 friend 字段展示。
    每个候选好友一个按钮，用户点击后发送好友请求。

    数据格式参考: [{friend: {id, nickname, salary_no, ...}}, ...]
    """
    if not results:
        return _build_card(
            header_title="👥 搜索好友",
            header_template="indigo",
            elements=[
                _md(f"🔍 搜索「{keyword}」\n😢 未找到匹配的用户"),
            ],
        )

    elements = [
        _md(f"🔍 搜索「{keyword}」\n共找到 **{len(results)}** 位匹配用户，请选择要添加的好友："),
        _hr(),
    ]

    for i, item in enumerate(results):
        friend = item.get("friend", item)  # 可能是 {friend: {...}} 或直接是用户对象
        fid = str(friend.get("id", ""))
        nickname = friend.get("nickname", "未知")
        salary_no = friend.get("salary_no", "")

        display = f"**{nickname}**"
        if salary_no:
            display += f"　{salary_no}"

        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": f"{i + 1}. {display}"},
        })
        elements.append({
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": f"➕ 添加 {nickname}"},
                    "type": "primary",
                    "value": _with_session({
                        "action": "venue_add_friend",
                        "friend_id": fid,
                        "friend_nickname": nickname,
                        "friend_salary_no": salary_no,
                    }, session_id),
                },
            ],
        })

    return _build_card(
        header_title="👥 搜索好友",
        header_template="indigo",
        elements=elements,
    )


# ── 功能一：邀请通知卡片 ─────────────────────────

def build_invite_notification_card(order: dict) -> dict:
    """构建邀请通知卡片。

    当检测到有"待同伴确认"的订单时推送，展示订单信息 + 同意/拒绝按钮。
    """
    order_no = order.get("order_no", "?")
    kind_name = order.get("kind_name", "未知场馆")
    space_name = order.get("space_name", "")
    date_str = order.get("book_date_short", "")
    time_str = order.get("book_time_short", "")
    inviter = order.get("player_nickname", "某位好友")

    location = f"（{space_name}）" if space_name else ""

    content = (
        f"🏸 **{inviter}** 邀请你一起运动！\n\n"
        f"**场馆**：{kind_name}{location}\n"
        f"**日期**：{date_str}\n"
        f"**时间**：{time_str}\n"
        f"**订单号**：{order_no}"
    )

    elements = [
        _md(content),
        _hr(),
        {
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "✅ 同意"},
                    "type": "primary",
                    "value": {
                        "action": "venue_reply_invite",
                        "order_no": order_no,
                        "agree": "true",
                    },
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "❌ 拒绝"},
                    "type": "danger",
                    "value": {
                        "action": "venue_reply_invite",
                        "order_no": order_no,
                        "agree": "false",
                    },
                },
            ],
        },
    ]

    return _build_card(
        header_title="🏸 好友邀请",
        header_template="green",
        elements=elements,
    )


# ── 功能一：活动即将开始提醒卡片 ─────────────────

def build_upcoming_reminder_card(order: dict) -> dict:
    """构建活动即将开始提醒卡片（提前 30 分钟）。

    展示订单详情 + 签到说明。
    """
    order_no = order.get("order_no", "?")
    kind_name = order.get("kind_name", "未知场馆")
    space_name = order.get("space_name", "")
    date_str = order.get("book_date_short", "")
    time_str = order.get("book_time_short", "")

    location = f"（{space_name}）" if space_name else ""

    content = (
        f"⏰ **你的运动预约即将开始！**\n\n"
        f"**场馆**：{kind_name}{location}\n"
        f"**日期**：{date_str}\n"
        f"**时间**：{time_str}\n"
        f"**订单号**：{order_no}\n\n"
        f"💡 请按时到场签到，别忘了带上校园卡～"
    )

    elements = [_md(content)]

    return _build_card(
        header_title="⏰ 活动提醒",
        header_template="orange",
        elements=elements,
    )


# ── 功能三：惩罚变动通知卡片 ─────────────────

def build_penalty_change_card(new_items: list, old_count: int) -> dict:
    """构建惩罚变动通知卡片。

    当惩罚/违约记录有新增时推送通知。

    :param new_items: 新增的惩罚记录列表
    :param old_count: 上次检查时的记录数
    """
    now_count = old_count + len(new_items)
    lines = [
        f"⚠️ **惩罚记录有变动**\n",
        f"上次检查：**{old_count}** 条 → 当前：**{now_count}** 条\n",
        f"新增 **{len(new_items)}** 条：\n",
    ]
    for item in new_items:
        date = item.get("date", "?")
        kind = item.get("kind_name", "?")
        reason = item.get("reason", item.get("message", ""))
        lines.append(f"  • {date} {kind}")
        if reason:
            lines.append(f"    {reason}")

    elements = [_md("\n".join(lines))]

    return _build_card(
        header_title="⚠️ 惩罚记录变动",
        header_template="red",
        elements=elements,
    )


def build_penalty_status_card(items: list) -> dict:
    """构建惩罚详情快照卡片（用于每日报告）。"""
    if not items:
        elements = [_md("✅ 当前无惩罚/违约记录")]
        return _build_card(
            header_title="⚠️ 惩罚记录",
            header_template="green",
            elements=elements,
        )

    elements = [
        _md(f"📋 共 **{len(items)}** 条惩罚/违约记录："),
        _hr(),
    ]

    for i, item in enumerate(items, 1):
        date = item.get("date", "?")
        kind = item.get("kind_name", "?")
        reason = item.get("reason", item.get("message", ""))
        line = f"**{i}. {date}**　{kind}"
        if reason:
            line += f"\n　{reason}"
        elements.append(_md(line))

    return _build_card(
        header_title="⚠️ 惩罚记录",
        header_template="indigo",
        elements=elements,
    )


# ── 个人信息卡片 ──────────────────────────────

def build_profile_card(data: dict) -> dict:
    """构建个人信息卡片。"""
    player = data.get("player", {})
    stats = data.get("statistics", {})

    nickname = player.get("nickname", "?")
    salary_no = player.get("salary_no", "?")
    email = player.get("email", "?")
    mobile = player.get("mobile", "?")
    overflow_month = stats.get("overflow_count_month", 0)
    overflow_total = stats.get("overflow_count", 0)

    content = (
        f"👤 **{nickname}**\n\n"
        f"**学工号**：{salary_no}\n"
        f"**邮箱**：{email or '未设置'}\n"
        f"**手机**：{mobile or '未设置'}\n\n"
        f"⚠️ 本月违约：**{overflow_month}** 次\n"
        f"⚠️ 累计违约：**{overflow_total}** 次"
    )

    return _build_card(
        header_title="👤 个人信息",
        header_template="blue",
        elements=[_md(content)],
    )


# ── 交互式订单卡片 ─────────────────────────────

def build_orders_card(orders: list, title: str = "📋 我的订单", session_id: str = "") -> dict:
	"""构建交互式订单卡片。

	每个订单展示为一个独立区块（含场所、时间、地点、同伴），
	根据订单状态显示对应的操作按钮。
	最多展示前 10 条订单。

	:param session_id: 带参账密登录的会话 ID（按钮回调时携带）
	"""
	if not orders:
		return _build_card(
			header_title=title,
			header_template="blue",
			elements=[_md("暂无订单记录")],
		)

	elements = []
	for i, order in enumerate(orders[:10]):
		if i > 0:
			elements.append(_hr())

		block = _build_order_element(order)
		elements.append(block)

		actions = _build_order_actions(order, session_id=session_id)
		if actions:
			elements.append(actions)

	return _build_card(
		header_title=title,
		header_template="blue",
		elements=elements,
	)


def _build_order_element(order: dict) -> dict:
	"""构建单条订单的展示 div，含具体场地号。"""
	kind = order.get("kind_name", "?")
	date = order.get("book_date_short", "")
	time = order.get("book_time_short", "")
	space = order.get("space_name", "")
	flag = order.get("order_flag_str", "")
	is_invite = order.get("is_invite", False)

	# 状态图标
	icon_map = {
		"预约成功": "✅",
		"已取消": "❌",
		"待同伴确认": "⏳",
	}
	icon = icon_map.get(flag, "📄")

	lines = [f"{icon} **{kind}**　{date} {time}"]
	order_no = str(order.get("order_no") or "").strip()
	if order_no:
		lines.append(f"🔖 订单号：{order_no}")

	# 尝试获取具体场地号（可能在多个字段中）
	venue_detail = _extract_venue_detail(order)
	if venue_detail:
		lines.append(f"📍 {venue_detail}")
	elif space:
		lines.append(f"📍 {space}")

	# 同伴信息（API 字段 partner_list）
	partners = order.get("partner_list") or []
	if partners:
		names = []
		for p in partners if isinstance(partners, list) else []:
			if isinstance(p, dict):
				# partner_nickname 是顶层字段
				name = p.get("partner_nickname") or p.get("nickname") or p.get("name") or ""
				if name:
					names.append(name)
		if names:
			lines.append(f"👥 {'、'.join(names)}")

	# 被邀请提示
	if is_invite:
		inviter = order.get("player_nickname", "某位好友")
		lines.append(f"💬 {inviter} 邀请你参加")
	elif flag == "待同伴确认" and partners:
		# 自己发起的订单，同伴尚未确认
		lines.append("⏳ 等待同伴确认中...")
	elif flag == "预约成功" and partners:
		# 自己发起的订单，同伴已确认
		lines.append("✅ 同伴已确认")

	return _md("\n".join(lines))


def _extract_venue_detail(order: dict) -> str | None:
	"""从订单中提取具体场地信息。

	API 返回字段确认：
	- space_name: 建筑名（如"东区羽毛球馆"）
	- book_block_data: 场地块数据（含场地名如"5号"）
	- partner_list: 同伴列表
	"""
	space = order.get("space_name", "") or ""

	# 来源 1: book_block_data — 可预订的场地块数组
	# 格式: [{"id": 10, "sn": "5", "name": "5号", ...}, ...]
	block_data = order.get("book_block_data") or []
	if block_data and isinstance(block_data, list):
		sn_list = []
		for b in block_data:
			if isinstance(b, dict):
				# 场地名：可能是 "5"/"5号"/"5号场" 等
				name = b.get("name") or b.get("venue_name") or ""
				if not name:
					sn = b.get("sn") or b.get("venue_sn") or ""
					if sn:
						name = f"{sn}号场" if sn.isdigit() else sn
				if name:
					sn_list.append(name)

		# 来源 2: book_block — 原始块编号
		if not sn_list:
			block_raw = order.get("book_block", "")
			if block_raw:
				block_raw = str(block_raw)
				sn_list.append(f"{block_raw}号场" if block_raw.isdigit() else block_raw)

		if sn_list:
			if space:
				return f"{space} · {'、'.join(sn_list)}"
			return "、".join(sn_list)

	# 来源 3: book_block — 直接的块编号
	block_raw = order.get("book_block", "")
	if block_raw:
		block_raw = str(block_raw)
		label = f"{block_raw}号场" if block_raw.isdigit() else block_raw
		return f"{space} · {label}" if space else label

	# 兜底：至少显示建筑名
	if space:
		return space

	return None


_MAX_PARTNERS = 3


def _order_start_ts(order: dict) -> float | None:
	"""订单开始时间戳（秒）。优先 start_at，否则用 book_date + book_time_short 拼。"""
	start = order.get("start_at")
	if start:
		try:
			return float(start)
		except (TypeError, ValueError):
			pass
	book_date = order.get("book_date")
	time_text = str(order.get("book_time_short") or "")
	if not book_date or "-" not in time_text:
		return None
	try:
		hour, minute = [int(x) for x in time_text.split("-")[0].strip().split(":")[:2]]
		base = _dt.datetime.fromtimestamp(float(book_date))
		return base.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()
	except (TypeError, ValueError, OSError):
		return None


def _order_is_invitable(order: dict, now: float | None = None) -> bool:
	"""判断订单当前是否应显示「邀请好友」。

	服务端列表里的 can_invite 实测恒为 false（2026-12-07，即使小程序里能邀请），
	所以不能只看它。这里按小程序的实际可邀请条件兜底：
	  - 自己的订单（不是别人邀请我的）；
	  - 预约成功 / 待同伴确认；
	  - 还没开始；
	  - 同伴未满 3 人（同一人重复记录只算一个）。
	can_invite=true 时直接放行（保留服务端未来修正的优先级）。
	"""
	if order.get("can_invite") is True:
		return True
	if str(order.get("can_invite")).lower() in ("true", "1"):
		return True
	if order.get("is_invite"):
		return False
	if str(order.get("order_flag_str") or "") not in ("预约成功", "待同伴确认"):
		return False

	start = _order_start_ts(order)
	if start is None or start <= (now if now is not None else time.time()):
		return False

	partners = order.get("partner_list") or []
	seen: set[str] = set()
	for item in partners if isinstance(partners, list) else []:
		if not isinstance(item, dict):
			continue
		pid = item.get("partner_uid")
		if not pid:
			partner = item.get("partner")
			pid = partner.get("id") if isinstance(partner, dict) else item.get("id")
		if pid is not None:
			seen.add(str(pid))
	if len(seen) >= _MAX_PARTNERS:
		return False
	return True


def _build_order_actions(order: dict, session_id: str = "") -> dict | None:
	"""根据订单状态和 API 权限字段构建操作按钮。

	:param session_id: 带参账密登录的会话 ID，非空时写入按钮 value
	"""
	order_no = order.get("order_no", "")
	can_cancel = order.get("can_cancel", False)
	can_delete = order.get("can_delete", False)
	can_agree = order.get("can_agree", False)
	can_quit = order.get("can_quit", False)
	invitable = _order_is_invitable(order)
	is_invite = order.get("is_invite", False)

	def _add_session(value: dict) -> dict:
		if session_id:
			value["session_id"] = session_id
		return value

	# 被邀请 + 可同意：只能同意/拒绝，不显示邀请按钮
	if is_invite and can_agree:
		return {
			"tag": "action",
			"actions": [
				{
					"tag": "button",
					"text": {"tag": "plain_text", "content": "✅ 同意参加"},
					"type": "primary",
					"value": _add_session({
						"action": "venue_reply_invite",
						"order_no": order_no,
						"agree": "true",
					}),
				},
				{
					"tag": "button",
					"text": {"tag": "plain_text", "content": "❌ 残忍拒绝"},
					"type": "danger",
					"value": _add_session({
						"action": "venue_reply_invite",
						"order_no": order_no,
						"agree": "false",
					}),
				},
			],
		}

	buttons: list[dict] = []

	# 可邀请 → 打开「全部好友」选择卡片（可连续点多个好友）
	if invitable:
		buttons.append({
			"tag": "button",
			"text": {"tag": "plain_text", "content": "👥 邀请好友"},
			"type": "primary",
			"value": _add_session({
				"action": "venue_pick_friends",
				"order_no": order_no,
				"kind_name": order.get("kind_name", ""),
				"book_date_short": order.get("book_date_short", ""),
				"book_time_short": order.get("book_time_short", ""),
				"space_name": order.get("space_name", ""),
			}),
		})

	if can_cancel:
		buttons.append({
			"tag": "button",
			"text": {"tag": "plain_text", "content": "🗑 取消预约"},
			"type": "danger",
			"value": _add_session({
				"action": "venue_cancel_order",
				"order_no": order_no,
			}),
		})

	if can_quit:
		buttons.append({
			"tag": "button",
			"text": {"tag": "plain_text", "content": "🚪 放弃参加"},
			"type": "danger",
			"value": _add_session({
				"action": "venue_quit_order",
				"order_no": order_no,
			}),
		})

	if can_delete:
		buttons.append({
			"tag": "button",
			"text": {"tag": "plain_text", "content": "🗑 删除记录"},
			"type": "default",
			"value": _add_session({
				"action": "venue_delete_order",
				"order_no": order_no,
			}),
		})

	if not buttons:
		return None
	return {"tag": "action", "actions": buttons}


# ── 好友列表卡片（column_set 表格） ───────────

def build_friends_card(friends: list, requests: list | None = None, *,
                       session_id: str = "") -> dict:
	"""构建好友列表卡片（column_set 表格 + 待处理申请区）。

	requests 只放「待处理」的申请（过滤在 validation.is_pending_request 里做），
	每条给同意/拒绝按钮；好友表格保持原有三列不变。
	"""
	elements: list[dict] = []

	if requests:
		elements.append(_md(f"📨 待处理好友申请 **{len(requests)}** 条"))
		for item in requests:
			applicant = item.get("request_user") or item.get("friend") or {}
			if not isinstance(applicant, dict):
				applicant = {}
			nickname = applicant.get("nickname") or "未知用户"
			salary_no = applicant.get("salary_no") or ""
			when = item.get("created_at_str") or ""

			lines = [f"👤 **{nickname}**" + (f"（{salary_no}）" if salary_no else "")]
			if when:
				lines.append(f"　申请时间：{when}")
			elements.append(_md("\n".join(lines)))

			request_id = str(item.get("id", ""))
			if request_id:
				elements.append({
					"tag": "action",
					"actions": [
						{
							"tag": "button",
							"text": {"tag": "plain_text", "content": "✅ 同意"},
							"type": "primary",
							"value": _with_session({
								"action": "venue_friend_accept",
								"request_id": request_id,
								"friend_nickname": nickname,
							}, session_id),
						},
						{
							"tag": "button",
							"text": {"tag": "plain_text", "content": "❌ 拒绝"},
							"type": "danger",
							"value": _with_session({
								"action": "venue_friend_reject",
								"request_id": request_id,
								"friend_nickname": nickname,
							}, session_id),
						},
					],
				})
		elements.append(_hr())

	elements.append(_md(f"共 **{len(friends)}** 位好友："))
	elements.append(_hr())

	# 表头
	elements.append({
		"tag": "column_set",
		"flex_mode": "none",
		"background_style": "grey",
		"columns": [
			_col(5, "**好友**"),
			_col(5, "**学号**"),
			_col(3, "**成为好友**"),
		],
	})

	if not friends:
		elements.append(_md("（还没有好友，用 /sport_addfriend 搜索添加）"))

	for item in friends:
		friend = item.get("friend", item)
		nickname = friend.get("nickname", "?")
		salary_no = friend.get("salary_no", "")
		recent = item.get("recent", item.get("last_order_at_str", ""))
		# "已成为好友313天" → "313天"
		if recent.startswith("已成为好友"):
			recent = recent[5:]

		elements.append({
			"tag": "column_set",
			"flex_mode": "none",
			"columns": [
				_col(5, nickname),
				_col(5, salary_no or "—"),
				_col(3, recent or "—"),
			],
		})

	elements.append(_hr())
	elements.append(_md("删除好友：/sport_friend_del <昵称或学号>（会先出确认卡片）"))

	return _build_card(
		header_title="👥 好友列表",
		header_template="blue",
		elements=elements,
	)

# ── 2026-12 新增：统计 / 邀请同伴 / 资料修改 / 删除好友确认 ───────

def _with_session(value: dict, session_id: str = "") -> dict:
	"""按钮 value 里带上 session_id（-u 指定账号时用来恢复对应登录态）。"""
	if session_id:
		value["session_id"] = session_id
	return value


def _num(value) -> float | None:
	"""把接口里的字符串数字转成 float；转不了返回 None（不猜）。"""
	try:
		return float(str(value).strip())
	except (TypeError, ValueError):
		return None


def _fmt_minutes(minutes: float) -> str:
	"""分钟 → 「1 小时 5 分钟」；0 → 「0 分钟」。"""
	total = int(round(minutes))
	if total <= 0:
		return "0 分钟"
	hours, mins = divmod(total, 60)
	parts = []
	if hours:
		parts.append(f"{hours} 小时")
	if mins:
		parts.append(f"{mins} 分钟")
	return " ".join(parts) or "0 分钟"


def _fmt_compare(now: float | None, pre: float | None, unit: str) -> str:
	"""主数值 + 上期对比后缀（没有上期数据就不显示）。"""
	if now is None:
		return "—"
	if unit == "minutes":
		text = _fmt_minutes(now)
		if pre is not None and pre > 0 and abs(pre - now) >= 0.5:
			return f"{text}（上期 {_fmt_minutes(pre)}）"
		return text
	text = f"{int(round(now))}{unit}"
	if pre is not None and pre > 0 and abs(pre - now) >= 0.5:
		return f"{text}（上期 {int(round(pre))}{unit}）"
	return text


def build_stats_card(data: dict, *, scene_label: str = "本月",
                     sport_label: str = "", sport_filter: str = "") -> dict:
	"""构建运动统计卡片。

	对应 client.chart()（GET /chart）的返回结构（2026-12-07 本地实测）：

	    {"sports_event": "swimming", "sport_name": "游泳馆",
	     "total_minutes_now": "0", "total_days_now": "0", "total_kcal_now": "0",
	     "total_minutes_pre": "0", "total_days_pre": "0", "total_kcal_pre": "0",
	     "detail_data": [],
	     "sport_pie": [{"kind": "网球场", "count_day": "5",
	                    "count_order": "6", "sum_book_long": "18000"}]}

	sport_pie[].sum_book_long 是**秒**，展示时换算成分钟。
	字段缺失或为空就明确说「没有记录」，不编数据。
	"""
	data = data or {}

	subtitle = f"📊 **{scene_label}** 运动统计"
	if sport_label:
		subtitle += f"　·　项目：{sport_label}"

	lines = [subtitle]

	pie = [row for row in (data.get("sport_pie") or []) if isinstance(row, dict)]
	# /chart 不支持按项目过滤（sport_event 非空会 9991），单项筛选在本地做。
	if sport_filter:
		pie = [row for row in pie if str(row.get("kind") or "") == sport_filter]

	if pie:
		# /chart 顶部的 total_* 实测固定是 0（默认项目游泳馆），
		# 真正可用的数据在 sport_pie 里；这里按分项目合计，并明确标注口径。
		total_seconds = sum(
			(_num(row.get("sum_book_long")) or 0.0) for row in pie
		)
		total_days = sum((_num(row.get("count_day")) or 0.0) for row in pie)
		total_orders = sum((_num(row.get("count_order")) or 0.0) for row in pie)
		lines.append(f"⏱ 时长：{_fmt_minutes(total_seconds / 60)}（分项目合计）")
		lines.append(
			f"📅 项次天数：{int(round(total_days))} 天 · 共 {int(round(total_orders))} 次"
		)
		kcal = _num(data.get("total_kcal_now"))
		if kcal:
			lines.append(f"🔥 消耗：{int(round(kcal))} 千卡")
		else:
			lines.append("🔥 消耗：—（接口未返回分项消耗）")
	else:
		lines.append("⏱ 时长：" + _fmt_compare(
			_num(data.get("total_minutes_now")), _num(data.get("total_minutes_pre")), "minutes"))
		lines.append("📅 天数：" + _fmt_compare(
			_num(data.get("total_days_now")), _num(data.get("total_days_pre")), " 天"))
		lines.append("🔥 消耗：" + _fmt_compare(
			_num(data.get("total_kcal_now")), _num(data.get("total_kcal_pre")), " 千卡"))

	if pie:
		def _weight(row: dict) -> float:
			return _num(row.get("sum_book_long")) or _num(row.get("count_day")) or 0.0

		pie = sorted(pie, key=_weight, reverse=True)[:8]
		lines.append("")
		lines.append(f"**分项目（{scene_label}）**")
		for row in pie:
			kind = row.get("kind") or row.get("kind_name") or "未知项目"
			count_day = _num(row.get("count_day")) or 0
			count_order = _num(row.get("count_order")) or 0
			seconds = _num(row.get("sum_book_long"))
			parts = [f"{int(round(count_day))} 天", f"{int(round(count_order))} 次"]
			if seconds is not None:
				parts.append(_fmt_minutes(seconds / 60))
			lines.append(f"• {kind}：" + " · ".join(parts))
	else:
		lines.append("")
		lines.append(f"（{scene_label}还没有运动记录）")

	lines.append("")
	lines.append("口径：/sport_stats -s week|month|year|total，加 -t 羽毛球 只看单项")

	return _build_card(
		header_title="📊 运动统计",
		header_template="turquoise",
		elements=[_md(subtitle), _hr(), _md("\n".join(lines[1:]))],
	)


def _order_summary(order: dict) -> str:
	"""订单的一行摘要（场馆 · 日期 · 时间）。"""
	kind = order.get("kind_name") or order.get("kind_tag") or "未知场馆"
	date_str = order.get("book_date_short") or order.get("book_date_str") or ""
	time_str = order.get("book_time_short") or ""
	space = order.get("space_name") or ""
	head = " · ".join(x for x in (kind, date_str, time_str) if x)
	if space:
		head += f"（{space}）"
	return head or "（订单信息不可用）"


def build_invite_friends_card(order: dict, friends: list, *,
                              session_id: str = "") -> dict:
	"""订单卡片点「邀请好友」后展示的全部好友选择卡片。

	每个好友一个独立的「邀请」按钮；点击只发一次邀请，卡片本身不消费状态，
	因此可以连续点多个好友（不会因为一次操作让卡片失效）。
	"""
	order = order or {}
	order_no = str(order.get("order_no") or "").strip() or "?"
	elements = [
		_md(f"**订单**：{_order_summary(order)}\n**订单号**：{order_no}"),
		_hr(),
	]

	valid = []
	for item in friends or []:
		friend = item.get("friend") if isinstance(item, dict) else None
		if not isinstance(friend, dict):
			friend = item if isinstance(item, dict) else {}
		fid = str(friend.get("id") or "")
		if not fid:
			continue
		valid.append((fid, friend))

	if not valid:
		elements.append(_md("👥 你的好友列表为空；先用 /sport_addfriend 搜索并添加好友。"))
		return _build_card(
			header_title=f"👥 邀请好友 · {order_no}",
			header_template="indigo",
			elements=elements,
		)

	elements.append(_md(
		f"共 **{len(valid)}** 位好友。点击「邀请」立即发送请求；"
		"这张卡片不会关闭，可以继续邀请其他好友。"
	))
	elements.append(_hr())

	for fid, friend in valid:
		nickname = str(friend.get("nickname") or "未知好友")
		salary_no = str(friend.get("salary_no") or "")
		display = f"**{nickname}**"
		if salary_no:
			display += f"　{salary_no}"
		elements.append(_md(display))
		elements.append({
			"tag": "action",
			"actions": [{
				"tag": "button",
				"text": {"tag": "plain_text", "content": f"➕ 邀请 {nickname}"},
				"type": "primary",
				"value": _with_session({
					"action": "venue_invite_friend",
					"order_no": order_no,
					"player_id": fid,
					"player_nickname": nickname,
					"player_salary_no": salary_no,
					"player_avatar": str(friend.get("avatar") or ""),
				}, session_id),
			}],
		})

	return _build_card(
		header_title=f"👥 邀请好友 · {order_no}",
		header_template="indigo",
		elements=elements,
	)


def build_invite_confirm_card(order: dict, friend: dict, *,
                              session_id: str = "") -> dict:
	"""邀请同伴的二次确认卡片（点「确认邀请」才真正发请求）。"""
	order = order or {}
	friend = friend or {}
	order_no = order.get("order_no", "?")
	nickname = friend.get("nickname") or "该好友"
	salary_no = friend.get("salary_no") or ""

	lines = [
		"🏸 **确认邀请好友一起运动？**",
		"",
		f"**订单**：{_order_summary(order)}",
		f"**订单号**：{order_no}",
		f"**好友**：{nickname}" + (f"（{salary_no}）" if salary_no else ""),
		"",
		"⚠️ 确认后会立即给对方发送邀请；对方同意后预约才算共享成功。",
	]
	if not _order_is_invitable(order):
		lines.append("⚠️ 该订单按当前状态/时间可能已不可邀请，服务端可能会拒绝。")

	return _build_card(
		header_title="🏸 邀请同伴",
		header_template="orange",
		elements=[
			_md("\n".join(lines)),
			{
				"tag": "action",
				"actions": [
					{
						"tag": "button",
						"text": {"tag": "plain_text", "content": "✅ 确认邀请"},
						"type": "primary",
						"value": _with_session({
							"action": "venue_invite_partner",
							"order_no": order_no,
							"player_id": str(friend.get("id", "")),
							"player_nickname": nickname,
							"player_salary_no": salary_no,
							"player_avatar": str(friend.get("avatar", "")),
						}, session_id),
					},
					{
						"tag": "button",
						"text": {"tag": "plain_text", "content": "✖ 取消"},
						"type": "default",
						"value": {"action": "venue_cancel"},
					},
				],
			},
		],
	)


def build_invite_candidates_card(order: dict, matches: list, *,
                                 session_id: str = "") -> dict:
	"""好友关键字命中多人时的候选卡片：每位好友一个「邀请 TA」按钮。"""
	order = order or {}
	order_no = order.get("order_no", "?")
	elements: list[dict] = [
		_md(f"🏸 选择要邀请的好友\n\n**订单**：{_order_summary(order)}\n"
		    f"**订单号**：{order_no}\n匹配到 **{len(matches)}** 位好友："),
		_hr(),
	]

	for item in matches:
		friend = item.get("friend", item) if isinstance(item, dict) else {}
		if not isinstance(friend, dict):
			friend = {}
		nickname = friend.get("nickname") or "未知"
		salary_no = friend.get("salary_no") or ""
		elements.append(_md(f"👤 **{nickname}**" + (f"（{salary_no}）" if salary_no else "")))
		elements.append({
			"tag": "action",
			"actions": [
				{
					"tag": "button",
					"text": {"tag": "plain_text", "content": f"邀请 {nickname}"},
					"type": "primary",
					"value": _with_session({
						"action": "venue_invite_partner",
						"order_no": order_no,
						"player_id": str(friend.get("id", "")),
						"player_nickname": nickname,
						"player_salary_no": salary_no,
						"player_avatar": str(friend.get("avatar", "")),
					}, session_id),
				},
			],
		})

	return _build_card(
		header_title="🏸 邀请同伴",
		header_template="orange",
		elements=elements,
	)


def build_update_confirm_card(field: str, label: str, value_display: str,
                              *, submit_value: str | None = None,
                              session_id: str = "") -> dict:
	"""修改个人资料的二次确认卡片。

	value_display 是卡片上展示的值（手机号等已脱敏）；
	submit_value 放按钮里真正提交的值（缺省同 value_display）。
	两者分开，避免「展示脱敏 → 提交也脱敏」的把值改坏。
	"""
	payload = value_display if submit_value is None else submit_value
	lines = [
		"✏️ **确认修改场馆资料？**",
		"",
		f"**字段**：{label or field}",
		f"**新值**：{value_display}",
		"",
		"⚠️ 确认后会立即提交到场馆系统，旧值不保留。",
	]

	return _build_card(
		header_title="✏️ 修改资料",
		header_template="orange",
		elements=[
			_md("\n".join(lines)),
			{
				"tag": "action",
				"actions": [
					{
						"tag": "button",
						"text": {"tag": "plain_text", "content": "✅ 确认修改"},
						"type": "primary",
						"value": _with_session({
							"action": "venue_my_update",
							"field": field,
							"value": payload,
						}, session_id),
					},
					{
						"tag": "button",
						"text": {"tag": "plain_text", "content": "✖ 取消"},
						"type": "default",
						"value": {"action": "venue_cancel"},
					},
				],
			},
		],
	)


def build_friend_delete_confirm_card(friend: dict, *,
                                     session_id: str = "") -> dict:
	"""删除好友的二次确认卡片。

	⚠️ 路径里的 id 有两种可能（关系记录 id / 玩家 id），见
	__init__._handle_friend_delete_card 的注释：卡片把两个 id 都带上，由
	handler 决定用哪个，并在删除后回读好友列表核对「消失的是不是这个人」。
	"""
	friend = friend or {}
	nickname = friend.get("nickname") or "该好友"
	salary_no = friend.get("salary_no") or ""

	lines = [
		"🗑 **确认删除好友？**",
		"",
		f"**好友**：{nickname}" + (f"（{salary_no}）" if salary_no else ""),
		"",
		"⚠️ 删除后需要对方重新同意才能恢复好友关系；历史订单和惩罚记录不受影响。",
	]

	return _build_card(
		header_title="🗑 删除好友",
		header_template="red",
		elements=[
			_md("\n".join(lines)),
			{
				"tag": "action",
				"actions": [
					{
						"tag": "button",
						"text": {"tag": "plain_text", "content": "🗑 确认删除"},
						"type": "danger",
						"value": _with_session({
							"action": "venue_friend_delete",
							"relation_id": str(friend.get("relation_id", "")),
							"player_id": str(friend.get("player_id", "")),
							"friend_nickname": nickname,
							"friend_salary_no": salary_no,
						}, session_id),
					},
					{
						"tag": "button",
						"text": {"tag": "plain_text", "content": "✖ 取消"},
						"type": "default",
						"value": {"action": "venue_cancel"},
					},
				],
			},
		],
	)

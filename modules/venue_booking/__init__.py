"""
场馆与运动模块
=============
整合 USTC_Venue_Booking_cli，提供飞书交互式场馆服务。

命令列表：
  /sport_me                              — 个人信息
  /sport_orders [学号]                   — 订单列表（支持指定账号）
  /sport_addfriend <名字>                — 搜索好友
  /sport_punish                          — 惩罚详情
  /sport_friends                         — 好友列表 + 待处理申请（同意/拒绝按钮）

2026-12 新增（写操作都必须先出确认卡片）：
  /sport_stats [-s 口径] [-t 项目]       — 运动统计（/chart，只读）
  /sport_invite <订单号> <好友>          — 邀请同伴（写，确认卡片 → /order/invite）
  /sport_friend_del <好友>               — 删除好友（写，确认卡片 → /friend/delete）
  /sport_update <字段> <新值>            — 改资料（写，白名单 + 确认卡片 → /my/update）

也支持空格输入：/sport me 等价于 /sport_me
带学号时支持所有命令：/sport_me PB1234、/sport_orders PB1234 等（密码从 config.yaml 读取）

后台自动功能（D1-D3，由 config.yaml 的 venue_booking.enabled 控制）：
  - 每 5 分钟扫描邀请，推送邀请卡片（同意/拒绝）
  - 每 5 分钟扫描即将开始的活动，提前 30 分钟提醒
  - 每天 12:00 检查惩罚记录变动
"""

import asyncio
import json
import uuid
from pathlib import Path

from src.context import AppContext
from src.router import CommandHandler, RouteRegistry
from src.utils.logger import get_logger

from . import validation
from .card_builder import (
	build_friend_delete_confirm_card,
	build_friend_search_card,
	build_friends_card,
	build_invite_candidates_card,
	build_invite_confirm_card,
	build_invite_friends_card,
	build_profile_card,
	build_orders_card,
	build_penalty_status_card,
	build_stats_card,
	build_update_confirm_card,
)
from .client_wrapper import VenueClientWrapper, get_venue_client, set_failure_notifier
from .scheduler import get_scheduler

logger = get_logger("module.venue")

_bot = None
_auth = None

# 带参账密登录的 session 缓存：session_id → token+open_id 文件路径
_VENUE_SESSIONS_DIR = Path(__file__).parent.parent.parent / "config" / "venue_sessions"
_venue_sessions: dict[str, str] = {}  # session_id → session file path


def set_bot(bot) -> None:
    """注入 bot 引用（调度器启动由 register() 中的 auto-start 控制）。"""
    global _bot
    _bot = bot
    set_failure_notifier(_notify_refresh_paused)


async def _notify_refresh_paused(failures: int, message: str) -> None:
    """token 重获连续失败触发熔断时通知用户（同一故障期内有节流，见 client_wrapper）。"""
    if _bot is None:
        return
    await _bot.send_text(
        f"⚠️ 场馆 token 自动重获连续失败 {failures} 次，已暂停重试 30 分钟。\n"
        f"原因：{message}\n"
        f"期间场馆相关查询/提醒会自动跳过，恢复后继续。"
    )


def _init_from_ctx(ctx: AppContext = None) -> None:
    """从 AppContext 设置 _auth（bot 在 bot 创建后通过 set_bot 注入）。"""
    global _auth
    if ctx is None:
        from src.context import get_context
        ctx = get_context()
    if ctx.auth:
        _auth = ctx.auth


def get_card_action_handler():
	return _on_venue_card_action


# ── 卡片交互处理 ──────────────────────────────

async def _on_venue_card_action(action_value: dict, open_message_id: str, operator_open_id: str = "") -> dict:
	action = action_value.get("action")

	if action == "venue_add_friend":
		return await _handle_add_friend_card(action_value)
	elif action == "venue_reply_invite":
		return await _handle_reply_invite_card(action_value)
	elif action == "venue_cancel_order":
		return await _handle_cancel_order_card(action_value)
	elif action == "venue_delete_order":
		return await _handle_delete_order_card(action_value)
	elif action == "venue_quit_order":
		return await _handle_quit_order_card(action_value)
	elif action == "venue_friend_accept":
		return await _handle_friend_request_card(action_value, agree=True)
	elif action == "venue_friend_reject":
		return await _handle_friend_request_card(action_value, agree=False)
	elif action == "venue_friend_delete":
		return await _handle_friend_delete_card(action_value)
	elif action == "venue_invite_partner":
		return await _handle_invite_partner_card(action_value)
	elif action == "venue_pick_friends":
		return await _handle_pick_friends_card(action_value)
	elif action == "venue_invite_friend":
		return await _handle_invite_friend_card(action_value)
	elif action == "venue_my_update":
		return await _handle_my_update_card(action_value)
	elif action == "venue_cancel":
		return {"toast": {"type": "info", "content": "已取消，未做任何修改"}}
	else:
		return {"toast": {"type": "info", "content": "未知操作"}}


async def _get_client_for_action(action_value: dict):
	"""获取场馆客户端：如果 action 携带 session_id 则从缓存恢复，否则走全局账号。"""
	session_id = action_value.get("session_id", "")
	if session_id:
		token, open_id, username = _load_venue_session(session_id)
		if token and open_id:
			client = VenueClientWrapper(
				token=token, open_id=open_id, username=username
			)
			await client._login()
			return client
	return await get_venue_client()


def _remove_file_silently(path: str) -> None:
	try:
		Path(path).unlink(missing_ok=True)
	except OSError:
		logger.debug("清理 venue session 文件失败 path=%s", path, exc_info=True)


def _save_venue_session(
	session_id: str, token: str, open_id: str, username: str = ""
) -> str:
	"""持久化 token+open_id（及所属学号）到文件，返回文件路径。"""
	_VENUE_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
	data = {"token": token, "open_id": open_id, "username": username}
	path = _VENUE_SESSIONS_DIR / f"{session_id}.json"
	path.write_text(json.dumps(data, ensure_ascii=False, indent=1))
	_venue_sessions[session_id] = str(path)
	return str(path)


def _load_venue_session(
	session_id: str,
) -> tuple[str | None, str | None, str | None]:
	"""从持久化文件恢复 token+open_id+username；失败返回 (None, None, None)。"""
	path = _venue_sessions.get(session_id)
	if not path:
		return None, None, None
	try:
		data = json.loads(Path(path).read_text(encoding="utf-8"))
		return data.get("token"), data.get("open_id"), data.get("username")
	except (json.JSONDecodeError, OSError):
		return None, None, None


def _pop_venue_session(session_id: str) -> None:
	"""清理单个 session。"""
	path = _venue_sessions.pop(session_id, None)
	if path:
		_remove_file_silently(path)


def _resolve_venue_account(
	args: list[str], *, allow_bare: bool = True
) -> tuple[object | None, list[str], str | None]:
	"""从命令参数解析账号；密码从 config.yaml 读取，不需要用户输入。

	返回 (account, 剩余参数, 错误文案)。account=None 表示走默认账号。
	"""
	from src.accounts import split_account_arg

	return split_account_arg(args, allow_bare=allow_bare)


async def _login_and_get_client(username: str, password: str, session_id: str) -> VenueClientWrapper:
	"""CAS 账密登录 → 换 sport token → 持久化 session → 返回 VenueClientWrapper。

	登录重试与错误分类由账密后端（src/credential_auth）负责（默认 3×5s）；
	发布版未打包账密后端时收到 FeatureNotAvailable 提示。
	"""
	from src.sessions import FeatureNotAvailable
	from .token_refresher import refresh_sport_token_by_password

	try:
		token_data = await refresh_sport_token_by_password(username, password)
	except FeatureNotAvailable as e:
		err_msg = f"❌ {e}"
		logger.warning(err_msg)
		if _bot:
			await _bot.send_text(err_msg)
		raise
	except Exception as e:
		err_msg = f"❌ 场馆账密登录失败: {e}"
		logger.error(err_msg)
		if _bot:
			await _bot.send_text(err_msg)
		raise

	_save_venue_session(
		session_id, token_data["token"], token_data["open_id"], username
	)
	client = VenueClientWrapper(
		token=token_data["token"], open_id=token_data["open_id"], username=username
	)
	await client._login()
	return client


async def _get_venue_client_for_handler(account, session_id: str | None = None) -> VenueClientWrapper:
	"""Handler 通用客户端获取：指定账号则走账密登录，否则用全局单例。"""
	if account is None:
		if session_id:
			return await _get_client_for_action({"session_id": session_id})
		return await get_venue_client()
	return await _login_and_get_client(
		account.username, account.password, session_id or str(uuid.uuid4())
	)


async def _handle_add_friend_card(action_value: dict) -> dict:
	fid = action_value.get("friend_id")
	nickname = action_value.get("friend_nickname", "?")
	player = {
		"id": int(fid),
		"nickname": nickname,
		"salary_no": action_value.get("friend_salary_no", ""),
	}
	if not fid:
		return {"toast": {"type": "error", "content": "无效的好友信息"}}
	try:
		client = await _get_client_for_action(action_value)
		result = await client.friend_request(player)
		if result.get("code") == 0:
			return {"toast": {"type": "success", "content": f"好友请求已发送给 {nickname}"}}
		else:
			return {"toast": {"type": "error", "content": f"添加失败: {result.get('message', '未知错误')}"}}
	except Exception as e:
		logger.error(f"添加好友失败: {e}")
		return {"toast": {"type": "error", "content": f"添加失败: {str(e)[:50]}"}}


async def _handle_reply_invite_card(action_value: dict) -> dict:
	order_no = action_value.get("order_no")
	agree = action_value.get("agree") == "true"
	if not order_no:
		return {"toast": {"type": "error", "content": "无效的订单信息"}}
	try:
		client = await _get_client_for_action(action_value)
		result = await client.join_order(order_no, agree)
		if result.get("code") == 0:
			if _bot:
				asyncio.create_task(_send_invite_reply_notification(order_no, agree))
			return {"toast": {"type": "success", "content": f"已{'同意' if agree else '拒绝'}邀请"}}
		else:
			msg = result.get("message", "未知错误")
			if any(kw in msg for kw in ("已变更", "已失效", "已取消")):
				return {"toast": {"type": "info", "content": "订单状态已更新，请刷新（/sport orders）"}}
			return {"toast": {"type": "error", "content": f"操作失败: {msg[:50]}"}}
	except Exception as e:
		logger.error(f"回复邀请失败: {e}")
		return {"toast": {"type": "error", "content": f"操作失败: {str(e)[:50]}"}}


async def _send_invite_reply_notification(order_no: str, agreed: bool) -> None:
    if not _bot:
        return
    try:
        client = await get_venue_client()
        result = await client.order_result(order_no)
        # order_result 可能返回 list（如 [orders]）或 dict
        data = result.get("data", result) if isinstance(result, dict) else result[0] if result else {}
        if isinstance(data, dict) and "kind_name" in data:
            kind = data.get("kind_name", "场馆")
            date = data.get("book_date_short", "")
            time = data.get("book_time_short", "")
        else:
            kind = "场馆"
            date = ""
            time = ""
        text = f"✅ 已同意邀请\n**{kind}** {date} {time}\n订单号: {order_no}" if agreed else \
               f"❌ 已拒绝邀请\n**{kind}** {date} {time}\n订单号: {order_no}"
        await _bot.send_text(text)
    except Exception as e:
        logger.error(f"发送邀请回复通知失败: {e}")


# ── 取消订单 ────────────────────────────────

async def _handle_cancel_order_card(action_value: dict) -> dict:
    """处理取消预约按钮点击。"""
    order_no = action_value.get("order_no")
    if not order_no:
        return {"toast": {"type": "error", "content": "无效的订单信息"}}
    try:
        client = await _get_client_for_action(action_value)
        result = await client.cancel_order(order_no)
        if result.get("code") == 0:
            if _bot:
                asyncio.create_task(_send_cancel_notification(order_no, action_value))
            return {"toast": {"type": "success", "content": "已取消预约"}}
        else:
            msg = result.get("message", "未知错误")
            # 如果错误信息提示已取消/已删除等也算成功
            if any(kw in msg for kw in ("已取消", "已删除", "已失效")):
                return {"toast": {"type": "success", "content": "该订单已取消"}}
            return {"toast": {"type": "error", "content": f"取消失败: {msg[:50]}"}}
    except Exception as e:
        logger.error(f"取消订单失败: {e}")
        return {"toast": {"type": "error", "content": f"取消失败: {str(e)[:50]}"}}


async def _send_cancel_notification(order_no: str, action_value: dict | None = None) -> None:
    """取消成功后发一条纯文本确认通知。"""
    if not _bot:
        return
    try:
        if action_value:
            client = await _get_client_for_action(action_value)
        else:
            client = await get_venue_client()
        result = await client.order_result(order_no)
        # order_result 可能返回 list（如 [orders]）或 dict
        data = result.get("data", result) if isinstance(result, dict) else result[0] if result else {}
        kind = data.get("kind_name", "场馆") if isinstance(data, dict) else "场馆"
        date = data.get("book_date_short", "") if isinstance(data, dict) else ""
        time = data.get("book_time_short", "") if isinstance(data, dict) else ""
        space = data.get("space_name", "") if isinstance(data, dict) else ""
        # 提取具体场地号（如 "5号场"）
        block_data = (data.get("book_block_data") or []) if isinstance(data, dict) else []
        if block_data and isinstance(block_data, list):
            sn_list = [b.get("name") or f"{b.get('sn', '')}号场" for b in block_data if isinstance(b, dict)]
            venue_str = f"{kind} {space} {'、'.join(sn_list)}" if sn_list else f"{kind} {space}"
        else:
            venue_str = f"{kind} {space}" if space else kind
        parts = [f"🗑 已取消预约：{venue_str.strip()}"]
        if date or time:
            parts.append(f"时间：{date} {time}".strip())
        parts.append(f"订单号：{order_no}")
        await _bot.send_text("\n".join(parts))
    except Exception as e:
        logger.error(f"发送取消通知失败: {e}")


async def _handle_delete_order_card(action_value: dict) -> dict:
    """处理删除记录按钮点击。"""
    order_no = action_value.get("order_no")
    if not order_no:
        return {"toast": {"type": "error", "content": "无效的订单信息"}}
    try:
        client = await _get_client_for_action(action_value)
        result = await client.delete_order(order_no)
        if result.get("code") == 0:
            return {"toast": {"type": "success", "content": "已删除记录"}}
        else:
            msg = result.get("message", "未知错误")
            if "已删除" in msg or "不存在" in msg:
                return {"toast": {"type": "success", "content": "该记录已删除"}}
            return {"toast": {"type": "error", "content": f"删除失败: {msg[:50]}"}}
    except Exception as e:
        logger.error(f"删除订单失败: {e}")
        return {"toast": {"type": "error", "content": f"删除失败: {str(e)[:50]}"}}


async def _handle_quit_order_card(action_value: dict) -> dict:
    """处理放弃参加按钮点击。"""
    order_no = action_value.get("order_no")
    if not order_no:
        return {"toast": {"type": "error", "content": "无效的订单信息"}}
    try:
        client = await _get_client_for_action(action_value)
        result = await client.quit_order(order_no)
        if result.get("code") == 0:
            return {"toast": {"type": "success", "content": "已放弃参加"}}
        else:
            msg = result.get("message", "未知错误")
            if "退出" in msg or "已取消" in msg:
                return {"toast": {"type": "success", "content": "已退出该活动"}}
            return {"toast": {"type": "error", "content": f"操作失败: {msg[:50]}"}}
    except Exception as e:
        logger.error(f"退出订单失败: {e}")
        return {"toast": {"type": "error", "content": f"操作失败: {str(e)[:50]}"}}


# ── 2026-12 新增：卡片动作处理（好友申请 / 删好友 / 邀请同伴 / 改资料） ──


def _friend_of_item(item: dict) -> dict:
    """好友条目 → 统一的 player 视图。

    路径里的 id 有两种可能，这里都留着：
      relation_id = 好友关系记录 id（条目外层 id）
      player_id   = 对方玩家 id（friend.id）
    邀请同伴要的是 player 对象（player_id）；删好友见 _handle_friend_delete_card。
    """
    if not isinstance(item, dict):
        return {}
    raw = item.get("friend")
    if not isinstance(raw, dict):
        raw = item
    return {
        "id": raw.get("id", ""),
        "player_id": raw.get("id", ""),
        "relation_id": item.get("id", ""),
        "nickname": raw.get("nickname", ""),
        "salary_no": raw.get("salary_no", ""),
        "avatar": raw.get("avatar", ""),
        "pinyin": raw.get("pinyin", ""),
    }


async def _find_order(client, order_no: str) -> dict | None:
    """在「我发起的 + 我作为同伴的」最近订单里按订单号找一条。"""
    for fetch in ("my_orders", "my_partner_orders"):
        try:
            result = await getattr(client, fetch)()
        except Exception as e:
            logger.debug(f"查询订单({fetch})失败: {e}")
            continue
        if result.get("code") != 0:
            continue
        for order in (result.get("data") or {}).get("list") or []:
            if str(order.get("order_no", "")).upper() == order_no.upper():
                return order
    return None


async def _friend_gone(client, salary_no: str, nickname: str) -> bool | None:
    """删除后回读好友列表，核对要删的人是否真的消失了。

    True=确认已消失；False=还在（可能删错了对象）；None=回读失败。
    """
    try:
        result = await client.friend_list()
    except Exception as e:
        logger.debug(f"回读好友列表失败: {e}")
        return None
    if result.get("code") != 0:
        return None
    items = (result.get("data") or {}).get("list") or []
    for item in items:
        friend = _friend_of_item(item)
        if salary_no and str(friend.get("salary_no") or "") == salary_no:
            return False
        if not salary_no and nickname and str(friend.get("nickname") or "") == nickname:
            return False
    return True


async def _handle_friend_request_card(action_value: dict, agree: bool) -> dict:
    """同意 / 拒绝好友申请（PUT /friend/request/{id}）。"""
    request_id = str(action_value.get("request_id", "")).strip()
    nickname = action_value.get("friend_nickname") or "该用户"
    if not request_id:
        return {"toast": {"type": "error", "content": "缺少申请 ID"}}
    try:
        rid = int(request_id)
    except (TypeError, ValueError):
        return {"toast": {"type": "error", "content": "申请 ID 不是数字"}}
    try:
        client = await _get_client_for_action(action_value)
        result = await client.friend_accept(rid, agree)
    except Exception as e:
        logger.error(f"处理好友申请失败: {e}")
        return {"toast": {"type": "error", "content": f"操作失败: {str(e)[:40]}"}}

    if result.get("code") == 0:
        verb = "已同意" if agree else "已拒绝"
        return {"toast": {"type": "success", "content": f"{verb} {nickname} 的好友申请"}}
    message = str(result.get("message") or "未知错误")[:40]
    return {"toast": {"type": "error", "content": f"服务端拒绝: {message}"}}


async def _handle_friend_delete_card(action_value: dict) -> dict:
    """删除好友（POST /friend/delete/{id}）。

    ⚠️ 未在真机验证 id 语义：接口路径里的 id 有两种可能 ——
      a) 好友关系记录 id（跟 /friend/request/{id} 同一套，条目外层 id）；
      b) 对方玩家 id（friend.id）。
    反编译文档只写了「删除好友」，没有调用点。这里**先按 a) 关系记录 id 提交**
    （与 request 接口风格一致），随后回读好友列表核对「消失的是不是这个人」；
    若核对不上会在 toast 里明确警告，让人工再去小程序确认，绝不静默。
    """
    relation_id = str(action_value.get("relation_id") or "").strip()
    player_id = str(action_value.get("player_id") or "").strip()
    nickname = action_value.get("friend_nickname") or "该好友"
    salary_no = action_value.get("friend_salary_no") or ""
    target = relation_id or player_id
    if not target:
        return {"toast": {"type": "error", "content": "缺少好友 ID"}}
    try:
        fid = int(target)
    except (TypeError, ValueError):
        return {"toast": {"type": "error", "content": "好友 ID 不是数字"}}

    try:
        client = await _get_client_for_action(action_value)
        result = await client.friend_delete(fid)
    except Exception as e:
        logger.error(f"删除好友失败: {e}")
        return {"toast": {"type": "error", "content": f"操作失败: {str(e)[:40]}"}}

    if result.get("code") != 0:
        message = str(result.get("message") or "未知错误")[:40]
        return {"toast": {"type": "error", "content": f"删除失败: {message}"}}

    gone = await _friend_gone(client, salary_no, nickname)
    if gone is True:
        return {"toast": {"type": "success", "content": f"已删除好友 {nickname}"}}
    if gone is False:
        logger.warning(
            "删好友后回读仍存在 nickname=%s salary_no=%s，可能 id 语义不符", nickname, salary_no
        )
        return {"toast": {
            "type": "warning",
            "content": f"请求已发送，但列表里仍有 {nickname}，可能删错了对象，请用 /sport_friends 核对",
        }}
    return {"toast": {"type": "info", "content": f"已提交删除 {nickname}，未能回读核对"}}


async def _handle_invite_partner_card(action_value: dict) -> dict:
    """邀请同伴（POST /order/invite/{order_no}），确认卡片点过才会到这里。"""
    order_no = str(action_value.get("order_no") or "").strip()
    player_id = str(action_value.get("player_id") or "").strip()
    nickname = action_value.get("player_nickname") or "好友"
    if not order_no or not player_id:
        return {"toast": {"type": "error", "content": "订单或好友信息缺失"}}

    player = {
        "id": int(player_id) if player_id.isdigit() else player_id,
        "nickname": nickname,
    }
    salary_no = action_value.get("player_salary_no") or ""
    if salary_no:
        player["salary_no"] = salary_no
    avatar = action_value.get("player_avatar") or ""
    if avatar:
        player["avatar"] = avatar

    try:
        client = await _get_client_for_action(action_value)
        result = await client.invite_partner(order_no, player)
    except Exception as e:
        logger.error(f"邀请同伴失败: {e}")
        return {"toast": {"type": "error", "content": f"操作失败: {str(e)[:40]}"}}

    if result.get("code") == 0:
        return {"toast": {"type": "success", "content": f"已邀请 {nickname}，等对方同意"}}
    message = str(result.get("message") or "未知错误")[:40]
    return {"toast": {"type": "error", "content": f"邀请失败: {message}"}}


async def _handle_pick_friends_card(action_value: dict) -> dict:
	"""订单卡片点「邀请好友」：拉全部好友，出一张可连续邀请的选择卡片。"""
	order_no = str(action_value.get("order_no") or "").strip()
	if not order_no:
		return {"toast": {"type": "error", "content": "缺少订单号"}}

	try:
		client = await _get_client_for_action(action_value)
		result = await client.friend_list()
	except Exception as e:
		logger.error(f"打开邀请好友卡片失败: {e}")
		return {"toast": {"type": "error", "content": f"查询好友失败: {str(e)[:40]}"}}

	if result.get("code") != 0:
		return {"toast": {"type": "error",
		                  "content": f"查询好友失败: {str(result.get('message') or '未知错误')[:40]}"}}

	data = result.get("data") or {}
	friends = data.get("list") if isinstance(data, dict) else data
	if _bot is None:
		return {"toast": {"type": "error", "content": "机器人未就绪"}}

	order = {
		"order_no": order_no,
		"kind_name": action_value.get("kind_name", ""),
		"book_date_short": action_value.get("book_date_short", ""),
		"book_time_short": action_value.get("book_time_short", ""),
		"space_name": action_value.get("space_name", ""),
	}
	await _bot.send_card(build_invite_friends_card(
		order, friends or [], session_id=str(action_value.get("session_id") or "")
	))
	return {"toast": {"type": "info", "content": f"选择要邀请的好友；可连续邀请"}}


async def _handle_invite_friend_card(action_value: dict) -> dict:
	"""选择卡片里点某位好友：立即发送邀请；卡片保持可用，可继续邀请别人。"""
	order_no = str(action_value.get("order_no") or "").strip()
	player_id = str(action_value.get("player_id") or "").strip()
	nickname = action_value.get("player_nickname") or "好友"
	if not order_no or not player_id:
		return {"toast": {"type": "error", "content": "订单或好友信息缺失"}}

	player = {
		"id": int(player_id) if player_id.isdigit() else player_id,
		"nickname": nickname,
	}
	salary_no = action_value.get("player_salary_no") or ""
	if salary_no:
		player["salary_no"] = salary_no
	avatar = action_value.get("player_avatar") or ""
	if avatar:
		player["avatar"] = avatar

	try:
		client = await _get_client_for_action(action_value)
		result = await client.invite_partner(order_no, player)
	except Exception as e:
		logger.error(f"邀请好友失败: {e}")
		return {"toast": {"type": "error", "content": f"邀请失败: {str(e)[:40]}"}}

	if result.get("code") == 0:
		return {"toast": {"type": "success",
		                  "content": f"已邀请 {nickname}；可继续点其他好友"}}
	message = str(result.get("message") or "未知错误")[:40]
	return {"toast": {"type": "error", "content": f"邀请失败: {message}"}}


async def _handle_my_update_card(action_value: dict) -> dict:
    """修改个人资料（POST /my/update），字段和值都再过一次白名单校验。"""
    field = str(action_value.get("field") or "").strip().lower()
    value, err = validation.normalize_update(field, str(action_value.get("value") or ""))
    if err:
        return {"toast": {"type": "error", "content": err.replace("❌ ", "")[:40]}}

    try:
        client = await _get_client_for_action(action_value)
        result = await client.update_profile({field: value})
    except Exception as e:
        logger.error(f"修改资料失败: {e}")
        return {"toast": {"type": "error", "content": f"操作失败: {str(e)[:40]}"}}

    if result.get("code") == 0:
        return {"toast": {"type": "success",
                          "content": f"已更新{validation.UPDATE_FIELDS.get(field, field)}"}}
    message = str(result.get("message") or "未知错误")[:40]
    return {"toast": {"type": "error", "content": f"修改失败: {message}"}}


# ── 命令处理器 ────────────────────────────────

class SportMeHandler(CommandHandler):
    """查询个人信息。"""

    async def handle(self, args: list[str]) -> str:
        logger.info("SportMeHandler args=%s", args)
        account, rest, err = _resolve_venue_account(args)
        if err:
            return err
        if rest:
            return "用法: /sport_me [学号]\n（密码从 config.yaml 读取，无需输入）"
        try:
            client = await _get_venue_client_for_handler(account)
            result = await client.my_current()
            data = result.get("data", {}) if result.get("code") == 0 else None
            if not data:
                return f"❌ 获取失败: {result.get('message', '未知错误')}"
            if _bot:
                await _bot.send_card(build_profile_card(data))
                return ""
            return "❌ 无可用 bot"
        except Exception as e:
            logger.error(f"查询个人信息失败: {e}")
            return f"❌ 查询失败: {e}"

    def get_usage(self) -> str:
        return "/sport_me [学号]  - 个人信息（密码从配置读取）"


class SportOrdersHandler(CommandHandler):
    """查询订单列表（含操作按钮）。"""

    async def handle(self, args: list[str]) -> str:
        account, rest, err = _resolve_venue_account(args)
        if err:
            return err
        if rest:
            return "用法: /sport_orders [学号]\n（密码从 config.yaml 读取，无需输入）"
        try:
            session_id = ""
            if account is not None:
                session_id = str(uuid.uuid4())
                client = await _login_and_get_client(
                    account.username, account.password, session_id
                )
            else:
                client = await get_venue_client()
        except Exception:
            return "❌ 账号登录失败，请检查学号与 config.yaml 中的密码后重试"

        try:
            # 同时查两个来源：我发起的 + 我被邀请的
            my_result = await client.my_orders()
            partner_result = await client.my_partner_orders()

            my_orders = []
            if my_result.get("code") == 0:
                my_orders = (my_result.get("data", {}) or {}).get("list", [])

            partner_orders = []
            if partner_result.get("code") == 0:
                partner_orders = (partner_result.get("data", {}) or {}).get("list", [])

            # 合并：我发起的在前，被邀请的在后，取前10条
            orders = (my_orders + partner_orders)[:10]

            if not orders:
                return "📋 暂无订单记录"

            if _bot:
                await _bot.send_card(build_orders_card(orders, session_id=session_id))
                return ""
            return "❌ 无可用 bot"
        except Exception as e:
            logger.error(f"查询订单失败: {e}")
            return f"❌ 查询失败: {e}"

    def get_usage(self) -> str:
        return "/sport_orders [学号]  - 我的订单（密码从配置读取）"


class SportAddFriendHandler(CommandHandler):
    """搜索添加好友。格式: /sport_addfriend [-u 学号] <名字>

    这里不允许裸学号：它既可能是账号，也可能是要搜的好友学号。
    指定账号请用 -u。
    """

    async def handle(self, args: list[str]) -> str:
        account, keyword_args, err = _resolve_venue_account(args, allow_bare=False)
        if err:
            return err
        if not keyword_args:
            return "用法: /sport_addfriend [-u 学号] <好友名字或学号>"
        keyword = " ".join(keyword_args)
        session_id = ""
        try:
            if account is not None:
                session_id = str(uuid.uuid4())
                client = await _login_and_get_client(
                    account.username, account.password, session_id
                )
            else:
                client = await get_venue_client()
            result = await client.friend_search(keyword)
            data = result.get("data", {}) if result.get("code") == 0 else None
            if not data:
                return f"❌ 搜索失败: {result.get('message', '未知错误')}"
            results = data if isinstance(data, list) else data.get("list", [])
            if _bot:
                await _bot.send_card(
                    build_friend_search_card(keyword, results, session_id=session_id)
                )
                return ""
            return "❌ 无可用 bot"
        except Exception as e:
            logger.error(f"搜索好友失败: {e}")
            return f"❌ 搜索失败: {e}"

    def get_usage(self) -> str:
        return "/sport_addfriend [-u 学号] <名字>  - 搜索添加好友"


class SportFriendsHandler(CommandHandler):
    """查询好友列表。"""

    async def handle(self, args: list[str]) -> str:
        account, rest, err = _resolve_venue_account(args)
        if err:
            return err
        if rest:
            return "用法: /sport_friends [学号]\n（密码从 config.yaml 读取，无需输入）"
        session_id = ""
        try:
            if account is not None:
                session_id = str(uuid.uuid4())
                client = await _login_and_get_client(
                    account.username, account.password, session_id
                )
            else:
                client = await get_venue_client()
            result = await client.friend_list()
            data = result.get("data", {}) if result.get("code") == 0 else None
            if not data:
                return f"❌ 获取失败: {result.get('message', '未知错误')}"
            friends = data if isinstance(data, list) else data.get("list", [])
            requests = []
            if isinstance(data, dict):
                requests = [
                    item for item in (data.get("request") or [])
                    if validation.is_pending_request(item)
                ]
            if not friends and not requests:
                return "👥 暂无好友"
            if _bot:
                await _bot.send_card(build_friends_card(
                    friends, requests, session_id=session_id
                ))
                return ""
            return "❌ 无可用 bot"
        except Exception as e:
            logger.error(f"查询好友失败: {e}")
            return f"❌ 查询失败: {e}"

    def get_usage(self) -> str:
        return "/sport_friends [学号]  - 好友列表（密码从配置读取）"


class SportPunishHandler(CommandHandler):
    """查询惩罚/违约记录。"""

    async def handle(self, args: list[str]) -> str:
        account, rest, err = _resolve_venue_account(args)
        if err:
            return err
        if rest:
            return "用法: /sport_punish [学号]\n（密码从 config.yaml 读取，无需输入）"
        try:
            client = await _get_venue_client_for_handler(account)
            result = await client.punish()
            data = result.get("data", {}) if result.get("code") == 0 else None
            if not data:
                return f"❌ 获取失败: {result.get('message', '未知错误')}"
            items = data.get("list", [])
            if _bot:
                await _bot.send_card(build_penalty_status_card(items))
                return ""
            return "❌ 无可用 bot"
        except Exception as e:
            logger.error(f"查询惩罚失败: {e}")
            return f"❌ 查询失败: {e}"

    def get_usage(self) -> str:
        return "/sport_punish [学号]  - 惩罚/违约记录（密码从配置读取）"


# ── 2026-12 新增：命令参数解析辅助 ──────────────


def _extract_option(args: list[str], flags: tuple[str, ...]) -> tuple[str | None, list[str], str | None]:
    """从参数里取走一个「带值开关」（如 -s month / --scene=month）。

    返回 (值, 剩余参数, 错误文案)。
    """
    rest: list[str] = []
    value: str | None = None
    i = 0
    while i < len(args):
        token = args[i]
        matched = False
        for flag in flags:
            if token == flag:
                if i + 1 >= len(args):
                    return None, args, f"❌ {flag} 后面需要值"
                if value is not None:
                    return None, args, "❌ 同一个开关只能出现一次"
                value = args[i + 1].strip()
                i += 2
                matched = True
                break
            prefix = flag + "="
            if token.startswith(prefix):
                if value is not None:
                    return None, args, "❌ 同一个开关只能出现一次"
                value = token[len(prefix):].strip()
                i += 1
                matched = True
                break
        if matched:
            continue
        rest.append(token)
        i += 1
    return value, rest, None


class SportStatsHandler(CommandHandler):
    """运动统计（只读 GET /chart）。格式: /sport_stats [-u 学号] [-s 口径] [-t 项目]"""

    async def handle(self, args: list[str]) -> str:
        account, rest, err = _resolve_venue_account(args)
        if err:
            return err

        scene_text, rest, err = _extract_option(rest, ("-s", "--scene"))
        if err:
            return err
        sport_text, rest, err = _extract_option(rest, ("-t", "--sport"))
        if err:
            return err
        if rest:
            return ("用法: /sport_stats [-u 学号] [-s week|month|year|total] [-t 项目]\n"
                    "例如：/sport_stats -s week -t 羽毛球")

        scene, err = validation.parse_scene(scene_text)
        if err:
            return err
        sport_tag = validation.parse_sport_tag(sport_text)

        try:
            client = await _get_venue_client_for_handler(account)
            # 该接口的单项过滤（sport_event）实测返回 9991，
            # 所以始终取全量 sport_pie，再按项目在本地筛。
            result = await client.chart(tag="", scene=scene)
        except Exception as e:
            logger.error(f"查询运动统计失败: {e}")
            return f"❌ 查询失败: {e}"

        if result.get("code") != 0:
            return f"❌ 获取统计失败: {result.get('message', '未知错误')}"
        if _bot is None:
            return "❌ 无可用 bot"

        await _bot.send_card(build_stats_card(
            result.get("data") or {},
            scene_label=validation.SCENES.get(scene, scene),
            sport_label=(sport_text or "").strip(),
            sport_filter=validation.SPORT_KIND_NAMES.get(sport_tag, ""),
        ))
        return ""

    def get_usage(self) -> str:
        return ("/sport_stats [-u 学号] [-s week|month|year|total] [-t 项目]  "
                "- 运动统计（时长/天数/消耗/分项目）")


class SportInviteHandler(CommandHandler):
    """邀请同伴。格式: /sport_invite [-u 学号] <订单号> <好友昵称或学号>

    写操作：先查订单与好友，出确认卡片，点「确认邀请」才真正发送。
    """

    async def handle(self, args: list[str]) -> str:
        account, rest, err = _resolve_venue_account(args, allow_bare=False)
        if err:
            return err
        if len(rest) < 2:
            return ("用法: /sport_invite [-u 学号] <订单号> <好友昵称或学号>\n"
                    "例如：/sport_invite BO00000000000032 张三\n"
                    "（订单号用 /sport_orders 查；只显示确认卡片，点确认后才会发邀请）")

        order_no, err = validation.parse_order_no(rest[0])
        if err:
            return err
        keyword = " ".join(rest[1:]).strip()
        if not keyword:
            return "❌ 请告诉我要邀请哪位好友（昵称或学号）"

        session_id = ""
        try:
            if account is not None:
                session_id = str(uuid.uuid4())
                client = await _login_and_get_client(account.username, account.password, session_id)
            else:
                client = await get_venue_client()
        except Exception:
            return "❌ 账号登录失败，请检查学号与 config.yaml 中的密码后重试"

        try:
            order = await _find_order(client, order_no)
            if order is None:
                return (f"❌ 最近的订单里没有 {order_no}\n"
                        "用 /sport_orders 确认订单号；只统计「我发起的 + 我被邀请的」最近订单")

            friends_result = await client.friend_list()
            if friends_result.get("code") != 0:
                return f"❌ 取好友列表失败: {friends_result.get('message', '未知错误')}"
            items = (friends_result.get("data") or {}).get("list") or []
            matches = validation.find_friend_matches(keyword, items)
            if not matches:
                return (f"❌ 好友列表里没有匹配「{keyword}」的人\n"
                        "先用 /sport_addfriend 搜索并添加好友，或 /sport_friends 看现有好友")
            if _bot is None:
                return "❌ 无可用 bot"

            if len(matches) == 1:
                await _bot.send_card(build_invite_confirm_card(
                    order, _friend_of_item(matches[0]), session_id=session_id
                ))
            else:
                await _bot.send_card(build_invite_candidates_card(
                    order, matches, session_id=session_id
                ))
            return ""
        except Exception as e:
            logger.error(f"邀请同伴失败: {e}")
            return f"❌ 操作失败: {e}"

    def get_usage(self) -> str:
        return "/sport_invite [-u 学号] <订单号> <好友昵称或学号>  - 邀请同伴（需确认）"


class SportFriendDelHandler(CommandHandler):
    """删除好友。格式: /sport_friend_del [-u 学号] <好友昵称或学号>

    写操作：先按关键字定位唯一好友，出确认卡片，点确认才删。
    """

    async def handle(self, args: list[str]) -> str:
        account, rest, err = _resolve_venue_account(args, allow_bare=False)
        if err:
            return err
        keyword = " ".join(rest).strip()
        if not keyword:
            return ("用法: /sport_friend_del [-u 学号] <好友昵称或学号>\n"
                    "例如：/sport_friend_del 张三\n"
                    "（先出确认卡片，点「确认删除」才真正删除）")

        session_id = ""
        try:
            if account is not None:
                session_id = str(uuid.uuid4())
                client = await _login_and_get_client(account.username, account.password, session_id)
            else:
                client = await get_venue_client()
        except Exception:
            return "❌ 账号登录失败，请检查学号与 config.yaml 中的密码后重试"

        try:
            result = await client.friend_list()
            if result.get("code") != 0:
                return f"❌ 取好友列表失败: {result.get('message', '未知错误')}"
            items = (result.get("data") or {}).get("list") or []
            matches = validation.find_friend_matches(keyword, items)
        except Exception as e:
            logger.error(f"删除好友前查询失败: {e}")
            return f"❌ 查询好友失败: {e}"

        if not matches:
            return f"❌ 好友列表里没有匹配「{keyword}」的人（用 /sport_friends 查看）"
        if len(matches) > 1:
            names = "、".join(
                f"{_friend_of_item(m).get('nickname')}（{_friend_of_item(m).get('salary_no') or '?'}）"
                for m in matches[:6]
            )
            return f"⚠️ 「{keyword}」匹配到 {len(matches)} 位好友：{names}\n请用更精确的昵称或学号再试"
        if _bot is None:
            return "❌ 无可用 bot"

        await _bot.send_card(build_friend_delete_confirm_card(
            _friend_of_item(matches[0]), session_id=session_id
        ))
        return ""

    def get_usage(self) -> str:
        return "/sport_friend_del [-u 学号] <好友昵称或学号>  - 删除好友（需确认）"


class SportUpdateHandler(CommandHandler):
    """修改个人资料。格式: /sport_update [-u 学号] <字段> <新值>

    字段白名单：nickname / email / mobile / avatar（校验见 validation.py）；
    校验通过后只发确认卡片，点「确认修改」才提交。
    """

    async def handle(self, args: list[str]) -> str:
        account, rest, err = _resolve_venue_account(args, allow_bare=False)
        if err:
            return err
        if len(rest) < 2:
            fields = "、".join(f"{k}（{v}）" for k, v in validation.UPDATE_FIELDS.items())
            return ("用法: /sport_update [-u 学号] <字段> <新值>\n"
                    f"可改字段：{fields}\n"
                    "例如：/sport_update email zhangsan@mail.ustc.edu.cn\n"
                    "（先出确认卡片，点「确认修改」才会提交）")

        field = rest[0].strip().lower()
        value, err = validation.normalize_update(field, " ".join(rest[1:]))
        if err:
            return err

        session_id = ""
        if account is not None:
            try:
                session_id = str(uuid.uuid4())
                await _login_and_get_client(account.username, account.password, session_id)
            except Exception:
                return "❌ 账号登录失败，请检查学号与 config.yaml 中的密码后重试"

        if _bot is None:
            return "❌ 无可用 bot"

        await _bot.send_card(build_update_confirm_card(
            field,
            validation.UPDATE_FIELDS[field],
            validation.mask_value(field, value),
            submit_value=value,
            session_id=session_id,
        ))
        return ""

    def get_usage(self) -> str:
        return "/sport_update [-u 学号] <nickname|email|mobile|avatar> <新值>  - 改资料（需确认）"


def register(ctx: AppContext) -> None:
    _init_from_ctx(ctx)

    # 注册卡片交互处理器
    for action in (
        "venue_add_friend",
        "venue_reply_invite",
        "venue_cancel_order",
        "venue_delete_order",
        "venue_quit_order",
        "venue_friend_accept",
        "venue_friend_reject",
        "venue_friend_delete",
        "venue_invite_partner",
        "venue_pick_friends",
        "venue_invite_friend",
        "venue_my_update",
        "venue_cancel",
    ):
        ctx.register_card_handler(action, get_card_action_handler())

    registry = ctx.registry
    registry.register("sport_me", SportMeHandler(), module_name="场馆运动")
    registry.register("sport_orders", SportOrdersHandler(), module_name="场馆运动")
    registry.register("sport_addfriend", SportAddFriendHandler(), module_name="场馆运动")
    registry.register("sport_friends", SportFriendsHandler(), module_name="场馆运动")
    registry.register("sport_punish", SportPunishHandler(), module_name="场馆运动")
    registry.register("sport_stats", SportStatsHandler(), module_name="场馆运动")
    registry.register("sport_invite", SportInviteHandler(), module_name="场馆运动")
    registry.register("sport_friend_del", SportFriendDelHandler(), module_name="场馆运动")
    registry.register("sport_update", SportUpdateHandler(), module_name="场馆运动")

    # 自动启动场馆后台（根据配置）
    from src.config.settings import get_settings
    cfg = get_settings()
    if cfg.venue_booking.enabled and _auth:
        asyncio.create_task(_auto_start_venue())

    logger.info("场馆运动模块已注册")


async def _auto_start_venue():
    """根据配置自动启动场馆后台调度器。"""
    try:
        await asyncio.sleep(3)  # 等 bot 就绪
        if not _bot:
            logger.warning("bot 未就绪，场馆后台自动启动中止")
            return

        scheduler = get_scheduler()
        from .client_wrapper import get_venue_client

        async def _get_orders():
            client = await get_venue_client()
            return await client.my_orders()
        async def _get_partner_orders():
            client = await get_venue_client()
            return await client.my_partner_orders()
        async def _get_overflow():
            client = await get_venue_client()
            return await client.overflow()
        scheduler.set_callbacks(
            _bot, _get_orders, _get_overflow,
            partner_orders_fn=_get_partner_orders,
        )

        msg = (
            "🏟️ 场馆运动后台已启动\n"
            "  邀请检测: 每 5 分钟\n"
            "  活动提醒: 每 5 分钟\n"
            "  惩罚监控: 每天 12:00"
        )
        await _bot.send_text(msg)
        logger.info("场馆后台已自动启动（配置 enabled=true）")
    except Exception as e:
        logger.error(f"自动启动场馆后台失败: {e}", exc_info=True)

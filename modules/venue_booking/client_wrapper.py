"""
场馆 API 客户端包装层
=====================
将 pyustc 的 venue_booking 子包同步代码包装为 async 调用，
处理 Token 24h 过期 + 本地持久化缓存。

认证来源：`config/venue/venue_token_<学号>.json` 中的 token 和 open_id。
"""

import asyncio
import json
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures.thread import _threads_queues, _worker
from pathlib import Path
from typing import Awaitable, Callable

from src.utils.logger import get_logger

logger = get_logger("module.venue.client")

from src.config.settings import get_settings

# 项目内置的 sport API 客户端，适配当前订单及登录接口。
from .sport_api.core import auth as _sport_auth  # noqa: F401
from .sport_api.core.client import USTCSportClient

# ── Token 缓存文件路径 ──
_CONFIG_DIR = Path(__file__).resolve().parent.parent.parent / "config"


class _DaemonThreadPoolExecutor(ThreadPoolExecutor):
	"""工作线程为 daemon 的 ThreadPoolExecutor。

	标准 ThreadPoolExecutor 的工作线程默认非 daemon，会被两道 atexit 机制在
	解释器退出时 join（见下方 shutdown_executor 的注释）。这里在创建线程时
	就设 daemon=True（必须在 start 前设才生效，3.14 的 C 实现 _thread_shutdown
	依据创建时的 daemon 状态决定是否等待，事后翻转 _daemonic 无效）。
	"""

	def _adjust_thread_count(self):
		# 复用父类逻辑，但在 start 前注入 daemon=True。
		if self._idle_semaphore.acquire(timeout=0):
			return

		def weakref_cb(_, q=self._work_queue):
			q.put(None)

		num_threads = len(self._threads)
		if num_threads < self._max_workers:
			thread_name = '%s_%d' % (self._thread_name_prefix or self,
			                         num_threads)
			# CPython 3.14 引入 WorkerContext；3.11–3.13 直接传初始化参数。
			ref = weakref.ref(self, weakref_cb)
			if hasattr(self, "_create_worker_context"):
				args = (ref, self._create_worker_context(), self._work_queue)
			else:
				args = (ref, self._work_queue, self._initializer, self._initargs)
			t = threading.Thread(name=thread_name, target=_worker, args=args, daemon=True)
			t.start()
			self._threads.add(t)
			_threads_queues[t] = self._work_queue


# ── 线程池（2 个就够） ──
_executor = _DaemonThreadPoolExecutor(max_workers=2)

# ── 全局刷新合并（bot 冷启动时三个后台循环同时 401，只真刷一次） ──
_REFRESH_LOCK = asyncio.Lock()
_REFRESH_INFLIGHT: "asyncio.Future | None" = None
_LAST_SUCCESS_MONOTONIC = float("-inf")
REFRESH_MIN_INTERVAL = 120.0  # 秒：两次自动重获的最小间隔

# ── 连续失败熔断 ──
# 连续 3 次重获失败就停手：通知一次，暂停 30 分钟再试（冷却期内一次网络请求都不发）。
# 背景（2026-09-20）：sport 平台登录协议变更后重获必然失败，旧行为是每 5 分钟硬撞一次
# （连带一次注定 401 的业务请求），既刷屏又极易触发平台风控（蜜罐封 IP）。
REFRESH_MAX_CONSECUTIVE_FAILURES = 3
REFRESH_COOLDOWN_SECONDS = 30 * 60
REFRESH_FAIL_NOTIFY_INTERVAL_SECONDS = 6 * 3600  # 同一故障期内最多 6 小时通知一次


class VenueRefreshPaused(RuntimeError):
	"""熔断冷却期内发起的场馆请求：不发任何网络请求，直接失败。"""


_CONSECUTIVE_FAILURES = 0
_COOLDOWN_UNTIL_MONOTONIC = 0.0
_LAST_FAILURE_NOTIFY_MONOTONIC: "float | None" = None  # None = 从未通知（0.0 会被开机时长误判为"刚通知过"）
_FAILURE_NOTIFIER: "Callable[[int, str], Awaitable[None]] | None" = None


def set_failure_notifier(fn) -> None:
	"""注册熔断通知回调（venue 模块拿到 bot 后注入；签名 (failures, msg) → awaitable）。"""
	global _FAILURE_NOTIFIER
	_FAILURE_NOTIFIER = fn


def refresh_paused_remaining() -> float:
	"""熔断冷却剩余秒数；0 表示未熔断。"""
	return max(0.0, _COOLDOWN_UNTIL_MONOTONIC - time.monotonic())


def raise_if_refresh_paused() -> None:
	"""熔断中：立即失败，绝不发起网络请求。"""
	remaining = refresh_paused_remaining()
	if remaining > 0:
		raise VenueRefreshPaused(
			f"场馆 token 重获已连续失败 {REFRESH_MAX_CONSECUTIVE_FAILURES} 次，"
			f"已暂停重试，约 {int(remaining // 60) + 1} 分钟后再试"
		)


def _reset_refresh_failure_state() -> None:
	"""重获成功：清零失败计数并解除熔断。"""
	global _CONSECUTIVE_FAILURES, _COOLDOWN_UNTIL_MONOTONIC
	_CONSECUTIVE_FAILURES = 0
	_COOLDOWN_UNTIL_MONOTONIC = 0.0


async def _record_refresh_failure(msg: str) -> None:
	"""记录一次重获失败；达到阈值则熔断并通知（通知有节流，失败不影响主流程）。"""
	global _CONSECUTIVE_FAILURES, _COOLDOWN_UNTIL_MONOTONIC, _LAST_FAILURE_NOTIFY_MONOTONIC
	_CONSECUTIVE_FAILURES += 1
	if _CONSECUTIVE_FAILURES < REFRESH_MAX_CONSECUTIVE_FAILURES:
		return
	_CONSECUTIVE_FAILURES = 0
	_COOLDOWN_UNTIL_MONOTONIC = time.monotonic() + REFRESH_COOLDOWN_SECONDS
	logger.warning(
		"场馆 token 连续 %d 次重获失败，暂停重试 %d 分钟：%s",
		REFRESH_MAX_CONSECUTIVE_FAILURES, REFRESH_COOLDOWN_SECONDS // 60, msg,
	)
	now = time.monotonic()
	if (_LAST_FAILURE_NOTIFY_MONOTONIC is not None
			and now - _LAST_FAILURE_NOTIFY_MONOTONIC < REFRESH_FAIL_NOTIFY_INTERVAL_SECONDS):
		return
	_LAST_FAILURE_NOTIFY_MONOTONIC = now
	if _FAILURE_NOTIFIER is None:
		return
	try:
		await _FAILURE_NOTIFIER(REFRESH_MAX_CONSECUTIVE_FAILURES, msg)
	except Exception as e:  # 通知失败绝不能影响主流程
		logger.warning("场馆熔断通知发送失败：%s", e)


def _token_cache_path(username: str) -> Path:
	"""每个账号独立的 token 缓存文件。"""
	return _CONFIG_DIR / "venue" / f"venue_token_{username}.json"


def _load_token_cache(username: str) -> dict:
	"""从本地文件加载缓存的 token 和 open_id。"""
	path = _token_cache_path(username)
	if not path.exists():
		return {}
	try:
		return json.loads(path.read_text(encoding="utf-8"))
	except (json.JSONDecodeError, OSError):
		logger.warning(f"Token 缓存文件损坏（{path.name}），忽略")
		return {}


def _clear_token_cache(username: str) -> None:
	"""清除缓存的 token（401 时调用）。"""
	path = _token_cache_path(username)
	if path.exists():
		path.unlink()
		logger.info(f"Token 缓存已清除（{path.name}）")


def _is_auth_error(error: Exception) -> bool:
	"""判断异常是否是 token 认证失效（401 / 请登录 / token 过期）。"""
	err_str = str(error)
	return (
		"401" in err_str
		or "token" in err_str.lower()
		or "过期" in err_str
		or "请登录" in err_str
		or "认证" in err_str
	)


def _friendly_refresh_error(e: BaseException) -> str:
    """把刷新异常归类成一行可读文案（去掉了中间件的噪音）。"""
    s = str(e)
    low = s.lower()
    if "proxy" in low or "socks" in low:
        return ("系统 socks 代理被 httpx 拒绝（Unknown scheme for proxy URL）；"
                "bot 启动时已忽略代理变量，如仍出现请从干净 shell 重启")
    if "failed to get login parameters" in low:
        return "CAS 登录页参数暂不可用（可能触发风控），请稍后重试"
    if "login failed" in low or "密码" in s or "用户名" in s:
        return "CAS 拒绝账号或密码，请检查凭据"
    if isinstance(e, (TimeoutError, OSError)):
        return "CAS/EAMS 网络连接失败，请检查网络后重试"
    if "ticket" in low:
        return "CAS ticket 换取失败，请稍后重试"
    return f"{type(e).__name__}: {s[:100]}"


async def _shared_token_refresh(username: str, force: bool = False) -> dict:
    """跨实例统一刷新：未过期/失败都只有一行日志，并发调用合并在途。"""
    global _REFRESH_INFLIGHT, _LAST_SUCCESS_MONOTONIC
    async with _REFRESH_LOCK:
        raise_if_refresh_paused()
        now = time.monotonic()
        if _REFRESH_INFLIGHT is not None and not _REFRESH_INFLIGHT.done() and not force:
            logger.debug("场馆 token 刷新已并入在途请求，等待结果...")
            return await asyncio.shield(_REFRESH_INFLIGHT)
        if not force and now - _LAST_SUCCESS_MONOTONIC < REFRESH_MIN_INTERVAL:
            cached = _load_token_cache(username)
            if cached.get("token") and cached.get("open_id"):
                return cached
            raise RuntimeError("场馆 token 刷新过频，请稍后重试（上次成功不足 2 分钟）")

        fut = asyncio.get_running_loop().create_future()
        # 失败路径是直接 raise（不一定有人 await 这个 future），主动取一次异常，
        # 否则每次失败都会多刷 3 行 "Future exception was never retrieved"。
        fut.add_done_callback(lambda f: f.cancelled() or f.exception())
        _REFRESH_INFLIGHT = fut
        logger.info("🔄 场馆 token 无效，正在自动重获...")
        try:
            from .token_refresher import refresh_sport_token

            data = await refresh_sport_token(username=username, save=True)
            if not fut.done():
                fut.set_result(data)
            _LAST_SUCCESS_MONOTONIC = time.monotonic()
            _reset_refresh_failure_state()
            logger.info("✅ 场馆 token 自动重获成功（已写回缓存）")
            return data
        except BaseException as e:
            msg = _friendly_refresh_error(e)
            if not fut.done():
                fut.set_exception(RuntimeError(f"场馆 token 自动重获失败：{msg}"))
            logger.error("场馆 token 自动重获失败：%s", msg)
            if not isinstance(e, asyncio.CancelledError):
                await _record_refresh_failure(msg)
            raise RuntimeError(f"场馆 token 自动重获失败：{msg}") from e
        finally:
            if _REFRESH_INFLIGHT is fut:
                _REFRESH_INFLIGHT = None


def _backoff_reason(result: dict) -> "str | None":
	"""非零响应里"该退避"的那类：风控拦截 / 限流 / 服务端故障。

	业务性空结果（如 code=1 无数据）不算，避免误伤正常分支。
	背景：平台风控返回 403「蜜罐 Blocked」时，旧代码既不认作认证错误、
	也没有任何日志，最终被调用方当成"无数据"静默丢弃 —— 结果是每 60 秒
	照打一次，既刷不动又继续撞风控。
	"""
	if not isinstance(result, dict):
		return None
	msg = str(result.get("message", ""))
	if "蜜罐" in msg or "honeypot" in msg.lower():
		return f"平台风控拦截：{msg[:40]}"
	try:
		code = int(result.get("code"))
	except (TypeError, ValueError):
		return None
	if code in (401, 403, 429) or 500 <= code < 600:
		return f"接口返回 code={code} {msg[:40]}"
	return None


def _json_is_auth_error(result: dict) -> bool:
	"""判断同步调用返回的 JSON 是否是认证错误（HTTP 200 + code!=0 且提示登录）。"""
	if result.get("code") != 0:
		err_msg = str(result.get("message", ""))
		if "请登录" in err_msg or "登录" in err_msg:
			return True
	return False


class VenueClientWrapper:
	"""把同步的 USTCSportClient 包装成 async 版本，使用 token 缓存认证。

	:param use_cache: 是否使用本地 token 缓存
	"""

	def __init__(
		self,
		*,
		use_cache: bool = True,
		token: str | None = None,
		open_id: str | None = None,
		username: str | None = None,
	):
		cfg = get_settings()
		# 客户端必须记住配置账号的学号：token 失效时才能用正确账号重获，
		# 否则会拿默认账号的新 token 去冒充配置账号。
		self._username = username or cfg.ustc.username
		self._use_cache = use_cache
		self._direct_token = token
		self._direct_open_id = open_id
		self._client: USTCSportClient | None = None

	# ── 登录 ────────────────────────────────────────

	async def _login(self) -> USTCSportClient:
		"""使用已缓存的 token 初始化客户端。"""
		# 直接注入的 token/open_id（如卡片回调恢复的会话）
		if self._direct_token and self._direct_open_id:
			self._client = USTCSportClient(self._direct_token, self._direct_open_id)
			logger.info("使用直接注入的 token 初始化客户端")
			return self._client

		if self._use_cache:
			cached = _load_token_cache(self._username)
			if cached.get("token") and cached.get("open_id"):
				self._client = USTCSportClient(cached["token"], cached["open_id"])
				logger.info("使用缓存的 Token 初始化客户端")
				return self._client

		# 无有效 token 缓存 → 尝试自动重获
		return await self._auto_refresh()

	async def _auto_refresh(self, force: bool = False) -> USTCSportClient:
		"""token 不可用/失效时，通过账密/TGC 会话自动重获并返回新客户端。

		跨实例统一合并 + 防抖（见 _shared_token_refresh）；重获失败抛 RuntimeError。
		"""
		data = await _shared_token_refresh(self._username, force=force)
		self._client = USTCSportClient(data["token"], data["open_id"])
		return self._client

	# ── 通用同步→异步包装 ──────────────────────────

	async def _run_sync(self, func: Callable, *args) -> dict:
		"""在线程中执行同步 API 调用；token 失效时自动重获新 token 并重试一次。"""
		raise_if_refresh_paused()  # 熔断期内不发任何网络请求
		if self._client is None:
			await self._login()

		loop = asyncio.get_running_loop()

		try:
			result = await loop.run_in_executor(_executor, func, self._client, *args)
		except Exception as e:
			if _is_auth_error(e):
				return await self._refresh_and_retry(func, *args)
			raise

		# 同步调用正常返回，但可能是 JSON 里的认证错误（HTTP 200 + code!=0）
		if isinstance(result, dict) and _json_is_auth_error(result):
			return await self._refresh_and_retry(func, *args)

		# 风控/限流/服务端故障：记日志并计入熔断，连续出现即暂停（不再静默空转）
		reason = _backoff_reason(result)
		if reason:
			logger.warning("场馆接口异常：%s", reason)
			await _record_refresh_failure(reason)
			raise_if_refresh_paused()

		return result

	async def _refresh_and_retry(self, func: Callable, *args) -> dict:
		"""清除失效 token → 自动重获 → 用新 client 重试一次原调用。

		:raises RuntimeError: 重获失败或重试仍认证失败时抛出。
		"""
		logger.warning("场馆 token 认证失效，自动重获后重试...")
		# 直接走 _auto_refresh：内部有锁 + 防抖，且会写回缓存
		# force=True：主动失效触发的重获，不受防抖窗口限制（避免失效后无法立即恢复）
		await self._auto_refresh(force=True)
		loop = asyncio.get_running_loop()
		try:
			result = await loop.run_in_executor(_executor, func, self._client, *args)
		except Exception as e:
			if _is_auth_error(e):
				raise RuntimeError(
					"场馆 token 已失效且自动重获后仍失败；"
					"请确认 CAS 账号密码可用后重试"
				) from e
			raise
		if isinstance(result, dict) and _json_is_auth_error(result):
			raise RuntimeError(
				"场馆 token 已失效且自动重获后仍失败；"
				"请确认 CAS 账号密码可用后重试"
			)
		return result
	# ── 对外暴露的异步方法 ──────────────────────────

	async def my_orders(self, page: int = 1, scene: str = "all", partner: int = 0) -> dict:
		from .sport_api.personal.profile import my_orders as f
		return await self._run_sync(f, page, scene, partner)

	async def my_partner_orders(self, page: int = 1, scene: str = "upcoming") -> dict:
		"""查询我被邀请（作为同伴）的订单，用于检测好友邀请。

		使用 partner=1 筛选出别人邀请我的预约记录，
		scene="upcoming" 只查未开始的，避免历史邀请干扰。
		"""
		return await self.my_orders(page=page, scene=scene, partner=1)

	async def my_current(self) -> dict:
		from .sport_api.personal.profile import my_current as f
		return await self._run_sync(f)

	async def overflow(self) -> dict:
		from .sport_api.personal.profile import overflow as f
		return await self._run_sync(f)

	async def punish(self, kind_id: int = 0, page: int = 1) -> dict:
		from .sport_api.personal.profile import punish as f
		return await self._run_sync(f, kind_id, page)

	async def friend_search(self, keyword: str) -> dict:
		from .sport_api.personal.profile import friend_search as f
		return await self._run_sync(f, keyword)

	async def friend_request(self, player: dict) -> dict:
		from .sport_api.personal.profile import friend_request as f
		return await self._run_sync(f, player)

	async def friend_list(self) -> dict:
		from .sport_api.personal.profile import friend_list as f
		return await self._run_sync(f)

	async def friend_accept(self, request_id: int, confirm: bool = True) -> dict:
		from .sport_api.personal.profile import friend_accept as f
		return await self._run_sync(f, request_id, confirm)

	async def friend_delete(self, friend_id: int) -> dict:
		from .sport_api.personal.profile import friend_delete as f
		return await self._run_sync(f, friend_id)

	async def chart(self, tag: str = "", scene: str = "month") -> dict:
		from .sport_api.personal.profile import chart as f
		return await self._run_sync(f, tag, scene)

	async def order_result(self, order_no: str) -> dict:
		from .sport_api.personal.profile import order_result as f
		return await self._run_sync(f, order_no)

	async def cancel_order(self, order_no: str) -> dict:
		from .sport_api.venue.booking import cancel_order as f
		return await self._run_sync(f, order_no)

	async def delete_order(self, order_no: str) -> dict:
		from .sport_api.venue.booking import delete_order as f
		return await self._run_sync(f, order_no)

	async def join_order(self, order_no: str, agree: bool) -> dict:
		from .sport_api.venue.booking import join_order as f
		return await self._run_sync(f, order_no, agree)

	async def quit_order(self, order_no: str) -> dict:
		from .sport_api.venue.booking import quit_order as f
		return await self._run_sync(f, order_no)

	async def check_in(self, venue_id: str) -> dict:
		from .sport_api.venue.booking import check_in as f
		return await self._run_sync(f, venue_id)

	# ── 2026-12 新增：统计 / 邀请同伴 / 改签查询 / 占用查询 / 资料修改 ──

	async def invite_partner(self, order_no: str, player: dict) -> dict:
		"""邀请好友加入订单（写操作，调用方必须先做二次确认）。"""
		from .sport_api.venue.booking import invite_partner as f
		return await self._run_sync(f, order_no, player)

	async def update_profile(self, updates: dict) -> dict:
		"""按白名单修改个人信息（写操作，调用方必须先做二次确认）。"""
		from .sport_api.personal.profile import update_profile as f
		return await self._run_sync(f, updates)


# ── 实例管理 ──────────────────────────────────

_default_client: VenueClientWrapper | None = None


async def get_venue_client() -> VenueClientWrapper:
	"""获取场馆客户端的全局单例（使用配置账号 + 缓存 token）。"""
	global _default_client
	if _default_client is None:
		_default_client = VenueClientWrapper()
		await _default_client._login()
	return _default_client


def shutdown_executor() -> None:
	"""关闭场馆线程池，避免解释器退出时卡死。

	_ThreadPoolExecutor 的工作线程会被两道 atexit 机制在解释器退出时 join：
	  1. concurrent.futures._python_exit —— 对 _threads_queues 里每个线程 t.join()，
	     不区分 daemon；若工作线程正卡在同步网络调用（CAS 登录、场馆 API），join 永远挂起。
	  2. threading._shutdown → _thread_shutdown —— 等待所有非 daemon 线程；
	     ThreadPoolExecutor 工作线程默认非 daemon，同样会挂起。3.14 的 C 实现依据
	     线程创建时的 daemon 状态决定是否等待，事后翻转 _daemonic 无效。

	因此本池用 _DaemonThreadPoolExecutor 在 start 前就设 daemon=True（解决机制 2），
	这里再额外把工作线程从全局 _threads_queues 摘除（解决机制 1）。shutdown(wait=False,
	cancel_futures=True) 取消排队任务但不等在跑任务。如此即便有调用卡在网络 IO，进程也能
	立即退出，daemon 线程被直接回收。
	"""
	global _executor
	if _executor is None:
		return
	try:
		_executor.shutdown(wait=False, cancel_futures=True)
		# 摘除 _python_exit 的 atexit 跟踪，使其不再 join（可能正卡在网络 IO 的）工作线程
		for t in list(getattr(_executor, "_threads", ())):
			_threads_queues.pop(t, None)
	except Exception as e:
		logger.debug(f"关闭场馆线程池时出错（可忽略）: {e}")
	finally:
		_executor = None

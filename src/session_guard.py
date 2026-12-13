"""统一会话自愈守卫。

统一并发语义：在途刷新合并 / 竞争执行 / 同步↔异步进度桥接 / 短退避重试；
实际刷新全部经 src.session_refresher_http 完成（含重试）。

模块级统一入口 refresh_sessions_guarded(...)，auth / keepalive /
scanner / stats / sign 都经它获得在途合并与防抖。
"""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, Optional

from src.utils.logger import get_logger

logger = get_logger("session_guard")

# 刷新最大尝试次数（含首次）
REFRESH_RETRY_MAX = 2
# 重试间隔（秒），按尝试次数递增
REFRESH_RETRY_DELAY = 1.5

INNER_RETRY = 2  # calling session_refresher_http itself

_start_lock = asyncio.Lock()
_inflight: dict[bool, "asyncio.Future[bool]"] = {}


def reset_guard() -> None:
    _inflight.clear()


def _get_inflight(key: bool = False) -> Optional["asyncio.Future[bool]"]:
    return _inflight.get(key)


def _set_inflight(key: bool, fut: "asyncio.Future[bool]") -> None:
    _inflight[key] = fut


def _clear_inflight(key: bool) -> None:
    _inflight.pop(key, None)


async def _share_inflight(key: bool = False) -> Optional[bool]:
    fut = _get_inflight(key)
    if fut is None or fut.done():
        return None
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        return None
    except Exception:  # noqa: BLE001
        return None


async def _notify(
    progress: Optional[Callable[[str], Awaitable[None]]], msg: str
) -> None:
    """进度同时打日志 + 推飞书（若提供回调），回调失败静默。"""
    logger.info(msg)
    if progress is not None:
        try:
            await progress(msg)
        except Exception as e:
            logger.debug(f"进度推送失败: {e}")


async def refresh_sessions_guarded(
    *,
    only_eams: bool = False,
    force: bool = False,
    reason: str = "会话失效自愈",
    progress: Optional[Callable[[str], Awaitable[None]]] = None,
) -> bool:
    """刷新会话的统一入口（账密/TGC）。

    并发语义：在途刷新合并；独立触发必然真实执行。
    :return: 是否最终刷新成功。
    """
    shared = await _share_inflight(only_eams)
    if shared is not None:
        return shared

    async with _start_lock:
        shared = await _share_inflight(only_eams)
        if shared is not None:
            return shared
        fut: "asyncio.Future[bool]" = asyncio.get_running_loop().create_future()
        _set_inflight(only_eams, fut)

    try:
        ok = await _do_refresh(only_eams=only_eams, reason=reason, progress=progress)
        if not fut.done():
            fut.set_result(ok)
        return ok
    except BaseException as e:  # noqa: BLE001
        if not fut.done():
            fut.set_exception(e)
        raise
    finally:
        if _get_inflight(only_eams) is fut:
            _clear_inflight(only_eams)


async def _do_refresh(
    *,
    only_eams: bool,
    reason: str,
    progress: Optional[Callable[[str], Awaitable[None]]],
) -> bool:
    """实际执行一次刷新，带进度桥接与总重试。"""
    q: asyncio.Queue = asyncio.Queue()
    _sentinel = object()
    pump = None
    if progress is not None:
        async def _pump() -> None:
            while True:
                m = await q.get()
                if m is _sentinel:
                    return
                await progress(m)
        pump = asyncio.create_task(_pump())
        sync_log: Callable[[str], None] = lambda m: q.put_nowait(m)
    else:
        sync_log = lambda m: logger.info(m)  # noqa: E731

    try:
        await _notify(progress, f"🔄 {reason}...")

        from src.session_refresher_http import refresh_sessions_http

        last_err: Optional[BaseException] = None
        for attempt in range(1, REFRESH_RETRY_MAX + 1):
            try:
                res = await refresh_sessions_http(
                    refresh_eams=only_eams,
                    refresh_young=not only_eams,
                    log=sync_log,
                )
                ok = bool(res and res.ok)
            except Exception as e:  # noqa: BLE001
                last_err = e
                ok = False
                logger.error(f"{reason} 刷新异常（第 {attempt} 次）: {e}")
            if ok:
                await _notify(progress, f"✅ {reason}完成")
                return True
            if attempt < REFRESH_RETRY_MAX:
                await asyncio.sleep(REFRESH_RETRY_DELAY * attempt)

        tail = f"（{last_err}）" if last_err is not None else ""
        await _notify(progress, f"❌ {reason}失败{tail}")
        return False
    finally:
        if pump is not None:
            q.put_nowait(_sentinel)
            await pump

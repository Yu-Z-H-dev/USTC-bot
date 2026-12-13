"""手动会话刷新 CLI。

用法（在 USTC_bot-pyustc 目录内）:
    python -m src.session_refresher           # 全量刷新（EAMS + young）
"""
import asyncio
import sys


async def _run():
    from src.session_guard import refresh_sessions_guarded

    ok = await refresh_sessions_guarded(
        only_eams=False,
        reason="手动会话刷新",
        progress=None,
    )
    print("刷新成功 ✅" if ok else "刷新失败 ❌（详见日志）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))

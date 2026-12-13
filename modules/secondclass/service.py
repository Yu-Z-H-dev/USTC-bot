"""第二课堂服务层 — 批量更新 + 深度更新。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from pyustc.young import SecondClass

from src.utils.logger import get_logger

if TYPE_CHECKING:
    from src.auth import AuthService

logger = get_logger("module.secondclass.service")


async def update_activities_batch(
    auth: AuthService,
    activities: list[SecondClass],
    max_concurrent: int = 5,
) -> list[SecondClass]:
    """批量深度更新 SecondClass 实例详情。

    使用 AuthService 的 CAS 会话，并发更新多个活动的最新数据。
    失败的会记录 warning，不影响整体返回。
    """
    if not activities:
        return []

    semaphore = asyncio.Semaphore(max_concurrent)

    async def _update_one(sc: SecondClass) -> SecondClass | None:
        async with semaphore:
            try:
                await sc.update()
                return sc
            except Exception as e:
                logger.warning(f"更新活动 {sc.id} ({sc.name}) 失败: {e}")
                return None

    ys = await auth.create_youth_service()
    try:
        tasks = [_update_one(sc) for sc in activities]
        results = await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await ys.__aexit__(None, None, None)

    successful = []
    for r in results:
        if isinstance(r, SecondClass):
            successful.append(r)
        elif isinstance(r, Exception):
            logger.error(f"更新任务异常: {r}")

    logger.info(f"批量更新: {len(successful)}/{len(activities)} 成功")
    return successful

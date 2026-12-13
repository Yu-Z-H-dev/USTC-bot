"""模块加载器 — 自动发现并加载 modules/ 下的所有模块。"""

from pathlib import Path
from importlib import import_module
from src.context import AppContext
from src.router import RouteRegistry
from src.utils.logger import get_logger

logger = get_logger("modules")


def discover_and_register(
    ctx: AppContext,
    modules_dir: str | Path,
) -> None:
    """扫描 modules_dir 下的子目录，为每个模块注入 AppContext 并注册命令。

    每个模块的 register(ctx) 函数接收 AppContext，通过 ctx.registry 注册命令。
    """
    modules_path = Path(modules_dir)
    if not modules_path.is_dir():
        logger.warning(f"模块目录不存在: {modules_path}")
        return

    loaded = 0
    for entry in sorted(modules_path.iterdir()):
        if not entry.is_dir():
            continue
        if entry.name.startswith("_"):
            continue
        if not (entry / "__init__.py").exists():
            logger.debug(f"跳过 {entry.name}（无 __init__.py）")
            continue

        try:
            module_name = f"modules.{entry.name}"
            module = import_module(module_name)
            if hasattr(module, "register"):
                module.register(ctx)
                loaded += 1
                logger.info(f"已加载模块: {entry.name}")
            else:
                logger.debug(f"跳过 {entry.name}（无 register 函数）")
        except Exception as e:
            logger.error(f"加载模块 {entry.name} 失败: {e}", exc_info=True)

    logger.info(f"模块加载完成: 共 {loaded} 个模块")

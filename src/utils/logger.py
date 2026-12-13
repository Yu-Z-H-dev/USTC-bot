"""统一日志配置：控制台输出 + 文件落盘（级别过滤）。

落盘策略（2026-11-01 调整）
--------------------------
改造前是裸 ``logging.FileHandler``：单个 run 的日志没有上限。VM 上实测过
一个 run 的日志涨到 **57 MB**（另一个 5 天涨到 31 MB，约 6 MB/天），而该机
磁盘余量只有 1.3 GB —— 一旦写满，SQLite 落盘失败会直接把 bot 打死。

现在是两层上限：

1. **单文件滚动**：``RotatingFileHandler``，单文件 20 MB 滚一次，保留 3 个
   备份（一个 run 最多约 80 MB）；
2. **目录总量**：启动时清理 ``logs/``，同时按「份数 ≤ 10」和「总量 ≤ 200 MB」
   淘汰最旧的 ``run_*.log*``（含滚动出的 ``.1/.2/.3``），正在写的那个文件
   永不删除。
"""

import logging
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

# ── 单次运行的日志滚动上限 ────────────────────────────────────────────
MAX_LOG_BYTES = 20 * 1024 * 1024   # 单文件 20 MB
BACKUP_COUNT = 3                    # 保留 .1 / .2 / .3

# ── 整个 logs/ 目录的上限（按份数 + 总量双重淘汰） ────────────────────
KEEP_LOG_FILES = 10
MAX_TOTAL_BYTES = 200 * 1024 * 1024


def _prune_old_logs(
    log_dir: Path,
    max_files: int = KEEP_LOG_FILES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> None:
    """淘汰 logs/ 下最旧的 run 日志（含滚动备份）。

    最新（且通常正在被写入）的那个文件永不删除；其余按「份数」与「总量」
    两条上限中先触发者淘汰。
    """
    try:
        files = sorted(
            log_dir.glob("run_*.log*"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return

    total = 0
    for index, path in enumerate(files):
        try:
            total += path.stat().st_size
        except OSError:
            continue
        if index == 0:
            # 正在写的文件：即使它单独就超过了总量上限也不能删
            continue
        if index < max_files and total <= max_total_bytes:
            continue
        try:
            path.unlink()
        except OSError:
            pass


def setup_logging(
    level: str = "INFO",
    *,
    log_dir: Path | None = None,
    console: bool = True,
    max_bytes: int = MAX_LOG_BYTES,
    backup_count: int = BACKUP_COUNT,
) -> None:
    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    # 清除已有处理器
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # 控制台输出
    if console:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(level)
        console_handler.setFormatter(fmt)
        root_logger.addHandler(console_handler)

    # 文件落盘：进程被外部托管（stdout 被接管）或崩溃时，仍能从 logs/ 复盘
    try:
        if log_dir is None:
            log_dir = Path(__file__).resolve().parents[2] / "logs"
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(fmt)
        root_logger.addHandler(file_handler)
        _prune_old_logs(log_dir)
    except OSError as e:
        print(f"[logger] 文件日志不可用，仅控制台输出: {e}", file=sys.stderr)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)

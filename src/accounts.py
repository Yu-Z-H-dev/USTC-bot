"""账号簿 — 从 config.yaml 读取多账号，按学号取密码。

配置写法见 `src/config/settings.py:USTCConfig`。这里只负责三件事：

1. 按学号查账号（密码不打印、不进日志）；
2. 解析命令里的 `-u/--as/--account` 标志；
3. 为「只输学号」的命令提供一个统一的解析入口。
"""

from __future__ import annotations

import re

from src.config.settings import Account, get_settings

# 学号形如 PB00000064 / JW0000001 / SA000001
_STUDENT_ID_RE = re.compile(r"^[A-Za-z]{1,4}\d{4,}$")

# 支持的账号标志；`-u PB...` 与 `-u=PB...` 都接受
_ACCOUNT_FLAGS = ("-u", "--user", "--as", "--account")


def is_student_id(token: str) -> bool:
    return bool(_STUDENT_ID_RE.match((token or "").strip()))


def _ustc() -> object | None:
    """取配置里的 ustc 段；配置尚未 init 时返回 None（测试/启动早期兜底）。"""
    try:
        return get_settings().ustc
    except RuntimeError:
        return None


def list_accounts() -> list[Account]:
    cfg = _ustc()
    return list(cfg.accounts) if cfg is not None else []


def default_account() -> Account:
    cfg = _ustc()
    return cfg.default_account if cfg is not None else Account("", "")


def get_account(username: str) -> Account | None:
    username = (username or "").strip()
    if not username:
        return None
    for account in list_accounts():
        if account.username == username:
            return account
    return None


def account_not_found(username: str) -> str:
    configured = "、".join(a.username for a in list_accounts()) or "（无）"
    return (
        f"❌ 未配置学号 {username}。\n"
        f"已配置：{configured}\n"
        f"请在 config.yaml 的 ustc 下添加该学号与 password。"
    )


def split_account_arg(
    args: list[str],
    *,
    allow_bare: bool = True,
) -> tuple[Account | None, list[str], str | None]:
    """从参数中解析账号。

    - `-u 学号` / `--as 学号` / `--account 学号` / `-u=学号` 任意位置；
    - `allow_bare=True` 时，首个参数若形如学号也视为账号
      （只给「第一个位置参数没有别的含义」的命令用，避免把好友学号当账号）；
    - 未指定账号时返回 (None, 剩余参数, None)，由调用方走默认账号。

    返回 (account, 剩余参数, 错误文案)。错误文案非空时调用方直接返回它。
    """
    rest: list[str] = []
    username: str | None = None
    i = 0
    while i < len(args):
        token = args[i]
        matched = False
        for flag in _ACCOUNT_FLAGS:
            if token == flag:
                if i + 1 >= len(args):
                    return None, args, f"❌ {flag} 后面需要学号"
                if username is not None:
                    return None, args, "❌ 一次只能指定一个账号"
                username = args[i + 1].strip()
                i += 2
                matched = True
                break
            prefix = flag + "="
            if token.startswith(prefix):
                if username is not None:
                    return None, args, "❌ 一次只能指定一个账号"
                username = token[len(prefix):].strip()
                i += 1
                matched = True
                break
        if matched:
            continue
        rest.append(token)
        i += 1

    if username is None and allow_bare and rest and is_student_id(rest[0]):
        username = rest.pop(0)

    if username is None:
        return None, rest, None
    if not username:
        return None, rest, "❌ 学号不能为空"

    account = get_account(username)
    if account is None:
        return None, rest, account_not_found(username)
    if not account.password:
        return None, rest, f"❌ 账号 {username} 未配置密码"
    return account, rest, None


def accounts_text() -> str:
    """`/account` 的展示文本：只列学号，不显示密码。"""
    default = default_account()
    lines = ["📇 已配置账号（* 为默认）："]
    for account in list_accounts():
        mark = "*" if account.username == default.username else " "
        state = "" if account.password else "  ⚠️ 未配置密码"
        lines.append(f"  {mark} {account.username}{state}")
    if not list_accounts():
        lines.append("  （无）")
    lines.append("")
    lines.append("密码从 config.yaml 读取，不会显示。")
    example = default.username or "PB..."
    lines.append(f"用法：/get_grade {example} · /sport_orders -u {example}")
    return "\n".join(lines)

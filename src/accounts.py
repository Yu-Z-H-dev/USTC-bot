"""单账号发布版：只使用 config.yaml 中配置的本人账号。

不接受账号参数；账号仍来自 config.yaml 的 ustc.username / ustc.password。
"""
from __future__ import annotations

import re

from src.config.settings import Account, get_settings

_STUDENT_ID_RE = re.compile(r"^[A-Za-z]{1,4}\d{4,}$")
_ACCOUNT_FLAGS = ("-u", "--user", "--as", "--account")
_SINGLE_ACCOUNT_ERROR = "❌ 不支持该参数。"


def is_student_id(token: str) -> bool:
    return bool(_STUDENT_ID_RE.match((token or "").strip()))


def _default() -> Account:
    try:
        return get_settings().ustc.default_account
    except RuntimeError:
        return Account("", "")


def default_account() -> Account:
    return _default()


def list_accounts() -> list[Account]:
    account = _default()
    return [account] if account.username else []


def get_account(username: str) -> Account | None:
    username = (username or "").strip()
    account = _default()
    if username and username == account.username:
        return account
    return None


def account_not_found(username: str) -> str:
    return f"❌ 未配置学号 {username}。"


def split_account_arg(
    args: list[str],
    *,
    allow_bare: bool = True,
) -> tuple[Account | None, list[str], str | None]:
    """拒绝账号参数，其余参数原样返回。"""
    for token in args:
        if token in _ACCOUNT_FLAGS or any(
            token.startswith(flag + "=") for flag in _ACCOUNT_FLAGS
        ):
            return None, args, _SINGLE_ACCOUNT_ERROR
    if allow_bare and args and is_student_id(args[0]):
        return None, args, _SINGLE_ACCOUNT_ERROR
    return None, args, None


def accounts_text() -> str:
    username = _default().username or "（未配置）"
    return (
        f"📇 当前账号：{username}\n\n"
        "如需修改请编辑 config.yaml 的 ustc 段。"
    )

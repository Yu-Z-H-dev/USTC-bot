"""Feishu 卡片构建 DSL — 统一卡片构建帮助函数。

替代散落在各模块中的重复 _col()、_build_card() 函数。
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from src.utils.logger import get_logger

logger = get_logger("card_dsl")


def card_envelope(
    title: str,
    elements: list[dict],
    template: str = "blue",
    wide_screen: bool = True,
) -> dict:
    """构建飞书卡片信封结构。

    :param title: 卡片标题
    :param elements: 卡片元素列表
    :param template: 头部模板颜色（blue/indigo/green/red/yellow/purple/grey）
    :param wide_screen: 是否宽屏模式
    """
    return {
        "config": {"wide_screen_mode": wide_screen},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "elements": elements,
    }


def col(weight: int, text: str, tag: str = "lark_md") -> dict:
    """快速创建 column_set 中的一列。"""
    return {
        "tag": "column",
        "width": "weighted",
        "weight": weight,
        "vertical_align": "center",
        "elements": [
            {
                "tag": "div",
                "text": {"tag": tag, "content": text},
            }
        ],
    }


def column_set(columns: list[dict], background_style: str | None = None) -> dict:
    """创建 column_set 行。"""
    cs: dict[str, Any] = {
        "tag": "column_set",
        "flex_mode": "none",
        "columns": columns,
    }
    if background_style:
        cs["background_style"] = background_style
    return cs


def section(text: str, tag: str = "lark_md") -> dict:
    """创建 markdown 文本段。"""
    return {
        "tag": "div",
        "text": {"tag": tag, "content": text},
    }


def hr() -> dict:
    """创建分隔线。"""
    return {"tag": "hr"}


def button(
    text: str,
    value: dict,
    button_type: str = "default",
) -> dict:
    """创建按钮。

    :param text: 按钮文字
    :param value: 按钮携带的数据（action, activity_id 等）
    :param button_type: default/primary/danger
    """
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": button_type,
        "value": value,
    }


def action_row(buttons: list[dict]) -> dict:
    """创建按钮行。"""
    return {"tag": "action", "actions": buttons}


def note(text: str) -> dict:
    """创建底部注释。"""
    return {
        "tag": "note",
        "elements": [{"tag": "plain_text", "content": text}],
    }


def collapsible_panel(
    header_title: str,
    elements: list[dict],
    expanded: bool = False,
    background_color: str = "grey",
) -> dict:
    """创建折叠面板。"""
    return {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "background_color": background_color,
        "header": {
            "title": {"tag": "plain_text", "content": header_title},
        },
        "elements": elements,
    }


# ── 发送帮助 ──


async def send_cards_throttled(
    bot,
    cards: list[dict],
    delay: float = 0.3,
) -> None:
    """批量发送卡片，每张之间间隔 delay 秒。"""
    for i, card in enumerate(cards):
        await bot.send_card(card)
        if i < len(cards) - 1:
            await asyncio.sleep(delay)

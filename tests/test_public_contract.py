"""Offline checks for the exported bot's module, command and card interfaces."""
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

if Path(__file__).resolve().parents[1].name == "overlay":
    pytest.skip("Run in the assembled project", allow_module_level=True)

import modules.secondclass as sc
from modules.secondclass.card_builder import CardButtonConfig, abnormal_status_note
from pyustc.young import SecondClass
from pyustc.young.second_class import Status
from src.config.settings import SecondClassConfig
from src.router import RouteRegistry


def test_module_set_and_auth_backend():
    root = Path(__file__).resolve().parents[1]
    packages = {p.parent.name for p in (root / "modules").glob("*/__init__.py")}
    assert packages == {"base", "grade", "net", "venue_booking", "course_assist", "secondclass"}
    assert not (root / "src" / "credential_auth").exists()
    assert (root / "src" / "accounts.py").is_file()


def test_public_account_book_is_single_account():
    from src import accounts

    _, _, err = accounts.split_account_arg(["PB00000031"])
    assert err and "不支持该参数" in err


def test_secondclass_registration(monkeypatch):
    # Exercise the real route table without initializing an account or scheduler.
    actions = {}
    ctx = SimpleNamespace(registry=RouteRegistry(), register_card_handler=actions.__setitem__)
    cfg = SecondClassConfig({"calendar_sync": {"enabled": False}, "watch": {"enabled": False},
                             "vacancy_monitor": {"enabled": False}})
    monkeypatch.setattr(sc, "get_settings", lambda: SimpleNamespace(secondclass=cfg))
    monkeypatch.setattr(sc, "_init_from_ctx", lambda ctx: None)
    monkeypatch.setattr(sc, "_auth", None)
    monkeypatch.setattr(sc, "health", Mock())
    sc.register(ctx)
    sc.health.spawn.assert_not_called()
    assert set(ctx.registry.list_commands()) == {
        "sc_refresh", "sc_scan", "sc_check", "sc_valid", "sc_search", "sc_info",
        "sc_join", "sc_confirm_join", "sc_cancel", "sc_queue", "sc_ignore", "sc_interested",
        "sc_preference", "sc_sign", "sc_stats",
    }
    assert set(actions) == {
        "sc_want", "sc_maybe", "sc_skip", "sc_want_queue", "sc_want_remind", "sc_want_decline",
        "sc_confirm_schedule", "sc_ignore",
        "sc_interested", "sc_join", "sc_cancel", "sc_children", "sc_check_start", "sc_check_stop",
    }
    assert all(callable(handler) for handler in actions.values())


def test_secondclass_settings():
    cfg = SecondClassConfig({"watch": {"interval_seconds": 75}, "reminders": {"enabled": True},
                             "sign": {"time": "08:00"}})
    assert (cfg.watch_interval_seconds, cfg.reminders_enabled, cfg.sign_time) == (75, True, "08:00")
    assert set(vars(cfg)) == {
        "scan_on_start", "scan_interval_minutes", "mode", "filter_overrides",
        "sign_on_start", "sign_time", "sign_notify", "stats_on_start", "stats_time", "stats_notify",
        "calendar_sync_enabled", "calendar_sync_delete_on_cancel", "calendar_sync_reconcile_on_start",
        "calendar_sync_reconcile_every_scans", "reminders_enabled",
        "watch_interval_seconds", "watch_pre_start_minutes", "watch_post_end_minutes",
        "watch_max_items", "watch_notify", "preference_sample_limit",
        "vacancy_monitor_enabled", "vacancy_monitor_interval_minutes",
    }


def test_activity_card_actions_and_notice():
    assert {f.name for f in fields(CardButtonConfig)} == {
        "show_attitude", "attitude", "show_join", "show_cancel", "show_children", "is_ignored",
    }
    activity = SecondClass("example", {"id": "example"})
    activity.data.update(itemName="测试活动", itemCategory="0", booleanRegistration=0,
                         itemStatus=Status.APPLYING.code)
    buttons = CardButtonConfig(show_attitude=False)
    assert [b["value"]["action"] for b in buttons.buttons(activity)] == ["sc_join"]
    activity.data["booleanRegistration"] = 1
    enrolled = CardButtonConfig(show_attitude=False, show_join=False, show_cancel=True)
    assert [b["value"]["action"] for b in enrolled.buttons(activity)] == ["sc_cancel"]
    activity.data["itemStatus"] = Status.APPLY_ENDED.code
    assert enrolled.buttons(activity) == []
    assert abnormal_status_note(activity) == ""
    activity.data["itemStatus"] = Status.ABNORMAL.code
    assert enrolled.buttons(activity) == []
    assert "异常结项" in abnormal_status_note(activity)

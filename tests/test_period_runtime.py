import importlib
from datetime import datetime
from pathlib import Path
import sys
import types
from zoneinfo import ZoneInfo


PLUGIN_ROOT = Path(__file__).parents[1]
if "oppo_health_candidate" not in sys.modules:
    candidate = types.ModuleType("oppo_health_candidate")
    candidate.__path__ = [str(PLUGIN_ROOT)]
    sys.modules["oppo_health_candidate"] = candidate

period_runtime = importlib.import_module("oppo_health_candidate.period_runtime")

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 11, 12, 30, tzinfo=TZ)


def _fact():
    return {
        "event_id": "a" * 64,
        "start_date": "2026-12-04",
        "target_date": "2026-12-11",
        "period_day": 8,
    }


def test_reserved_inquiry_can_be_confirmed_again_for_retry():
    state, reserved = period_runtime.reserve_inquiry(
        period_runtime.empty_period_state(), _fact(), NOW
    )
    assert reserved is True
    again, reserved_again = period_runtime.reserve_inquiry(state, _fact(), NOW)
    assert reserved_again is True
    assert len(again["inquiries"]) == 1


def test_handed_off_inquiry_stays_single_shot():
    state, _ = period_runtime.reserve_inquiry(
        period_runtime.empty_period_state(), _fact(), NOW
    )
    state = period_runtime.mark_inquiry_outcome(state, "a" * 64, "handed_off", NOW)
    _, reserved_again = period_runtime.reserve_inquiry(state, _fact(), NOW)
    assert reserved_again is False


def test_same_date_different_event_is_rejected():
    state, _ = period_runtime.reserve_inquiry(
        period_runtime.empty_period_state(), _fact(), NOW
    )
    other = dict(_fact(), event_id="b" * 64)
    _, reserved = period_runtime.reserve_inquiry(state, other, NOW)
    assert reserved is False

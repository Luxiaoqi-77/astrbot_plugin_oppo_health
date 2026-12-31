"""Offline topic rotation, metadata compatibility and real recipe refresh checks."""

import ast
import asyncio
import datetime as dt
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from data.plugins.oppo_health import random_activity_dispatch as topics
from data.plugins.oppo_health.health_freshness import (
    current_cloud_snapshot,
    retry_fresh_context,
)
from data.plugins.oppo_health.random_activity_freshness import (
    current_random_activity_snapshot,
    step_band,
)

NOW = datetime(2031, 11, 16, 17, tzinfo=topics.TZ)


def snapshot():
    return {
        "date": NOW.date().isoformat(),
        "source": "OPPO 健康云端",
        "fetched_at": NOW.isoformat(),
        "errors": {},
        "metrics": {
            "steps": {
                "total": 100,
                "measured_at": (NOW - timedelta(hours=2)).isoformat(),
            },
            "heart_rate": {
                "latest": 70,
                "measured_at": (NOW - timedelta(hours=2)).isoformat(),
            },
            "blood_oxygen": {
                "latest": 98,
                "measured_at": (NOW - timedelta(hours=2)).isoformat(),
            },
        },
    }


def ledger_with(topic="heart_rate", outcome="sent", day=NOW - timedelta(days=1)):
    ledger = topics.empty_ledger(NOW)
    topics.reserve(ledger, day, day, "a" * 32)
    ledger["days"][day.date().isoformat()]["topic"] = topic
    topics.finish(ledger, "a" * 32, outcome, day)
    return ledger


def oxygen_history():
    ledger = ledger_with()
    day = NOW - timedelta(days=2)
    topics.reserve(ledger, day, day, "b" * 32)
    ledger["days"][day.date().isoformat()]["topic"] = "steps"
    topics.finish(ledger, "b" * 32, "sent", day)
    return ledger


def test_legacy_and_topic_ledgers_roundtrip():
    legacy = ledger_with()
    legacy["days"][(NOW - timedelta(days=1)).date().isoformat()].pop("topic")
    assert topics.prepare_ledger(legacy, NOW) == legacy
    new = ledger_with("blood_oxygen")
    assert topics.prepare_ledger(new, NOW) == new


def test_invalid_topic_rejected():
    ledger = ledger_with("not_a_metric")
    with pytest.raises(ValueError):
        topics.prepare_ledger(ledger, NOW)


def test_oxygen_rotates_after_heart_when_steps_unavailable():
    source = snapshot()
    source["metrics"].pop("steps")
    checked, _ = current_cloud_snapshot(source, NOW)
    filtered, steps = current_random_activity_snapshot(checked, NOW)
    assert not steps
    assert topics.choose_topic(filtered, ledger_with(), NOW) == "blood_oxygen"


@pytest.mark.parametrize("age, expected", [
    (timedelta(hours=1, minutes=27), "blood_oxygen"),
    (timedelta(hours=3), "blood_oxygen"),
    (timedelta(hours=3, seconds=1), None),
    (timedelta(hours=8, minutes=26), None),
])
def test_activity_oxygen_uses_measurement_age(age, expected):
    source = snapshot()
    source["metrics"].pop("steps")
    source["metrics"].pop("heart_rate")
    source["metrics"]["blood_oxygen"]["measured_at"] = (NOW - age).isoformat()

    cloud, _ = current_cloud_snapshot(source, NOW)
    filtered, _ = current_random_activity_snapshot(cloud, NOW)
    assert "blood_oxygen" in cloud["metrics"]
    assert topics.choose_topic(filtered, ledger_with(), NOW) == expected


def test_least_recent_of_three_valid_sources():
    ledger = ledger_with("heart_rate")
    day = NOW - timedelta(days=2)
    topics.reserve(ledger, day, day, "b" * 32)
    ledger["days"][day.date().isoformat()]["topic"] = "blood_oxygen"
    topics.finish(ledger, "b" * 32, "sent", day)
    assert topics.choose_topic(snapshot(), ledger, NOW) == "steps"


@pytest.mark.parametrize(
    "outcome,expected", [("sent", "blood_oxygen"), ("unknown", "blood_oxygen")]
)
def test_uncertain_delivery_also_counts_for_rotation(outcome, expected):
    source = snapshot()
    source["metrics"].pop("steps")
    assert topics.choose_topic(source, ledger_with(outcome=outcome), NOW) == expected


def test_failed_deliveries_do_not_affect_rotation():
    source = snapshot()
    assert topics.choose_topic(
        source, ledger_with(outcome="failed_not_sent"), NOW
    ) == topics.choose_topic(source, topics.empty_ledger(NOW), NOW)


def test_one_source_is_not_suppressed_and_no_source_does_not_invent():
    source = {"metrics": {"heart_rate": {"latest": 70}}}
    assert topics.choose_topic(source, ledger_with(), NOW) == "heart_rate"
    assert topics.choose_topic({"metrics": {}}, ledger_with(), NOW) is None


def test_same_day_retry_keeps_topic_only_while_source_available():
    ledger = ledger_with("blood_oxygen", "failed_not_sent", NOW)
    assert topics.choose_topic(snapshot(), ledger, NOW) == "blood_oxygen"
    assert (
        topics.choose_topic({"metrics": {"heart_rate": {}}}, ledger, NOW)
        == "heart_rate"
    )


@pytest.mark.asyncio
async def test_recipe_force_fetches_and_uses_rotated_oxygen():
    # Execute the production builder without importing or starting AstrBot.
    tree = ast.parse((Path(__file__).parents[1] / "main.py").read_text())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OPPOHealth"
    )
    method = next(
        n
        for n in cls.body
        if isinstance(n, ast.AsyncFunctionDef)
        and n.name == "_fresh_care_context_from_recipe"
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz else NOW.replace(tzinfo=None)

    namespace = {
        "dt": SimpleNamespace(datetime=Clock, timedelta=timedelta, time=dt.time),
        "TZ": topics.TZ,
        "time": __import__("time"),
        "current_health_snapshot": lambda value, now, **kwargs: current_cloud_snapshot(
            value, now, steps_max_age=timedelta(days=1)
        )[0],
        "retry_fresh_context": retry_fresh_context,
        "current_random_activity_snapshot": current_random_activity_snapshot,
        "choose_topic": topics.choose_topic,
        "topic_guidance": topics.topic_guidance,
        "describe": lambda value, **kwargs: str(list(value["metrics"])),
        "CARE_DELIVERY_WORDING_HINT": "",
    }
    exec(
        compile(ast.Module(body=[method], type_ignores=[]), "<recipe>", "exec"),
        namespace,
    )
    source = snapshot()
    original = deepcopy(source)
    fake = SimpleNamespace(
        _snapshot=AsyncMock(return_value=source),
        _random_activity_lock=asyncio.Lock(),
        _load_random_activity_ledger=lambda now: (oxygen_history(), True),
        _goodnight_quiet_for_today=lambda now: False,
        _consciousness_sync_active=lambda: False,
    )
    recipe = {
        "kind": "scheduled_care",
        "rules": [],
        "legacy": {"kind": "activity", "target_at": NOW.isoformat()},
    }
    context, receipts, measurements = await namespace[
        "_fresh_care_context_from_recipe"
    ](fake, recipe, NOW)
    fake._snapshot.assert_awaited_once_with(force=True)
    assert recipe["legacy"]["activity_topic"] == "blood_oxygen"
    assert "血氧" in context
    assert "steps" not in measurements
    assert receipts["cloud"] == source["fetched_at"]
    assert source == original


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_ok", [True, False])
async def test_inline_uses_refresh_result_and_never_falls_back_to_warm_cache(
    refresh_ok,
):
    from unittest.mock import Mock

    tree = ast.parse((Path(__file__).parents[1] / "main.py").read_text())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OPPOHealth"
    )
    method = next(
        n
        for n in cls.body
        if isinstance(n, ast.AsyncFunctionDef)
        and n.name == "_inject_random_activity_chat"
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz else NOW.replace(tzinfo=None)

    ledger = oxygen_history()
    writes = []
    namespace = {
        "dt": SimpleNamespace(datetime=Clock, timedelta=timedelta),
        "TZ": topics.TZ,
        "asyncio": asyncio,
        "uuid": __import__("uuid"),
        "reserve_random_activity_attempt": topics.reserve,
        "write_private_json": lambda value, path: writes.append(deepcopy(value)),
        "current_health_snapshot": lambda value, now, **kwargs: current_cloud_snapshot(
            value, now, steps_max_age=timedelta(days=1)
        )[0],
        "current_random_activity_snapshot": current_random_activity_snapshot,
        "choose_topic": topics.choose_topic,
        "topic_guidance": topics.topic_guidance,
        "describe": lambda value, **kwargs: str(list(value["metrics"])),
        "parse_aware": lambda value: datetime.fromisoformat(value),
        "remove_cloud_health_tool": lambda tools: True,
        "local_request_allowed": lambda *args: True,
        "attach_random_activity_attempt": lambda *args: None,
        "logger": Mock(),
    }
    exec(
        compile(ast.Module(body=[method], type_ignores=[]), "<inline>", "exec"),
        namespace,
    )
    refresh = asyncio.create_task(
        AsyncMock(return_value=snapshot() if refresh_ok else None)()
    )
    api = Mock()
    fake = SimpleNamespace(
        _cache=snapshot(),
        _random_chat_refresh_task=refresh,
        _random_activity_lock=asyncio.Lock(),
        _load_random_activity_ledger=lambda now: (ledger, True),
        _random_activity_path=None,
        _consciousness_sync_active=lambda: False,
        _goodnight_quiet_for_today=lambda now: False,
        _request_route_preflight=AsyncMock(return_value=True),
        _defer_unstarted_random_activity=AsyncMock(),
        health_ai_core_api=api,
        umo="test",
        approved_provider_hosts=["test"],
    )
    event = SimpleNamespace(
        get_extra=lambda name: None, set_extra=Mock(), unified_msg_origin="test"
    )
    request = SimpleNamespace(resolved_provider_api_host="test", func_tool=None)
    await namespace["_inject_random_activity_chat"](
        fake, event, request, NOW.isoformat()
    )
    if refresh_ok:
        api.stage_local_health_context.assert_called_once()
        assert "血氧" in api.stage_local_health_context.call_args.args[1]
        assert writes[-1]["days"][NOW.date().isoformat()]["topic"] == "blood_oxygen"
    else:
        api.stage_local_health_context.assert_not_called()
        assert (
            fake._defer_unstarted_random_activity.call_args.args[-1]
            == "fresh_context_unavailable"
        )


@pytest.mark.parametrize(
    "total,band",
    [
        (0, "少于1000步"),
        (999, "少于1000步"),
        (1000, "1000至不足5000步"),
        (4999, "1000至不足5000步"),
        (5000, "5000至不足10000步"),
        (9999, "5000至不足10000步"),
        (10000, "10000步及以上"),
        (12000, "10000步及以上"),
        (-1, None),
        (float("nan"), None),
        (True, None),
    ],
)
def test_step_band_boundaries(total, band):
    assert step_band(total) == band


def production_functions():
    tree = ast.parse((Path(__file__).parents[1] / "main.py").read_text())
    names = {"describe", "current_health_snapshot"}
    body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    namespace = {
        "dt": dt,
        "current_cloud_snapshot": current_cloud_snapshot,
        "step_band": step_band,
        "sleep_record": lambda value, now: None,
    }
    exec(
        compile(ast.Module(body=body, type_ignores=[]), "<snapshot-functions>", "exec"),
        namespace,
    )
    return namespace


def test_activity_keeps_older_same_day_steps_as_approximate_band():
    functions = production_functions()
    source = snapshot()
    source["metrics"]["steps"]["total"] = 2345
    checked = functions["current_health_snapshot"](source, NOW, activity_care=True)
    filtered, available = current_random_activity_snapshot(checked, NOW)
    assert available
    assert (
        filtered["metrics"]["steps"]["measured_at"]
        == source["metrics"]["steps"]["measured_at"]
    )
    text = functions["describe"](filtered, approximate_steps=True)
    assert "1000至不足5000步" in text
    assert "2345" not in text
    assert "近似累计" in text
    assert "实时精确" in text
    # The existing threshold trigger still makes no assertion about current steps.
    regular = functions["current_health_snapshot"](source, NOW)
    assert "steps" not in regular["metrics"]


@pytest.mark.parametrize("kind", ["previous_day", "future", "missing_time"])
def test_approximate_steps_still_need_same_day_time_evidence(kind):
    source = snapshot()
    if kind == "missing_time":
        source["metrics"]["steps"].pop("measured_at")
    else:
        point = (
            NOW - timedelta(days=1)
            if kind == "previous_day"
            else NOW + timedelta(minutes=1)
        )
        source["metrics"]["steps"]["measured_at"] = point.isoformat()
    checked = production_functions()["current_health_snapshot"](
        source, NOW, activity_care=True
    )
    filtered, available = current_random_activity_snapshot(checked, NOW)
    assert not available
    assert "steps" not in filtered["metrics"]
    assert "heart_rate" in filtered["metrics"]

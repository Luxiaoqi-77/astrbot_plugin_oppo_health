"""Replay state decisions offline and verify durable bounded diagnostic history."""

import ast
import json
import stat
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from data.plugins.oppo_health.care_rules import default_config
from data.plugins.oppo_health.care_store import CareRepository, CareStorageError
from data.plugins.oppo_health.care_wellness import (
    empty_runtime_state,
    evaluate_capture,
    weekly_candidate,
)

NOW = datetime(2031, 11, 16, 9, tzinfo=ZoneInfo("Asia/Shanghai"))


def rule():
    value = default_config()["rules"]["wellness_low_state"]
    value.update(
        enabled=True,
        mode="slow_down_category",
        timezone_confirmed=True,
        confirmation_minutes=30,
        minimum_independent_samples=2,
        recovery_debounce_minutes=15,
        maximum_sample_age_minutes=30,
        repeat_cooldown_minutes=240,
        weekly_target=5,
    )
    return value


def capture(at, point=None):
    return {
        "pages": {
            "wellness_home": {
                "status": "ok",
                "data": {
                    "source": "oppo_health_ui_ocr",
                    "page": "wellness_home",
                    "date": at.date().isoformat(),
                    "observed_at": at.isoformat(),
                    "metrics": {
                        "kind": "home_point",
                        "category": "Slow down",
                        "point_time_local": (point or at).strftime("%H:%M"),
                    },
                },
            }
        }
    }


def test_replay_distinguishes_confirmation_duplicate_sampling_and_candidate(tmp_path):
    repo = CareRepository(tmp_path)
    state = empty_runtime_state()
    cases = [
        (0, None, 1),
        (15, None, 1),
        (20, 15, 1),
        (30, None, 1),
        (45, None, 1),
        (60, None, 0),
    ]
    for minute, point_minute, draw in cases:
        now = NOW + timedelta(minutes=minute)
        point = (
            NOW + timedelta(minutes=point_minute) if point_minute is not None else None
        )
        state, evaluation, sample = evaluate_capture(
            capture(now, point), rule(), state, now
        )
        state, fact, decision = weekly_candidate(
            state,
            sample,
            evaluation,
            rule(),
            now,
            chooser=SimpleNamespace(random=lambda: draw),
        )
        repo.save_wellness_state(state)
        repo.append_wellness_history(
            now, evaluation, state, rule(), decision, fact is not None
        )
    # Reopen the repository as after a restart; the evidence remains intact.
    records = CareRepository(tmp_path).load_wellness_history()
    assert len(records) == 6
    assert records[0]["low_sample_count"] == 1
    assert records[1]["evaluation_state"] == "confirming_low_state"
    assert records[2]["evaluation_state"] == "duplicate_sample"
    assert records[2]["low_sample_count"] == 2
    assert records[3]["low_confirmed"] is True
    assert records[3]["candidate_created"] is True
    assert "冷却" in records[4]["decision"]
    assert records[5]["candidate_created"] is False
    assert records[5]["low_started_at"] == NOW.isoformat()
    assert stat.S_IMODE(repo.wellness_history_path.stat().st_mode) == 0o600
    assert "score" not in json.dumps(records)
    assert not any("capture" in row or "metrics" in row for row in records)


@pytest.mark.parametrize(
    "kind,reason", [("stale", "stale_source_sample"), ("missing", "source_unavailable")]
)
def test_source_failure_reason_survives_without_a_sample(tmp_path, kind, reason):
    repo = CareRepository(tmp_path)
    now = NOW + timedelta(hours=2)
    source = None if kind == "missing" else capture(now, NOW)
    state, evaluation, sample = evaluate_capture(
        source, rule(), empty_runtime_state(), now
    )
    assert sample is None
    repo.append_wellness_history(now, evaluation, state, rule(), evaluation["reason"])
    row = repo.load_wellness_history()[0]
    assert row["evaluation_reason"] == reason
    assert row["candidate_created"] is False


def test_retention_count_and_old_entries_are_pruned(tmp_path):
    repo = CareRepository(tmp_path)
    old = (NOW - timedelta(days=31)).isoformat()
    recent = (NOW - timedelta(days=1)).isoformat()
    repo._atomic_write(
        repo.wellness_history_path,
        {
            "schema_version": 1,
            "entries": [{"checked_at": old}] + [{"checked_at": recent}] * 2047,
        },
    )
    repo.append_wellness_history(NOW, {}, empty_runtime_state(), rule(), "等待样本")
    rows = repo.load_wellness_history()
    assert len(rows) == 2048
    assert all(row["checked_at"] != old for row in rows)
    repo.append_wellness_history(
        NOW + timedelta(minutes=15), {}, empty_runtime_state(), rule(), "等待样本"
    )
    assert len(repo.load_wellness_history()) == 2048


def test_byte_budget_keeps_history_readable(tmp_path):
    repo = CareRepository(tmp_path)
    repo._atomic_write(
        repo.wellness_history_path,
        {
            "schema_version": 1,
            "entries": [
                {"checked_at": NOW.isoformat(), "decision": "x" * 850}
                for _ in range(1000)
            ],
        },
    )
    repo.append_wellness_history(NOW, {}, empty_runtime_state(), rule(), "等待样本")
    assert repo.wellness_history_path.stat().st_size < 900_000
    assert repo.load_wellness_history()


def test_corrupt_history_is_not_overwritten(tmp_path):
    repo = CareRepository(tmp_path)
    repo.wellness_history_path.write_text("broken")
    with pytest.raises(CareStorageError):
        repo.append_wellness_history(NOW, {}, empty_runtime_state(), rule(), "等待样本")
    assert repo.wellness_history_path.read_text() == "broken"


def test_history_write_failure_does_not_interrupt_care():
    tree = ast.parse((Path(__file__).parents[1] / "main.py").read_text())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OPPOHealth"
    )
    method = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_record_wellness_history"
    )
    logger = Mock()
    namespace = {"logger": logger, "CareStorageError": CareStorageError}
    exec(
        compile(ast.Module(body=[method], type_ignores=[]), "<history>", "exec"),
        namespace,
    )
    fake = SimpleNamespace(
        _care_repository=SimpleNamespace(
            append_wellness_history=Mock(side_effect=CareStorageError("test"))
        )
    )
    namespace["_record_wellness_history"](fake, NOW, {}, {}, {}, "等待样本", False)
    logger.warning.assert_called_once()


def test_two_points_thirty_minutes_trigger_without_random_draw_and_keep_cooldown():
    settings = rule()
    state = empty_runtime_state()
    chooser = Mock()

    def tick(minute, category="Slow down"):
        nonlocal state
        now = NOW + timedelta(minutes=minute)
        page = capture(now)
        page["pages"]["wellness_home"]["data"]["metrics"]["category"] = category
        state, evaluation, sample = evaluate_capture(page, settings, state, now)
        state, fact, decision = weekly_candidate(
            state, sample, evaluation, settings, now, chooser=chooser
        )
        return evaluation, fact, decision

    assert tick(0)[1] is None
    evaluation, fact, _ = tick(30)
    assert state["low_sample_count"] == 2
    assert evaluation["low_confirmed"] is True
    assert fact is not None
    assert "同一测量时间点" in tick(30)[2]
    for minute in range(45, 270, 15):
        assert tick(minute)[1] is None
    assert tick(270)[1] is not None
    chooser.random.assert_not_called()


def test_normal_point_breaks_streak_and_less_than_thirty_minutes_waits():
    settings = rule()
    state = empty_runtime_state()
    for minute, category in [(0, "Slow down"), (15, "Good"), (30, "Slow down"), (45, "Slow down")]:
        now = NOW + timedelta(minutes=minute)
        page = capture(now)
        page["pages"]["wellness_home"]["data"]["metrics"]["category"] = category
        state, evaluation, sample = evaluate_capture(page, settings, state, now)
        state, fact, _ = weekly_candidate(state, sample, evaluation, settings, now)
        assert fact is None
    assert state["low_started_at"] == (NOW + timedelta(minutes=30)).isoformat()

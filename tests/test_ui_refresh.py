import json
from pathlib import Path
from unittest.mock import Mock

import local_capture as capture
import pytest


def screen(*labels):
    return {"width": 720, "height": 1280,
            "observations": [{"text": label, "bbox": [0.1, 0.24, 0.2, 0.03]} for label in labels]}


@pytest.fixture
def ui(tmp_path, monkeypatch):
    top = screen("Health", "Steps", "Calories", "Workout", "Activity")
    monkeypatch.setattr(capture, "UI_REFRESH_STATE", tmp_path / "refresh.json")
    monkeypatch.setattr(capture.time, "time", lambda: 10_000)
    monkeypatch.setattr(capture.time, "sleep", lambda _: None)
    monkeypatch.setattr(capture, "_go_home", lambda *a, **kw: top)
    monkeypatch.setattr(capture, "_is_home", lambda value: "Health" in capture._texts(value))
    monkeypatch.setattr(capture, "_assert_foreground", Mock())
    adb = Mock()
    monkeypatch.setattr(capture, "_adb", adb)
    return top, adb


def test_refresh_requires_indicator_and_returns_post_refresh_screen(ui, monkeypatch):
    top, adb = ui
    done = screen("Health", "Steps", "updated")
    read = Mock(side_effect=[screen("Updating data..."), done])
    monkeypatch.setattr(capture, "_capture", read)
    assert capture._refresh_home_if_due(top, Path("vision")) is done
    assert adb.call_count == 1
    assert json.loads(capture.UI_REFRESH_STATE.read_text())["status"] == "complete"
    assert capture.UI_REFRESH_STATE.stat().st_mode & 0o777 == 0o600


def test_recent_success_does_not_refresh_on_each_extra_read(ui, monkeypatch):
    top, adb = ui
    capture.UI_REFRESH_STATE.write_text(json.dumps({"attempted_at": 9_101, "status": "complete"}))
    read = Mock(side_effect=AssertionError("must not capture or swipe"))
    monkeypatch.setattr(capture, "_capture", read)
    assert capture._refresh_home_if_due(top, Path("vision")) is top
    adb.assert_not_called()
    read.assert_not_called()


def test_exact_interval_permits_next_refresh(ui, monkeypatch):
    top, adb = ui
    capture.UI_REFRESH_STATE.write_text(json.dumps({"attempted_at": 9_100, "status": "complete"}))
    monkeypatch.setattr(capture, "_capture", Mock(side_effect=[screen("Updating data..."), top]))
    capture._refresh_home_if_due(top, Path("vision"))
    assert adb.call_count == 1


@pytest.mark.parametrize("indicator,reason", [(True, "cloud_refresh_timeout")])
def test_stuck_indicator_still_fails_and_blocks_retry(ui, monkeypatch, indicator, reason):
    top, adb = ui
    monkeypatch.setattr(capture.time, "monotonic", Mock(side_effect=[0, 0, 46]))
    monkeypatch.setattr(capture, "_capture", lambda _: screen("Updating data...") if indicator else top)
    with pytest.raises(capture.CaptureError, match=reason):
        capture._refresh_home_if_due(top, Path("vision"))
    assert json.loads(capture.UI_REFRESH_STATE.read_text())["status"] == "failed"
    # 失败未满 UI_RETRY_MIN_GAP，仍然拒绝这一轮，不把 15 分钟冷却当重试间隔。
    with pytest.raises(capture.CaptureError, match="cloud_refresh_previous_incomplete"):
        capture._refresh_home_if_due(top, Path("vision"))
    assert adb.call_count == 1


def test_unseen_indicator_is_accepted_as_noop_instead_of_failing(ui, monkeypatch):
    """2026-11-19：看不到更新提示不再整轮判死，记 noop 继续读页面。"""
    top, adb = ui
    monkeypatch.setattr(capture.time, "monotonic", Mock(side_effect=[0, 0, 46]))
    monkeypatch.setattr(capture, "_capture", lambda _: top)
    returned = capture._refresh_home_if_due(top, Path("vision"))
    receipt = json.loads(capture.UI_REFRESH_STATE.read_text())
    assert receipt["status"] == "complete" and receipt["evidence"] == "noop"
    assert receipt["noop_streak"] == 1
    assert returned["_ui_refresh"] == {"evidence": "noop", "noop_streak": 1}
    assert adb.call_count == 1


def test_noop_streak_accumulates_across_attempts(ui, monkeypatch):
    top, _ = ui
    capture.UI_REFRESH_STATE.write_text(json.dumps({"attempted_at": 9_000, "status": "complete",
                                                    "noop_streak": 2}))
    monkeypatch.setattr(capture.time, "monotonic", Mock(side_effect=[0, 0, 46]))
    monkeypatch.setattr(capture, "_capture", lambda _: top)
    capture._refresh_home_if_due(top, Path("vision"))
    receipt = json.loads(capture.UI_REFRESH_STATE.read_text())
    assert receipt["noop_streak"] == 3


def test_failed_refresh_retries_after_minimum_gap(ui, monkeypatch):
    top, adb = ui
    capture.UI_REFRESH_STATE.write_text(json.dumps({"attempted_at": 10_000 - capture.UI_RETRY_MIN_GAP,
                                                    "status": "failed"}))
    monkeypatch.setattr(capture, "_capture", Mock(side_effect=[screen("Updating data..."), top]))
    capture._refresh_home_if_due(top, Path("vision"))
    assert adb.call_count == 1
    assert json.loads(capture.UI_REFRESH_STATE.read_text())["status"] == "complete"


def test_failed_refresh_blocked_inside_minimum_gap(ui):
    top, adb = ui
    capture.UI_REFRESH_STATE.write_text(json.dumps({"attempted_at": 10_000 - 5, "status": "failed"}))
    with pytest.raises(capture.CaptureError, match="cloud_refresh_previous_incomplete"):
        capture._refresh_home_if_due(top, Path("vision"))
    adb.assert_not_called()


def test_visible_value_change_counts_as_refresh(ui, monkeypatch):
    top, _ = ui
    refreshed = screen("Health", "Steps", "1792", "Calories", "Workout", "Activity")
    monkeypatch.setattr(capture.time, "monotonic", Mock(side_effect=[0, 0, 0, 46]))
    monkeypatch.setattr(capture, "_capture", Mock(side_effect=[top, refreshed]))
    returned = capture._refresh_home_if_due(top, Path("vision"))
    assert returned["_ui_refresh"] == {"evidence": "value_changed", "noop_streak": 0}


def test_visible_failure_stops_collection(ui, monkeypatch):
    top, _ = ui
    monkeypatch.setattr(capture, "_capture", lambda _: screen("Network error"))
    with pytest.raises(capture.CaptureError, match="cloud_refresh_failed"):
        capture._refresh_home_if_due(top, Path("vision"))


def test_navigation_reaches_top_before_refresh(ui, monkeypatch):
    top, adb = ui
    lower = screen("Health", "Weight")
    monkeypatch.setattr(capture, "_go_home", lambda *a, **kw: lower)
    monkeypatch.setattr(capture, "_capture", Mock(side_effect=[top, screen("Updating data..."), top]))
    capture._refresh_home_if_due(lower, Path("vision"))
    assert adb.call_count == 2
    assert adb.call_args_list[0].args[-1] == "400"
    assert adb.call_args_list[1].args[-1] == "650"


def test_visible_summary_while_scrolled_is_not_refresh_position(ui, monkeypatch):
    top, adb = ui
    partial = screen("Health", "Steps", "Calories", "Workout", "Activity")
    for item in partial["observations"]:
        item["bbox"][1] = 0.1
    monkeypatch.setattr(capture, "_go_home", lambda *a, **kw: partial)
    monkeypatch.setattr(capture, "_capture", Mock(side_effect=[top, screen("Updating data..."), top]))
    capture._refresh_home_if_due(partial, Path("vision"))
    assert adb.call_count == 2


def test_another_capture_cannot_pull_refresh_concurrently(ui):
    import fcntl
    top, adb = ui
    with capture.UI_REFRESH_STATE.with_suffix(".lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(capture.CaptureError, match="cloud_refresh_busy"):
            capture._refresh_home_if_due(top, Path("vision"))
    adb.assert_not_called()

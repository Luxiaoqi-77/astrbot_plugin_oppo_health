"""Exercise failure reporting without devices, models, or private data logging."""
import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from oppo_health import main


def plugin():
    instance = object.__new__(main.OPPOHealth)
    instance.config = {}
    instance._lock = asyncio.Lock()
    async def direct(_key, callback):
        return await callback()
    instance._singleflight = direct
    return instance


@pytest.mark.asyncio
@pytest.mark.parametrize("returncode,stdout,code", [
    (7, b"private stdout", "collector_exit_nonzero"),
    (0, b"private invalid json", "collector_invalid_json"),
])
async def test_process_failure_does_not_log_payload(returncode, stdout, code):
    instance = plugin()
    process = SimpleNamespace(returncode=returncode, communicate=AsyncMock(return_value=(stdout, b"private stderr")))
    with patch.object(main.asyncio, "create_subprocess_exec", AsyncMock(return_value=process)), \
            patch.object(main.logger, "warning") as warning:
        assert await instance._run(Path("local_capture.py")) is None
    logged = repr(warning.call_args_list)
    assert code in logged and "private" not in logged


@pytest.mark.asyncio
async def test_launch_failure_logs_class_without_exception_message():
    instance = plugin()
    with patch.object(main.asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError("private path"))), \
            patch.object(main.logger, "warning") as warning:
        with pytest.raises(OSError):
            await instance._run(Path("local_capture.py"))
    logged = repr(warning.call_args_list)
    assert "collector_launch_failed" in logged and "OSError" in logged
    assert "private path" not in logged


@pytest.mark.asyncio
async def test_timeout_stops_process_and_reports_timeout():
    instance = plugin()
    process = SimpleNamespace(communicate=AsyncMock(return_value=(b"", b"")))
    async def stop(_process, communication):
        communication.cancel()
        await asyncio.gather(communication, return_exceptions=True)
    instance._terminate_collector_process = AsyncMock(side_effect=stop)
    with patch.object(main.asyncio, "create_subprocess_exec", AsyncMock(return_value=process)), \
            patch.object(main.asyncio, "wait_for", AsyncMock(side_effect=asyncio.TimeoutError)), \
            patch.object(main.logger, "warning") as warning:
        assert await instance._run(Path("local_capture.py"), timeout=1) is None
    instance._terminate_collector_process.assert_awaited_once()
    assert "collector_timeout" in repr(warning.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("result,code", [
    (None, "collector_unavailable"),
    ({"reason": "health_app_not_responding", "pages": {}}, "health_app_not_responding"),
    ({"reason": "private unexpected details", "pages": {}}, "capture_not_fresh"),
    ({"reason": {"private": "details"}, "pages": {}}, "capture_not_fresh"),
])
async def test_capture_failure_reasons_are_allowlisted(result, code):
    instance = plugin()
    instance._run = AsyncMock(return_value=result)
    with patch.object(main.logger, "warning") as warning:
        assert await instance._capture_local_fields(["cycle_calendar"]) is None
    logged = repr(warning.call_args_list)
    assert code in logged and "cycle_calendar" in logged and "private" not in logged


@pytest.mark.asyncio
async def test_fresh_capture_still_passes_unchanged():
    instance = plugin()
    value = {"status": "ok", "pages": {"cycle_calendar": {
        "status": "ok", "data": {"source": "oppo_health_ui_ocr", "page": "cycle_calendar",
                                 "observed_at": datetime.now(main.TZ).isoformat()},
    }}}
    instance._run = AsyncMock(return_value=value)
    with patch.object(main.logger, "warning") as warning:
        assert await instance._capture_local_fields(["cycle_calendar"]) is value
    warning.assert_not_called()

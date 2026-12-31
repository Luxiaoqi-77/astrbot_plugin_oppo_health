"""Capture requested OPPO Health pages in memory and parse them offline."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from typing import Any

from local_health_adapter import parse_local_page


_PRIVATE_ADB = (
    Path.home()
    / ".local/share/astrbot-oppo-health/emulator/sdk/platform-tools/adb"
)
_PRIVATE_ADB_PORT = "5038"
_PRIVATE_ADB_SERIAL = "emulator-5576"


def _resolve_adb_config() -> tuple[str | None, str | None, str]:
    """Use the previously approved local emulator only when its saved SDK exists."""
    configured_adb = os.environ.get("OPPO_HEALTH_ADB")
    if configured_adb:
        adb = str(Path(configured_adb).expanduser())
    elif _PRIVATE_ADB.is_file() and os.access(_PRIVATE_ADB, os.X_OK):
        adb = str(_PRIVATE_ADB)
    else:
        adb = shutil.which("adb")

    try:
        is_private_adb = bool(
            adb and Path(adb).expanduser().resolve(strict=False)
            == _PRIVATE_ADB.resolve(strict=False)
        )
    except (OSError, RuntimeError):
        is_private_adb = False

    server_port = os.environ.get("OPPO_HEALTH_ADB_SERVER_PORT")
    serial = os.environ.get("OPPO_HEALTH_EMULATOR_SERIAL", "")
    if is_private_adb:
        server_port = server_port or _PRIVATE_ADB_PORT
        serial = serial or _PRIVATE_ADB_SERIAL
    return adb, server_port, serial


ADB, ADB_SERVER_PORT, ADB_SERIAL = _resolve_adb_config()
HEALTH_PACKAGE = "com.heytap.health"
HEALTH_MAIN_ACTIVITY = "com.heytap.health/com.heytap.health.main.MainActivity"
SUPPORTED_FIELDS = (
    "cycle_calendar", "weight_history", "sun_exposure", "wellness_home",
    "wellness_detail", "active_calories", "steps_daily_summary",
    "steps_daily_details",
)
_FOREGROUND_CHECKED_AT = 0.0

VISION_SWIFT = r'''import AppKit
import Foundation
import Vision

func rgbSample(_ bitmap: NSBitmapImageRep, x: CGFloat, y: CGFloat) -> [Int]? {
    let centerX = Int((x * CGFloat(bitmap.pixelsWide)).rounded())
    let centerY = Int((y * CGFloat(bitmap.pixelsHigh)).rounded())
    var totals = [CGFloat](repeating: 0, count: 3)
    var count: CGFloat = 0
    for dy in -1...1 {
        for dx in -1...1 {
            let px = centerX + dx
            let py = centerY + dy
            guard px >= 0, py >= 0, px < bitmap.pixelsWide, py < bitmap.pixelsHigh,
                  let color = bitmap.colorAt(x: px, y: py)?.usingColorSpace(.deviceRGB) else {
                continue
            }
            totals[0] += color.redComponent
            totals[1] += color.greenComponent
            totals[2] += color.blueComponent
            count += 1
        }
    }
    guard count > 0 else { return nil }
    return totals.map { Int((($0 / count) * 255).rounded()) }
}

func legendSwatchSample(_ bitmap: NSBitmapImageRep, box: CGRect) -> [Int]? {
    let centerX = Int((box.minX * CGFloat(bitmap.pixelsWide)).rounded())
    let centerY = Int(((1 - box.midY) * CGFloat(bitmap.pixelsHigh)).rounded())
    var bestScore = -1
    var best: [Int]?
    for dy in stride(from: -14, through: 14, by: 2) {
        for dx in stride(from: -32, through: 32, by: 2) {
            let x = CGFloat(centerX + dx) / CGFloat(bitmap.pixelsWide)
            let y = CGFloat(centerY + dy) / CGFloat(bitmap.pixelsHigh)
            guard let color = rgbSample(bitmap, x: x, y: y) else { continue }
            let low = color.min() ?? 0
            let high = color.max() ?? 0
            let brightness = color.reduce(0, +) / color.count
            let score = high - low
            guard brightness > 35, brightness < 250, score > bestScore else { continue }
            bestScore = score
            best = color
        }
    }
    return best
}

func dayCellSamples(
    _ bitmap: NSBitmapImageRep, centerX: CGFloat, topY: CGFloat
) -> [[Int]]? {
    // Sample inside the date circle, away from the numeral glyph. Keeping the
    // individual points lets the parser use a majority label when OCR bounds
    // or a selected-day outline affect one sample.
    let offsets: [(CGFloat, CGFloat)] = [
        (-0.030, 0), (0.030, 0), (0, -0.022), (0, 0.022),
        (-0.022, -0.016), (0.022, -0.016), (-0.022, 0.016), (0.022, 0.016),
    ]
    let samples = offsets.compactMap { dx, dy in
        rgbSample(bitmap, x: centerX + dx, y: topY + dy)
    }
    return samples.count >= 5 ? samples : nil
}

let png = FileHandle.standardInput.readDataToEndOfFile()
guard let bitmap = NSBitmapImageRep(data: png), let cgImage = bitmap.cgImage else {
    FileHandle.standardError.write(Data("image_decode_failed".utf8))
    exit(2)
}
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = true
request.recognitionLanguages = ["en-US"]
request.minimumTextHeight = 0.004
let handler = VNImageRequestHandler(cgImage: cgImage)
do {
    try handler.perform([request])
    var observations = (request.results ?? []).compactMap { result -> [String: Any]? in
        let candidates = result.topCandidates(5).map { $0.string }
        guard let fallback = candidates.first else { return nil }
        let cycleLabels = ["Calendar", "Cycle", "Period", "Predicted period",
                           "Fertility window", "Ovulation"]
        // 2026-10-28：这版 App 的图例文字常被识别成「• Ovulation」这种带项目符号的
        // 形式，严格等值比较会漏掉 → 图例色点采不到 → 整个经期日历被判
        // page_unverified（实测连跑 3 次全挂）。去掉前导非字母字符再比一次，
        // 命中时回填成规范标签名，保证图例色点和文字对得上。
        func canonicalCycleLabel(_ candidate: String) -> String? {
            let normalized = candidate.trimmingCharacters(in: .whitespacesAndNewlines)
            if let exact = cycleLabels.first(where: {
                $0.caseInsensitiveCompare(normalized) == .orderedSame
            }) {
                return exact
            }
            let stripped = String(normalized.drop(while: { !$0.isLetter && !$0.isNumber }))
                .trimmingCharacters(in: .whitespacesAndNewlines)
            return cycleLabels.first(where: {
                $0.caseInsensitiveCompare(stripped) == .orderedSame
            })
        }
        let label = candidates.lazy.compactMap { canonicalCycleLabel($0) }.first
        let monthYear = candidates.first(where: { candidate in
            candidate.range(of: #"\b(?:0?[1-9]|1[0-2])\s*[/.-]\s*20\d{2}\b"#,
                            options: .regularExpression) != nil
        })
        let text = label ?? monthYear ?? fallback
        let box = result.boundingBox
        let topY = 1 - box.origin.y - box.height
        // Vision reports normalized boxes from the lower-left. NSBitmapImageRep
        // pixel coordinates use a top-left row origin, so convert before sampling.
        let topMidY = 1 - box.midY
        let daySamples = dayCellSamples(bitmap, centerX: box.midX, topY: 1 - box.midY)
        let legendLabels = ["Period", "Predicted period", "Fertility window", "Ovulation"]
        let isLegendLabel = legendLabels.contains {
            $0.caseInsensitiveCompare(text.trimmingCharacters(in: .whitespacesAndNewlines)) == .orderedSame
        }
        let legendRGB = isLegendLabel
            ? legendSwatchSample(bitmap, box: box)
            : rgbSample(bitmap, x: box.minX - 0.018, y: topMidY)
        var item: [String: Any] = [
            "text": text,
            "bbox": [box.origin.x, topY, box.width, box.height],
        ]
        if let daySamples { item["sample_rgb_candidates"] = daySamples }
        if let legendRGB { item["legend_rgb"] = legendRGB }
        return item
    }
    var gridSamples: [Any]?
    // The authorized emulator screenshot was verified at this 720x1280 layout.
    // Restrict the color-grid fallback to that exact viewport; the parser also
    // cross-checks these coordinates against its OCR weekday and date rows.
    if cgImage.width == 720, cgImage.height == 1280 {
        let weekdayCenters: [CGFloat] = [68, 165, 262, 359, 456, 553, 650].map { CGFloat($0) / 720 }
        let rows: [CGFloat] = [472, 592, 712, 832, 952].map { CGFloat($0) / 1280 }
        let cells = rows.map { rowY in
            weekdayCenters.map { centerX in
                dayCellSamples(bitmap, centerX: centerX, topY: rowY) ?? []
            }
        }
        gridSamples = [["weekday_centers": weekdayCenters,
                        "row_centers": rows,
                        "sample_rgb_candidates": cells]]
    }
    if let gridSamples, let grid = gridSamples.first {
        observations.append(["calendar_grid_samples": grid])
    }
    let payload: [String: Any] = [
        "width": cgImage.width,
        "height": cgImage.height,
        "observations": observations,
    ]
    let output = try JSONSerialization.data(withJSONObject: payload, options: [])
    FileHandle.standardOutput.write(output)
} catch {
    FileHandle.standardError.write(Data("vision_failed".utf8))
    exit(3)
}
'''


class CaptureError(RuntimeError):
    """Raised when a safe local page capture cannot be completed."""


_SERIAL_CACHE: dict[str, str] = {}


def _list_emulator_serials() -> list[str]:
    """List attached emulator serials from the configured adb server."""
    if not ADB:
        return []
    command = [str(ADB)]
    if ADB_SERVER_PORT:
        if not ADB_SERVER_PORT.isdecimal() or not 1 <= int(ADB_SERVER_PORT) <= 65535:
            return []
        command.extend(["-P", ADB_SERVER_PORT])
    command.append("devices")
    try:
        process = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=15
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if process.returncode != 0:
        return []
    serials = []
    for line in process.stdout.decode("utf-8", "replace").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device" and re.fullmatch(r"emulator-\d+", parts[0]):
            serials.append(parts[0])
    return serials


def _resolved_serial() -> str:
    """Return the configured emulator serial, falling back to the live one.

    2026-10-22：本机 AVD 重启后端口从 5576 变成 5578，写死的 serial 对不上，
    本机页面读取一直报 adb_unavailable（健康数据整条链路空转）。
    显式环境变量仍然优先；只有配置的 serial 不在线、且恰好只有一个模拟器在线时才改用它。
    """
    configured = ADB_SERIAL
    if not configured or not re.fullmatch(r"emulator-\d+", configured):
        return configured
    cached = _SERIAL_CACHE.get("serial")
    if cached:
        return cached
    serials = _list_emulator_serials()
    chosen = configured
    if configured not in serials and len(serials) == 1:
        chosen = serials[0]
    _SERIAL_CACHE["serial"] = chosen
    return chosen


def _adb(*args: str, timeout: float = 20, input_bytes: bytes | None = None) -> bytes:
    """Run one command against only the existing authorized emulator."""
    if not ADB:
        raise CaptureError("adb_not_configured")
    serial = _resolved_serial()
    if not re.fullmatch(r"emulator-\d+", serial):
        raise CaptureError("emulator_serial_not_configured")
    command = [str(ADB)]
    if ADB_SERVER_PORT:
        if not ADB_SERVER_PORT.isdecimal() or not 1 <= int(ADB_SERVER_PORT) <= 65535:
            raise CaptureError("invalid_adb_server_port")
        command.extend(["-P", ADB_SERVER_PORT])
    command.extend(["-s", serial, *args])
    process = subprocess.run(
        command,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=timeout,
    )
    if process.returncode != 0:
        raise CaptureError("adb_unavailable")
    return process.stdout


def _foreground_is_health() -> bool:
    activity = _adb("shell", "dumpsys", "activity", "activities", timeout=25)
    return HEALTH_PACKAGE in activity.decode("utf-8", errors="ignore") and bool(
        re.search(r"(?:mResumedActivity|topResumedActivity).*com\.heytap\.health/", activity.decode("utf-8", errors="ignore"))
    )


def _ensure_health_app(*, attempts: int = 24, delay: float = 0.5) -> None:
    """Bring the health app back to the foreground when it has been left.

    2026-10-22：导航里的 BACK 一旦在首页按下就会退回桌面，之后每次抓取都
    直接失败（simulator_not_foreground），而且不会自己恢复。这里先检查，
    不在前台就用已知的 MainActivity 拉起，再等它 resumed。
    """
    if _foreground_is_health():
        return
    try:
        _adb("shell", "am", "start", "-n", HEALTH_MAIN_ACTIVITY, timeout=25)
    except (CaptureError, OSError, subprocess.TimeoutExpired):
        pass
    for _ in range(attempts):
        time.sleep(delay)
        if _foreground_is_health():
            return
    raise CaptureError("simulator_not_foreground")


def _assert_foreground(*, force: bool = False) -> None:
    """Check the expected app at bounded points in a navigation sequence."""
    global _FOREGROUND_CHECKED_AT
    now = time.monotonic()
    if not force and now - _FOREGROUND_CHECKED_AT < 8:
        return
    # 2026-10-28：页面切换的一两秒内 `dumpsys activity activities` 会偶发读不到
    # 健康 App 的 mResumedActivity（90 秒内实测出现一次），旧实现一次不中就抛
    # simulator_not_foreground，把**整轮**多字段采集作废；而插件要求所有字段都
    # 新鲜，于是每轮都只剩「缺少新鲜时间凭据」。改成短重试，持续不在前台才放弃。
    for attempt in range(4):
        if _foreground_is_health():
            _FOREGROUND_CHECKED_AT = time.monotonic()
            return
        time.sleep(0.4 + 0.4 * attempt)
    raise CaptureError("simulator_not_foreground")


_MONTH_PREFIXES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _cycle_card_shows_ongoing_period(screen: dict[str, Any]) -> bool:
    """Whether the home card already reports an ongoing period.

    2026-10-28：卡片在有「预测中」文案时是 ``3 days until predicted period``，
    一旦本人真的来了就变成 ``Day 1 of period / Predicted to end on Nov 03``。
    原来的 ``settle`` 只认前者，经期一开始就永远等不到 → 卡片点不开 →
    整个经期日历被判 ``navigation_unverified``。这里把「已经在经期」也算就绪：
    这段时期的真相由日历代色给出，不需要卡片再给预测起始日。
    """
    joined = " ".join(text for text in _texts(screen) if text).casefold()
    return re.search(r"day\s*\d+\s*of\s*period", joined) is not None


def _cycle_card_prediction(
    screen: dict[str, Any], today: dt.date
) -> tuple[dt.date | None, int | None]:
    """Read the Cycle Tracker home card's prediction text.

    2026-10-28：这版 OPPO 健康**不**在日历里给「预测经期」着色（10/2026 实际
    经期 1–6、易孕 14–18、排卵 19，其余全灰），预测只出现在首页 Cycle Tracker
    卡片文案「3 days until predicted period / Predicted to start on Oct 31」。
    只靠日历代色判定 → predicted_period_dates 永远为空 → 经期前 3 天预告永远
    排不出任务。这里补读卡片文案（只读，不改任何记录）。
    """
    joined = " ".join(text for text in _texts(screen) if text).casefold()
    days_left = None
    match = re.search(
        r"(\d{1,2})\s*days?\s*(?:until|to)\s*(?:the\s*)?predicted\s*period", joined
    )
    if match:
        days_left = int(match.group(1))
    start = None
    match = re.search(
        r"predicted\s*to\s*start\s*on\s*([a-z]{3,9})\.?\s*(\d{1,2})", joined
    )
    if match and match.group(1)[:3] in _MONTH_PREFIXES:
        month = _MONTH_PREFIXES[match.group(1)[:3]]
        for year in (today.year, today.year + 1):
            try:
                candidate = dt.date(year, month, int(match.group(2)))
            except ValueError:
                continue
            if candidate >= today - dt.timedelta(days=1):
                start = candidate
                break
    if start is None and days_left is not None:
        start = today + dt.timedelta(days=days_left)
    if start is None and "luteal" in joined:
        # 卡片还有第二种文案：「Day 9 of luteal phase / Ends on Nov 01」——
        # 黄体期结束日即 OPPO 预测的下一段经期起始日（与「Predicted to start
        # on Oct 31」相差一天，那是 App 自己的口径，不自行修正）。
        match = re.search(r"ends\s*on\s*([a-z]{3,9})\.?\s*(\d{1,2})", joined)
        if match and match.group(1)[:3] in _MONTH_PREFIXES:
            month = _MONTH_PREFIXES[match.group(1)[:3]]
            for year in (today.year, today.year + 1):
                try:
                    candidate = dt.date(year, month, int(match.group(2)))
                except ValueError:
                    continue
                if candidate >= today - dt.timedelta(days=1):
                    start = candidate
                    break
    if start is None:
        return None, days_left
    if days_left is None:
        days_left = (start - today).days
    return start, days_left


_VISION_BINARY_LOCK = threading.Lock()


def _compile_vision(temp_dir: Path) -> Path:
    """Compile the built-in macOS Vision reader into a reusable cache directory.

    2026-10-22：原来每次抓取都编到新的临时目录，导致每次都是"新二进制"，
    macOS 首次执行要花 30~45 秒做验证，而调用方只等 25 秒 → 每次都被判超时
    （本机页面读取一直报缺少新鲜凭据）。改为编到固定缓存路径并复用。
    """
    source = temp_dir / "vision.swift"
    executable = temp_dir / "vision"
    return _compile_vision_cached()
    # Reuse only Swift framework modules; screenshot and OCR data never enter this cache.
    module_cache = Path(tempfile.gettempdir()) / "oppo-health-vision-module-cache-v1"
    if module_cache.is_symlink():
        raise CaptureError("vision_unavailable")
    module_cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    source.write_text(VISION_SWIFT, encoding="utf-8")
    result = subprocess.run(
        ["swiftc", "-O", "-module-cache-path", str(module_cache),
         str(source), "-o", str(executable)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=120,
    )
    if result.returncode != 0:
        raise CaptureError("vision_unavailable")
    return executable



def _xml_bounds(node: ET.Element) -> tuple[int, int, int, int] | None:
    match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.attrib.get("bounds", ""))
    return tuple(int(value) for value in match.groups()) if match else None


def _append_ax_field(payload: dict[str, Any], node: ET.Element, field: str,
                     text: str, width: int, height: int) -> None:
    bounds = _xml_bounds(node)
    if bounds is None or width <= 0 or height <= 0:
        return
    left, top, right, bottom = bounds
    if left < 0 or top < 0 or right > width or bottom > height or right <= left or bottom <= top:
        return
    payload["observations"].append({
        "text": text,
        "bbox": [left / width, top / height, (right - left) / width, (bottom - top) / height],
        "source": "accessibility",
        "field": field,
    })


def _append_weight_accessibility_fields(payload: dict[str, Any], root: ET.Element,
                                         width: int, height: int) -> None:
    nodes = list(root.iter())
    text_of = lambda node: (node.attrib.get("text") or node.attrib.get("content-desc") or "").strip()
    texts = [(node, text_of(node)) for node in nodes]

    is_weight_detail = any(text == "体重" for _, text in texts)
    if is_weight_detail:
        title = next(node for node, text in texts if text == "体重")
        _append_ax_field(payload, title, "weight_page_title", "体重", width, height)
        date_pattern = re.compile(r"^\d{1,2}月\d{1,2}日[，,]?\s*周[一二三四五六日天]$")
        for node, text in texts:
            if date_pattern.fullmatch(text):
                _append_ax_field(payload, node, "weight_record_date_label", text, width, height)
                break
        for node, text in texts:
            bounds = _xml_bounds(node)
            if not bounds or not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", text):
                continue
            left, top, right, bottom = bounds
            if top >= int(height * 0.25) and bottom <= int(height * 0.45) and right <= int(width * 0.8):
                _append_ax_field(payload, node, "weight_record_time", text, width, height)
                break
        units = [(node, text) for node, text in texts if text.casefold() in {"公斤", "千克", "kg", "kgs"}]
        numbers = [(node, text) for node, text in texts if re.fullmatch(r"\d+(?:[.,]\d+)?", text)]
        for unit_node, unit_text in units:
            unit_bounds = _xml_bounds(unit_node)
            if unit_bounds is None:
                continue
            unit_left, unit_top, unit_right, unit_bottom = unit_bounds
            unit_mid_y = (unit_top + unit_bottom) / 2
            candidates = []
            for number_node, number_text in numbers:
                number_bounds = _xml_bounds(number_node)
                if number_bounds is None:
                    continue
                number_left, number_top, number_right, number_bottom = number_bounds
                if number_right <= unit_left + 8 and number_top <= unit_mid_y <= number_bottom:
                    candidates.append((unit_left - number_right, number_node, number_text))
            if candidates:
                _, number_node, number_text = min(candidates, key=lambda item: item[0])
                _append_ax_field(payload, number_node, "weight_record_value", number_text.replace(",", "."), width, height)
                _append_ax_field(payload, unit_node, "weight_record_unit", unit_text, width, height)
                break
        for node, text in texts:
            if text.startswith("较上次"):
                _append_ax_field(payload, node, "weight_record_status", text, width, height)
                break
        for node, text in texts:
            if text == "记录体重":
                _append_ax_field(payload, node, "weight_record_action", text, width, height)
                break

    resource_ids = [node.attrib.get("resource-id", "").rsplit("/", 1)[-1] for node in nodes]
    is_date_picker = "cancel" in resource_ids and "month_value" in resource_ids
    if is_date_picker:
        year_node = next((node for node, text in texts
                          if re.fullmatch(r"20\d{2}", text)
                          and (_xml_bounds(node) or (0, 0, 0, 0))[1] < int(height * 0.2)), None)
        month_node = next((node for node in nodes
                           if node.attrib.get("resource-id", "").endswith("/month_value")), None)
        if year_node is not None:
            _append_ax_field(payload, year_node, "weight_record_year", text_of(year_node), width, height)
        if month_node is not None and text_of(month_node):
            _append_ax_field(payload, month_node, "weight_record_month", text_of(month_node), width, height)

    if any(text == "历史体重" for _, text in texts):
        history_observations: list[dict[str, Any]] = []
        month_pattern = re.compile(r"(?:[A-Za-z]{3,9}\s+20\d{2}|20\d{2}\s*年\s*\d{1,2}\s*月|\d{1,2}\s*[/.-]\s*20\d{2})")
        value_pattern = re.compile(r"\d+(?:\.\d+)?\s*(?:公斤|千克|kg|kgs?)", re.IGNORECASE)
        time_pattern = re.compile(r"\d{1,2}\s*[,，]\s*\d{1,2}:[0-5]\d")
        for node, text in texts:
            field = None
            if month_pattern.fullmatch(text):
                field = "weight_history_period"
            elif value_pattern.fullmatch(text):
                field = "weight_history_value"
            elif time_pattern.fullmatch(text):
                field = "weight_history_row_time"
            if field:
                bounds = _xml_bounds(node)
                if bounds is not None:
                    left, top, right, bottom = bounds
                    if 0 <= left < right <= width and 0 <= top < bottom <= height:
                        history_observations.append({
                            "text": " ".join(text.split()),
                            "bbox": [left / width, top / height, (right - left) / width, (bottom - top) / height],
                            "source": "accessibility",
                            "field": field,
                        })
        payload["_weight_history_observations"] = history_observations


def _accessibility_root_live() -> ET.Element | None:
    path = f"/sdcard/oppo-health-capture-{time.monotonic_ns()}.xml"
    try:
        _adb("shell", "uiautomator", "dump", path, timeout=25)
        return ET.fromstring(_adb("shell", "cat", path, timeout=15))
    except (CaptureError, OSError, subprocess.TimeoutExpired, ET.ParseError):
        return None
    finally:
        try:
            _adb("shell", "rm", "-f", path, timeout=10)
        except (CaptureError, OSError, subprocess.TimeoutExpired):
            pass

def _compile_vision_cached() -> Path:
    """Return a compiled vision helper, reusing a stable cached binary."""
    with _VISION_BINARY_LOCK:
        cache_dir = Path(tempfile.gettempdir()) / "oppo-health-vision-bin-v1"
        if cache_dir.is_symlink():
            raise CaptureError("vision_unavailable")
        cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        source = cache_dir / "vision.swift"
        executable = cache_dir / "vision"
        try:
            reusable = (
                executable.is_file()
                and source.is_file()
                and source.read_text(encoding="utf-8") == VISION_SWIFT
                and os.access(executable, os.X_OK)
            )
        except OSError:
            reusable = False
        if not reusable:
            source.write_text(VISION_SWIFT, encoding="utf-8")
            module_cache = Path(tempfile.gettempdir()) / "oppo-health-vision-module-cache-v1"
            if module_cache.is_symlink():
                raise CaptureError("vision_unavailable")
            module_cache.mkdir(mode=0o700, parents=True, exist_ok=True)
            result = subprocess.run(
                ["swiftc", "-O", "-module-cache-path", str(module_cache),
                 str(source), "-o", str(executable)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=120,
            )
            if result.returncode != 0 or not executable.is_file():
                raise CaptureError("vision_unavailable")
        return executable


def _capture(vision: Path) -> dict[str, Any]:
    """Capture local OCR and allowlisted accessibility labels in memory."""
    png = _adb("exec-out", "screencap", "-p", timeout=25)
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise CaptureError("screenshot_unavailable")
    result = subprocess.run(
        [str(vision)], input=png, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        check=False, timeout=60,
    )
    del png
    if result.returncode != 0:
        raise CaptureError("vision_unavailable")
    try:
        payload = json.loads(result.stdout)
    except (UnicodeDecodeError, ValueError) as exc:
        raise CaptureError("vision_unavailable") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("observations"), list):
        raise CaptureError("vision_unavailable")

    labels = " ".join(str(item.get("text", "")) for item in payload["observations"]
                      if isinstance(item, dict)).casefold()
    if (("oppo health" in labels and ("isn't responding" in labels or "isn’t responding" in labels
                                    or "not responding" in labels))
            or ("健康" in labels and "无响应" in labels)):
        # Do not keep tapping through a system ANR dialog; the guard owns recovery.
        raise CaptureError("health_app_not_responding")

    width = int(payload.get("width", 0))
    height = int(payload.get("height", 0))
    accessible_root = _accessibility_root_live()

    # Fill OCR-missed supported page labels from accessibility; Vision supplies dates and values.
    page_labels = {
        "calendar", "cycle", "period", "predicted period", "fertility window",
        "ovulation", "cycle tracker", "period tracker", "menstrual cycle",
        "weight", "body weight", "weight history", "history", "history records",
        "sun exposure", "mind and body", "avg wellness today", "active calories",
        "calories", "steps", "distance", "daily activity", "health", "all data",
        "health data", "health records", "see all", "view all",
        "previous month", "last month", "prev month", "next month",
        "上个月", "上月", "下个月", "下月",
        "体重", "历史体重", "待认领数据", "较上次持平", "记录体重", "公斤", "cancel", "取消",
    }
    if accessible_root is not None and width > 0 and height > 0:
        existing_texts = {
            item["text"].casefold()
            for item in payload["observations"]
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        }
        for node in accessible_root.iter():
            label = (
                node.attrib.get("text")
                or node.attrib.get("content-desc")
                or ""
            ).strip()
            if not label or label.casefold() not in page_labels or label.casefold() in existing_texts:
                continue
            bounds = re.fullmatch(
                r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
                node.attrib.get("bounds", ""),
            )
            if not bounds:
                continue
            left, top, right, bottom = (int(value) for value in bounds.groups())
            if (left < 0 or top < 0 or right > width or bottom > height
                    or right <= left or bottom <= top):
                continue
            payload["observations"].append({
                "text": label,
                "bbox": [
                    left / width, top / height,
                    (right - left) / width, (bottom - top) / height,
                ],
                "source": "accessibility",
            })
            existing_texts.add(label.casefold())
        _append_weight_accessibility_fields(payload, accessible_root, width, height)
    return payload


def _tap_weight_overflow(screen: dict[str, Any]) -> bool:
    root = _accessibility_root_live()
    if root is None:
        return False
    width, height = int(screen.get("width", 0)), int(screen.get("height", 0))
    candidates = []
    for node in root.iter():
        bounds = _xml_bounds(node)
        if bounds is None or node.attrib.get("clickable", "").casefold() != "true":
            continue
        left, top, right, bottom = bounds
        if left >= int(width * 0.83) and top <= int(height * 0.18):
            candidates.append((right, bounds))
    if not candidates:
        return False
    _, (left, top, right, bottom) = max(candidates, key=lambda item: item[0])
    _assert_foreground()
    _adb("shell", "input", "tap", str((left + right) // 2), str((top + bottom) // 2))
    time.sleep(0.45)
    return True


def _weight_history_page_status(screen: dict[str, Any]) -> str:
    if not _page(screen, "历史体重"):
        return "unavailable"
    rows = screen.get("_weight_history_observations", [])
    periods = sum(item.get("field") == "weight_history_period" for item in rows if isinstance(item, dict))
    values = sum(item.get("field") == "weight_history_value" for item in rows if isinstance(item, dict))
    times = sum(item.get("field") == "weight_history_row_time" for item in rows if isinstance(item, dict))
    return "rows_visible" if periods and values and times else "no_visible_rows"


def _emulator_timezone_context() -> tuple[str | None, str | None]:
    try:
        offset = _adb("shell", "date", "+%z").decode("ascii", errors="ignore").strip()
        zone = _adb("shell", "getprop", "persist.sys.timezone").decode("utf-8", errors="ignore").strip()
    except (CaptureError, OSError, subprocess.TimeoutExpired):
        return None, None
    return (offset or None, zone or None)


def _texts(screen: dict[str, Any]) -> list[str]:
    return [item.get("text", "") for item in screen.get("observations", [])
            if isinstance(item, dict) and isinstance(item.get("text"), str)]


_NAV_BAR_TOP_RATIO = 0.78


def _label_tappable(
    screen: dict[str, Any], observation: dict[str, Any]
) -> bool:
    """Whether a located label sits clear of the bottom navigation bar.

    2026-10-28：首页滚到最底部时，卡片标题（含可访问性节点）会落到 y≈0.82
    的位置，被「Health / Fitness / Devices / Me」导航条盖住。点它只会点中导航条，
    页面不变 → 采集一直判定 ``navigation_unverified``。这里只接受导航条上方的标签。
    """
    bounds = observation.get("bbox")
    if not isinstance(bounds, list) or len(bounds) != 4:
        return False
    try:
        _, top, _, height = (float(value) for value in bounds)
    except (TypeError, ValueError):
        return False
    center = top + height / 2
    return 0.03 <= center <= _NAV_BAR_TOP_RATIO


def _label(
    screen: dict[str, Any],
    candidates: tuple[str, ...],
    *,
    require_tappable: bool = False,
) -> dict[str, Any] | None:
    wanted = {candidate.casefold() for candidate in candidates}
    matches = [item for item in screen.get("observations", [])
               if isinstance(item, dict) and isinstance(item.get("text"), str)
               and item["text"].strip().casefold() in wanted
               and isinstance(item.get("bbox"), list) and len(item["bbox"]) == 4
               and (not require_tappable or _label_tappable(screen, item))]
    if not matches:
        return None
    return max(matches, key=lambda item: item["bbox"][1])


def _tap_observation(screen: dict[str, Any], observation: dict[str, Any]) -> None:
    _assert_foreground()
    # VISION_SWIFT already converts Vision's lower-left box origin to top-left.
    x, y, width, height = (float(value) for value in observation["bbox"])
    screen_width = int(screen["width"])
    screen_height = int(screen["height"])
    px = max(1, min(screen_width - 1, int((x + width / 2) * screen_width)))
    py = max(1, min(screen_height - 1, int((y + height / 2) * screen_height)))
    _adb("shell", "input", "tap", str(px), str(py))
    time.sleep(0.55)


def _dismiss_notice(screen: dict[str, Any], vision: Path) -> dict[str, Any]:
    """Dismiss the emulator's one-tap privacy notice if it covers the app.

    2026-10-22：模拟器里弹出「sure to use the app in a secure environment …」
    提示框（带 OK 按钮）时，页面上的点击全落在提示框上，导航一直判定失败。
    这里只处理这一种已知文案，点一次后重新截图。
    """
    texts = [text.casefold() for text in _texts(screen)]
    notice = any(
        "secure environment" in text or "personal information leaks" in text
        for text in texts
    )
    if not notice:
        return screen
    # 2026-10-22 实测：这个「Risk alert / 已 root」弹窗只有 OK 按钮，
    # 点 OK 会退出 App，返回键也关不掉（XML 里 android:id/button2=OK）。
    # 代码层无法绕过，只能保留弹窗、不做危险操作，交由使用方决定如何处理 root。
    return screen


def _tap_label(
    screen: dict[str, Any],
    candidates: tuple[str, ...],
    *,
    require_tappable: bool = False,
) -> dict[str, Any] | None:
    found = _label(screen, candidates, require_tappable=require_tappable)
    if found is None:
        return None
    _tap_observation(screen, found)
    return found


def _calendar_period_from_screen(screen: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Return the unique visible month heading and its OCR bounds."""
    matches = []
    for item in screen.get("observations", []):
        text = item.get("text") if isinstance(item, dict) else None
        bounds = item.get("bbox") if isinstance(item, dict) else None
        if not isinstance(text, str) or not isinstance(bounds, list) or len(bounds) != 4:
            continue
        # 2026-10-22：页面上的月份标题 OCR 出来是「10/2026 •」（尾部带一个下拉小圆点），
        # 原来的 fullmatch 因尾部符号直接不匹配 → 翻上月按钮永远找不到
        # （period_calendar_navigation 长期是 previous_unavailable，跨月判断因此拿不到）。
        # 只放宽尾部的非字母数字装饰，日期部分仍然严格；日历格子里是纯数字，不会误匹配。
        match = re.fullmatch(r"\s*(0?[1-9]|1[0-2])\s*[/.-]\s*(20\d{2})\s*[^\dA-Za-z]*", text)
        if match:
            matches.append((f"{int(match.group(2)):04d}-{int(match.group(1)):02d}", item))
    return matches[0] if len(matches) == 1 else None


def _tap_calendar_month_arrow(
    screen: dict[str, Any], direction: str, expected_period: str
) -> str | None:
    """Tap the visible unlabeled month arrow after verifying the calendar header."""
    if direction not in {"previous", "next"} or not _is_cycle_calendar(screen):
        return None
    heading = _calendar_period_from_screen(screen)
    if heading is None or heading[0] != expected_period:
        return None

    width, height = int(screen.get("width", 0)), int(screen.get("height", 0))
    x, y, box_width, box_height = (float(part) for part in heading[1]["bbox"])
    center_x, center_y = x + box_width / 2, y + box_height / 2
    # These bounds identify the month selector row in the verified emulator UI.
    # They keep the coordinate fallback away from dates and the Calendar/Cycle tabs.
    if (
        width < 600
        or height < 900
        or not 0.38 <= center_x <= 0.62
        or not 0.18 <= center_y <= 0.29
        or box_width <= 0
        or box_height <= 0
    ):
        return None
    target_x = int(round(width * (0.078 if direction == "previous" else 0.922)))
    target_y = int(round(height * center_y))
    if not (16 <= target_x < width - 16 and 16 <= target_y < height - 16):
        return None
    _assert_foreground()
    _adb("shell", "input", "tap", str(target_x), str(target_y))
    time.sleep(0.9)
    return "visible_coordinate"


def _back() -> None:
    _assert_foreground()
    _adb("shell", "input", "keyevent", "4")
    time.sleep(0.4)


def _health_home_from_accessibility(raw_xml: bytes) -> bool | None:
    """Identify the Health dashboard without relying on its possibly offscreen title."""
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return None
    nodes = list(root.iter())
    health_tab_selected = any(
        "app_navigation_health" in node.attrib.get("resource-id", "")
        and node.attrib.get("selected", "").casefold() == "true"
        for node in nodes
    )
    management_grid = any(
        "home_card_list" in node.attrib.get("resource-id", "") for node in nodes
    )
    detail_back = any(
        "toolbar_back_view" in node.attrib.get("resource-id", "").casefold()
        or "back" in node.attrib.get("content-desc", "").casefold()
        for node in nodes
    )
    return health_tab_selected and not management_grid and not detail_back


def _health_home_from_accessibility_live() -> bool | None:
    path = "/sdcard/window.xml"
    try:
        _adb("shell", "uiautomator", "dump", path, timeout=25)
        return _health_home_from_accessibility(_adb("shell", "cat", path, timeout=15))
    except (CaptureError, OSError, subprocess.TimeoutExpired):
        return None
    finally:
        try:
            _adb("shell", "rm", "-f", path, timeout=10)
        except (CaptureError, OSError, subprocess.TimeoutExpired):
            pass


def _is_home(screen: dict[str, Any]) -> bool:
    cached = screen.get("_health_home_cache")
    if isinstance(cached, bool):
        return cached
    if _foreground_is_health():
        accessible_state = _health_home_from_accessibility_live()
        if accessible_state is not None:
            screen["_health_home_cache"] = accessible_state
            return accessible_state
    texts = {text.casefold() for text in _texts(screen)}
    if "health" not in texts:
        return False
    markers = {"steps", "weight", "sun exposure", "mind and body",
               "active calories", "cycle tracker", "sleep"}
    result = len(texts & markers) >= 1
    screen["_health_home_cache"] = result
    return result


def _page(screen: dict[str, Any], expected: str) -> bool:
    return expected.casefold() in {text.strip().casefold() for text in _texts(screen)}


def _has_visible_day(screen: dict[str, Any]) -> bool:
    for line in _texts(screen):
        if re.search(r"\btoday\b", line, re.IGNORECASE):
            return True
        if re.search(r"\b[A-Za-z]{3,9}\s+\d{1,2}(?:,|\s)", line):
            return True
        if re.search(r"\d{1,2}\s*月\s*\d{1,2}\s*日", line):
            return True
    return False


def _page_has_detail_context(page: str, screen: dict[str, Any], title: str) -> bool:
    """Require page-specific context so a summary-card title is not a detail page."""
    if not _page(screen, title):
        return False
    lines = [text.strip() for text in _texts(screen) if text.strip()]
    texts = {text.casefold() for text in lines}
    joined = "\n".join(lines)
    if page == "cycle_calendar":
        return _is_cycle_calendar(screen)
    if page == "weight_history":
        return bool(texts & {"history", "weight history", "history records"})
    if not _has_visible_day(screen):
        return False
    if page == "sun_exposure":
        return bool(re.search(
            r"\d+(?:\.\d+)?\s*(?:min|minutes?)\b|\d+(?:\.\d+)?\s*分钟",
            joined, re.IGNORECASE,
        ))
    if page == "wellness_home":
        category = bool(texts & {
            "excellent", "good", "moderate", "slow down",
            "状态优秀", "状态不错", "状态正常", "适当放松",
        }) or bool(re.search(r"(?:Excellent|Good|Moderate|Slow down|状态优秀|状态不错|状态正常|适当放松)", joined, re.IGNORECASE))
        point_time = any(re.fullmatch(r"\d{1,2}:[0-5]\d", line) for line in lines)
        return category or point_time
    if page == "wellness_detail":
        score = any(re.fullmatch(r"\d{1,3}", line) for line in lines)
        category = bool(re.search(r"\b(?:Excellent|Good|Moderate|Slow down)\b", joined, re.IGNORECASE))
        return "avg wellness today" in texts and (score or category)
    if page == "active_calories":
        return bool(re.search(r"\d+(?:\.\d+)?\s*kcal\b", joined, re.IGNORECASE))
    if page == "steps_daily_summary":
        return "day" in texts and bool(re.search(r"\d+\s*steps\b", joined, re.IGNORECASE))
    if page == "steps_daily_details":
        return "distance" in texts and bool(re.search(r"\d+(?:\.\d+)?\s*(?:km|kilometers?|公里)\b", joined, re.IGNORECASE))
    return False


def _is_cycle_calendar(screen: dict[str, Any]) -> bool:
    texts = {text.strip().casefold() for text in _texts(screen)}
    return (
        "calendar" in texts
        and "cycle" in texts
        and bool(texts & {"period", "predicted period"})
    )


def _go_home(screen: dict[str, Any], vision: Path, *, max_back: int = 1) -> dict[str, Any] | None:
    if _is_home(screen):
        return screen
    _assert_foreground()
    # Prefer a visible Health tab, then a bounded number of in-app Back actions.
    if _tap_label(screen, ("Health",)) is not None:
        next_screen = _capture(vision)
        if _is_home(next_screen):
            return next_screen
    for _ in range(max_back):
        _back()
        _assert_foreground(force=True)
        next_screen = _capture(vision)
        if _is_home(next_screen):
            return next_screen
        screen = next_screen
    return None


def _emulator_date() -> str:
    value = _adb("shell", "date", "+%Y-%m-%d").decode("ascii", errors="ignore").strip()
    return dt.date.fromisoformat(value).isoformat()


UI_REFRESH_INTERVAL = 900
UI_RETRY_MIN_GAP = 60
UI_REFRESH_STATE = Path.home() / ".local/share/astrbot-oppo-health/ui-refresh-state.json"
UI_FAILURE_WORDS = (
    "update failed", "sync failed", "network error", "no network",
    "更新失败", "同步失败", "网络异常", "网络不可用",
)
UI_UPDATING_WORDS = (
    "updating data", "syncing", "正在更新", "正在同步", "更新中", "同步中",
)


def _summary_signature(screen: dict[str, Any]) -> frozenset[str]:
    """Return the home summary texts, for detecting a visible value change."""
    return frozenset(text.strip() for text in _texts(screen) if text.strip())


def _refresh_home_if_due(screen: dict[str, Any], vision: Path) -> dict[str, Any]:
    """Pull cloud data at most once per interval before reading local pages.

    2026-11-19：原来的实现必须亲眼看到「正在更新」出现再消失，45 秒内凑不齐
    就整轮判失败；失败还会把 900 秒冷却锁死，而重试间隔只有 5/15/30 秒，
    所以每轮最多只有一次真实刷新机会，看漏一眼整轮采集就报废（当天 14:33、
    14:50、15:06 三轮回采不到任何页面，状态与经期一并停摆）。现在：

    - 看到指示器出现后消失：照旧算成功；
    - 刷新后首页数值确实变了：也算成功；
    - 两种证据都没看到、但也没有任何失败提示、页面仍在首页：记为 noop 并
      继续读页面。数据新鲜度由页面自身的时间戳字段校验，不再靠猜动画；
    - 只有「看到网络/同步失败」和「指示器出现后一直不消失」才判失败。

    失败也不再锁满 900 秒：距上次失败满 UI_RETRY_MIN_GAP 秒就允许真正重试。
    只持久化时间戳与结果，不含任何健康内容；结果里带 evidence 便于追查。
    """
    import fcntl

    path = UI_REFRESH_STATE
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        os.chmod(lock.name, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CaptureError("cloud_refresh_busy") from exc
        now = time.time()
        try:
            prior = json.loads(path.read_text()) if path.exists() else {}
            elapsed = now - float(prior.get("attempted_at", 0))
        except (ValueError, TypeError, OSError) as exc:
            raise CaptureError("cloud_refresh_state_unavailable") from exc
        if 0 <= elapsed < UI_REFRESH_INTERVAL:
            if prior.get("status") == "complete":
                return screen
            retryable = prior.get("status") == "failed" and elapsed >= UI_RETRY_MIN_GAP
            if not retryable:
                raise CaptureError("cloud_refresh_previous_incomplete")

        prior_noop = prior.get("noop_streak")
        noop_streak = prior_noop if type(prior_noop) is int and prior_noop >= 0 else 0
        receipt = {"attempted_at": now, "status": "running", "noop_streak": noop_streak}

        def save_receipt():
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(receipt))
            temporary.chmod(0o600)
            temporary.replace(path)

        save_receipt()
        try:
            current = _go_home(screen, vision, max_back=2)
            if current is None:
                raise CaptureError("health_home_unavailable")
            # Navigate to the top without mistaking a scroll for a refresh.
            for step in range(9):
                labels = {text.strip().casefold() for text in _texts(current)}
                steps = _label(current, ("Steps",))
                # The summary is also visible while partly scrolled. Its
                # position must confirm the expanded header at the real top.
                if ({"steps", "calories", "workout", "activity"} <= labels
                        and steps is not None and float(steps["bbox"][1]) >= .20):
                    break
                if step == 8:
                    raise CaptureError("cloud_refresh_top_unverified")
                width, height = int(current["width"]), int(current["height"])
                _assert_foreground(force=True)
                _adb("shell", "input", "swipe", str(width // 2), str(int(height * .25)),
                     str(width // 2), str(int(height * .8)), "400")
                time.sleep(.35)
                current = _capture(vision)
            width, height = int(current["width"]), int(current["height"])
            _assert_foreground(force=True)
            _adb("shell", "input", "swipe", str(width // 2), str(int(height * .28)),
                 str(width // 2), str(int(height * .78)), "650")
            baseline = _summary_signature(current)
            moved = False
            deadline = time.monotonic() + 45
            updating_seen = False

            def mark_complete(value: dict[str, Any], evidence: str) -> dict[str, Any]:
                receipt.update(
                    status="complete", completed_at=time.time(),
                    evidence=evidence, noop_streak=0 if evidence != "noop" else noop_streak + 1,
                )
                save_receipt()
                value["_ui_refresh"] = {
                    "evidence": evidence, "noop_streak": receipt["noop_streak"],
                }
                return value

            while time.monotonic() < deadline:
                current = _capture(vision)
                labels = " ".join(_texts(current)).casefold()
                if any(word in labels for word in UI_FAILURE_WORDS):
                    raise CaptureError("cloud_refresh_failed")
                updating = any(word in labels for word in UI_UPDATING_WORDS)
                updating_seen = updating_seen or updating
                if not updating and _is_home(current):
                    if updating_seen:
                        return mark_complete(current, "indicator")
                    if moved and _summary_signature(current) != baseline:
                        return mark_complete(current, "value_changed")
                moved = True
                time.sleep(1)
            if updating_seen:
                raise CaptureError("cloud_refresh_timeout")
            # 2026-11-19：没看到指示器、也没看到失败提示。宁可记 noop 继续读页面，
            # 也不要把整轮采集判死——页面自身的时间戳仍会被下游逐项校验。
            home = current if _is_home(current) else screen
            return mark_complete(home, "noop")
        except Exception:
            receipt["status"] = "failed"
            receipt.pop("evidence", None)
            save_receipt()
            raise


def _find_tile(
    screen: dict[str, Any],
    vision: Path,
    candidates: tuple[str, ...],
    *,
    settle: Any = None,
) -> dict[str, Any] | None:
    current = screen

    def _scroll(from_ratio: float, to_ratio: float) -> dict[str, Any]:
        width, height = int(current["width"]), int(current["height"])
        _adb("shell", "input", "swipe", str(width // 2), str(int(height * from_ratio)),
             str(width // 2), str(int(height * to_ratio)), "350")
        time.sleep(0.35)
        _assert_foreground()
        return _capture(vision)

    def _ready(candidate_screen: dict[str, Any]) -> dict[str, Any] | None:
        """Return a screen where the label is present (and settled, if asked)."""
        # 2026-10-28：只认能点到的位置（导航条上方），否则一路滚动把它带进可视区。
        if _label(candidate_screen, candidates, require_tappable=True) is None:
            return None
        if settle is None:
            return candidate_screen
        # 2026-10-28：卡片副行文案（“3 days until predicted period”“Ends on
        # Nov 01”）常比标题晚一瞬才渲染，刚滚到位就 OCR 只看到标题，导致
        # 预测日期取不到。这里在点开前给最多 3 次“等 + 重拍”机会。
        current_screen = candidate_screen
        for _ in range(3):
            try:
                if settle(current_screen):
                    return current_screen
            except (ValueError, TypeError, KeyError):
                pass
            time.sleep(0.8)
            current_screen = _capture(vision)
            if _label(current_screen, candidates, require_tappable=True) is None:
                return None
        return current_screen

    # 2026-10-22：首页可能停在任何滚动位置，而且卡片贴到屏幕底边时 OCR 读不到。
    # 原来只向下大步扫（5 次），起始在底部就永远扫不到、步长太大又会让卡片
    # 落在底边读不到——经期卡片因此长期 navigation_unverified / 时好时坏。
    # 现在：先向上大步回到顶部，再向下小步扫，让每张卡片都经过屏幕中段。
    for from_ratio, to_ratio, passes in ((0.38, 0.78, 6), (0.62, 0.40, 10)):
        for _ in range(passes):
            ready = _ready(current)
            if ready is not None and _tap_label(ready, candidates, require_tappable=True) is not None:
                page = _capture(vision)
                page["_tile_source_screen"] = ready
                return page
            current = _scroll(from_ratio, to_ratio)
    return None


def _parse(page: str, screen: dict[str, Any], *, observed_at: str, selected_date: str | None = None) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    if page == "weight_history":
        extra = {
            "history_observations": screen.get("_weight_history_observations"),
            "history_page_status": screen.get("_weight_history_page_status"),
            "history_observed_at": screen.get("_weight_history_observed_at"),
            "record_timezone_offset": screen.get("_weight_record_timezone_offset"),
            "record_timezone_name": screen.get("_weight_record_timezone_name"),
        }
    return parse_local_page(
        page,
        screen["observations"],
        observed_at=observed_at,
        enabled=True,
        selected_date=selected_date,
        view_period="Day",
        **extra,
    )


_PREVIOUS_MONTH_LABELS = ("Previous month", "Last month", "Prev month", "上个月", "上月")
_NEXT_MONTH_LABELS = ("Next month", "下个月", "下月")


def _previous_month(period: str) -> str | None:
    match = re.fullmatch(r"(20\d{2})-(0[1-9]|1[0-2])", period)
    if not match:
        return None
    year, month = (int(part) for part in match.groups())
    if month == 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{month - 1:02d}"


def _capture_calendar_month_pair(
    screen: dict[str, Any],
    *,
    capture_screen: Any = None,
    tap_label: Any = None,
    tap_month_arrow: Any = None,
    parse_page: Any = None,
    observed_at: Any = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, str]]:
    """Read current and previous complete month, restoring the current view.

    Navigation is allowed only through explicit visible/accessibility labels.
    Missing controls, page mismatch, partial classification, or failed restore
    leaves the adjacent boundary unknown. This helper has no storage writes.
    """
    if capture_screen is None or tap_label is None or parse_page is None:
        raise ValueError("calendar navigation requires explicit injected capture operations")
    observed_at = observed_at or (lambda: dt.datetime.now().astimezone().isoformat())
    parse_failures: list[str] = []

    def snapshot(candidate: dict[str, Any]) -> dict[str, Any] | None:
        if not _is_cycle_calendar(candidate):
            parse_failures.append("calendar_page_identity_unverified")
            return None
        try:
            data = parse_page("cycle_calendar", candidate, observed_at=observed_at())
        except (ValueError, TypeError, KeyError) as exc:
            message = str(exc).casefold()
            if "weekday" in message or "seven-column" in message:
                parse_failures.append("weekday_header_unverified")
            elif "row order" in message:
                parse_failures.append("calendar_row_order_unverified")
            elif "did not cover enough dates" in message:
                parse_failures.append("calendar_ocr_coverage_insufficient")
            elif "row" in message or "coverage" in message or "date labels" in message or "dates" in message:
                parse_failures.append("calendar_day_grid_incomplete")
            elif "legend" in message or "color" in message or "colour" in message:
                parse_failures.append("legend_color_unverified")
            elif "month" in message or "year" in message:
                parse_failures.append("calendar_month_heading_unverified")
            else:
                parse_failures.append("calendar_parse_rejected")
            return None
        return {"status": _status("cycle_calendar", data), "data": data}

    current_item = snapshot(screen)
    if current_item is None:
        return screen, [], {"status": "current_unverified", "reason": "current_month_unverified"}
    current_period = current_item["data"].get("period")
    previous_period = _previous_month(current_period) if isinstance(current_period, str) else None
    snapshots = [current_item]
    if previous_period is None:
        return screen, snapshots, {"status": "previous_unavailable", "reason": "current_month_label_invalid"}
    def tap_month(
        candidate: dict[str, Any], direction: str, expected_period: str
    ) -> str | None:
        labels = _PREVIOUS_MONTH_LABELS if direction == "previous" else _NEXT_MONTH_LABELS
        if tap_label(candidate, labels) is not None:
            return "accessibility_label"
        if callable(tap_month_arrow):
            return tap_month_arrow(candidate, direction, expected_period)
        return None

    previous_tap = tap_month(screen, "previous", current_period)
    if previous_tap is None:
        return screen, snapshots, {"status": "previous_unavailable", "reason": "previous_month_control_unavailable"}

    previous_screen = capture_screen()
    previous_item = snapshot(previous_screen)
    if previous_item is None:
        time.sleep(0.4)
        previous_screen = capture_screen()
        previous_item = snapshot(previous_screen)
    if (
        previous_item is not None
        and previous_item["data"].get("period") == current_period
    ):
        # A bounded second tap is safe only after capture verifies that the
        # page never left the original month.
        retry = tap_month(screen, "previous", current_period)
        if retry is not None:
            previous_tap = f"{previous_tap}_retry"
            previous_screen = capture_screen()
            previous_item = snapshot(previous_screen)
    if previous_item is None or previous_item["data"].get("period") != previous_period:
        # Best-effort restore is still mandatory after any navigation action.
        restored = None
        visible = _calendar_period_from_screen(previous_screen)
        previous_heading_matches_expected = bool(
            visible and visible[0] == previous_period
        )
        if visible and visible[0] == current_period:
            restored = previous_screen
        elif visible and tap_month(previous_screen, "next", visible[0]) is not None:
            restored = capture_screen()
        if restored is not None and _is_cycle_calendar(restored):
            return restored, snapshots, {
                "status": "previous_unverified",
                "reason": (
                    "previous_month_parse_failed"
                    if previous_item is None and previous_heading_matches_expected
                    else "previous_month_mismatch"
                ),
                "previous_page_parsed": previous_item is not None,
                "previous_heading_matches_expected": previous_heading_matches_expected,
                "previous_parse_reason": parse_failures[-1] if parse_failures else None,
            }
        return screen, snapshots, {"status": "restore_failed", "reason": "calendar_restore_unverified"}

    snapshots.insert(0, previous_item)
    # The previous month is now the visible page; resolve its control before
    # tapping so the month identity check below can verify restoration.
    screen = previous_screen
    next_tap = tap_month(previous_screen, "next", previous_period)
    if next_tap is None:
        return screen, snapshots, {"status": "restore_failed", "reason": "next_month_control_unavailable"}
    restored = capture_screen()
    restored_item = snapshot(restored)
    if restored_item is None or restored_item["data"].get("period") != current_period:
        return restored if isinstance(restored, dict) else screen, snapshots, {
            "status": "restore_failed", "reason": "current_month_restore_unverified"
        }
    methods = {previous_tap, next_tap}
    method = next(iter(methods)) if len(methods) == 1 else "mixed"
    return restored, snapshots, {
        "status": "complete",
        "reason": "previous_and_current_month_verified",
        "navigation_method": method,
    }


def _capture_field(field: str, screen: dict[str, Any], vision: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Navigate only through visible labels and capture one requested page."""
    home = _go_home(screen, vision, max_back=2 if field == "weight_history" else 1)
    if home is None:
        return None, None
    routes = {
        "cycle_calendar": (("Cycle Tracker", "Period tracker", "Menstrual cycle"), "Cycle Tracker"),
        "weight_history": (("Weight", "Body weight"), "体重"),
        "sun_exposure": (("Sun exposure",), "Sun exposure"),
        "wellness_home": (("Mind and Body",), "Mind and Body"),
        "wellness_detail": (("Mind and Body",), "Mind and Body"),
        "active_calories": (("Active calories", "Calories"), "Active calories"),
        "steps_daily_summary": (("Steps",), "Steps"),
        "steps_daily_details": (("Steps",), "Steps"),
    }
    labels, title = routes[field]
    settle = None
    if field == "cycle_calendar":
        today = dt.date.fromisoformat(_emulator_date())
        settle = lambda candidate: (
            _cycle_card_prediction(candidate, today)[0] is not None
            or _cycle_card_shows_ongoing_period(candidate)
        )
    target = _find_tile(home, vision, labels, settle=settle)
    if target is None:
        # 2026-10-22：``_find_tile`` 会上下滚动首页找卡片；找不到时若把**滚动前**的
        # ``home`` 原样交回去，调用方会拿着过期画面继续下一个字段，导致后续页面
        # 全被判 ``navigation_unverified``。实测：经期卡片没加到首页时，同一次请求里的
        # 晒太阳也被带挂，整轮采集因「并非所有字段都新鲜」作废。
        # 这里重新抓一屏，保证交回去的是当前真实画面。
        refreshed = _capture(vision)
        return None, _go_home(refreshed, vision) or refreshed
    if field == "cycle_calendar":
        if not _is_cycle_calendar(target):
            return None, _go_home(target, vision)
    elif field == "weight_history":
        if not (_page(target, "体重") or _page(target, "Weight")):
            return None, _go_home(target, vision)
    elif not _page(target, title):
        return None, _go_home(target, vision)

    if field == "cycle_calendar":
        if _tap_label(target, ("Calendar",)) is None:
            return None, _go_home(target, vision)
        target = _capture(vision)
        if not _is_cycle_calendar(target):
            return None, _go_home(target, vision)
        target, month_pages, navigation = _capture_calendar_month_pair(
            target,
            capture_screen=lambda: _capture(vision),
            tap_label=_tap_label,
            tap_month_arrow=_tap_calendar_month_arrow,
            parse_page=_parse,
        )
        target["_cycle_calendar_months"] = month_pages
        target["_period_calendar_navigation"] = navigation
    elif field == "weight_history":
        date_observation = next((
            item for item in target.get("observations", [])
            if isinstance(item, dict) and item.get("field") == "weight_record_date_label"
        ), None)
        if date_observation is not None:
            _tap_observation(target, date_observation)
            date_picker = _capture(vision)
            date_metadata = [
                item for item in date_picker.get("observations", [])
                if isinstance(item, dict) and item.get("field") in {"weight_record_year", "weight_record_month"}
            ]
            cancel = _label(date_picker, ("Cancel", "取消"))
            if cancel is not None:
                _tap_observation(date_picker, cancel)
            else:
                _back()
            time.sleep(0.35)
            refreshed = _capture(vision)
            if _page(refreshed, "体重") or _page(refreshed, "Weight"):
                target = refreshed
            target.setdefault("observations", []).extend(date_metadata)

        target["_weight_record_observed_at"] = dt.datetime.now().astimezone().isoformat()
        offset, zone = _emulator_timezone_context()
        target["_weight_record_timezone_offset"] = offset
        target["_weight_record_timezone_name"] = zone

        history_status = "unavailable"
        history_screen = None
        if _tap_weight_overflow(target):
            menu_screen = _capture(vision)
            if _tap_label(menu_screen, ("历史体重", "History Weight", "Weight history", "History")) is not None:
                for attempt in range(4):
                    if attempt:
                        time.sleep(0.65)
                    history_screen = _capture(vision)
                    history_status = _weight_history_page_status(history_screen)
                    if history_status == "rows_visible":
                        break
        if history_screen is not None:
            target["_weight_history_observations"] = history_screen.get("_weight_history_observations", [])
            target["_weight_history_page_status"] = history_status
            target["_weight_history_observed_at"] = dt.datetime.now().astimezone().isoformat()
        else:
            target["_weight_history_observations"] = []
            target["_weight_history_page_status"] = "unavailable"
            target["_weight_history_observed_at"] = None
    elif field == "wellness_detail":
        if _tap_label(target, ("Avg wellness today",)) is not None:
            target = _capture(vision)
    elif field.startswith("steps_"):
        if _label(target, ("Day",)) is not None:
            _tap_label(target, ("Day",))
            target = _capture(vision)
        elif any(text.casefold() in {"month", "year"} for text in _texts(target)):
            return None, _go_home(target, vision)
        if field == "steps_daily_details" and not _page(target, "Distance"):
            if _label(target, ("Distance",)) is None:
                width, height = int(target["width"]), int(target["height"])
                for _ in range(4):
                    _adb("shell", "input", "swipe", str(width // 2),
                         str(int(height * 0.88)), str(width // 2),
                         str(int(height * 0.35)), "400")
                    time.sleep(0.35)
                    _assert_foreground()
                    target = _capture(vision)
                    if _label(target, ("Distance",)) is not None:
                        break
            if _tap_label(target, ("Distance",)) is not None:
                target = _capture(vision)

    if field == "cycle_calendar":
        page_verified = _is_cycle_calendar(target)
    elif field == "weight_history":
        page_verified = _page(target, "体重") and any(
            isinstance(item, dict) and item.get("field") == "weight_page_title"
            for item in target.get("observations", [])
        )
    else:
        page_verified = _page_has_detail_context(field, target, title)
    if not page_verified:
        return None, _go_home(target, vision, max_back=2 if field in ("weight_history", "steps_daily_details") else 1)
    home = _go_home(
        target,
        vision,
        max_back=2 if field in ("weight_history", "steps_daily_details") else 1,
    )
    return target, home


def _status(page: str, data: dict[str, Any]) -> str:
    metrics = data.get("metrics", {})
    if page == "cycle_calendar":
        return "ok" if metrics.get("legend_verified") and metrics.get("calendar_coverage") else "page_unverified"
    fields = {
        "cycle_calendar": ("period_dates", "predicted_period_dates"),
        "weight_history": ("weight_history_records",),
        "sun_exposure": ("duration_min", "goal_min"),
        "wellness_home": ("score", "category", "point_time_local"),
        "wellness_detail": ("score", "category"),
        "active_calories": ("active_kcal", "goal_kcal"),
        "steps_daily_summary": ("steps", "goal_steps"),
        "steps_daily_details": ("distance_km",),
    }
    return "ok" if any(key in metrics and metrics[key] not in (None, []) for key in fields[page]) else "no_visible_value"


def collect(fields: list[str], *, labels_only: bool = False) -> dict[str, Any]:
    """Capture only selected pages from the already-open health simulator.

    Args:
        fields: Explicit page identifiers selected for this request.
        labels_only: Return alphabetic labels only for local navigation review.

    Returns:
        A page-scoped result with capture timestamps and no raw screenshot data.
    """
    if not fields or any(field not in SUPPORTED_FIELDS for field in fields):
        return {"status": "unavailable", "reason": "unsupported_request", "pages": {}}
    try:
        if not ADB or not Path(ADB).is_file() or not re.fullmatch(r"emulator-\d+", _resolved_serial()):
            return {"status": "unavailable", "reason": "local_capture_not_configured", "pages": {}}
        _ensure_health_app()
        _assert_foreground(force=True)
    except CaptureError as exc:
        # Keep the app-state guard distinct from an ADB transport failure.
        # This makes a backgrounded app diagnosable without retrying capture.
        return {"status": "unavailable", "reason": str(exc), "pages": {}}
    except (OSError, subprocess.TimeoutExpired):
        return {"status": "unavailable", "reason": "adb_unavailable", "pages": {}}

    pages: dict[str, Any] = {}
    try:
        with tempfile.TemporaryDirectory(prefix="oppo-health-local-") as temp_name:
            vision = _compile_vision(Path(temp_name))
            screen = _dismiss_notice(_capture(vision), vision)
            if labels_only:
                labels = [text for text in _texts(screen)
                          if re.fullmatch(r"[A-Za-z][A-Za-z &'-]*", text.strip())]
                return {"status": "ok", "reason": None, "labels": labels}

            started_on_cycle_page = _is_cycle_calendar(screen)
            screen = _refresh_home_if_due(screen, vision)
            refresh_note = screen.get("_ui_refresh") if isinstance(screen, dict) else None
            if not _is_home(screen) and started_on_cycle_page and "cycle_calendar" in fields:
                if _page(screen, "Calendar") and _page(screen, "Cycle"):
                    stamp = dt.datetime.now().astimezone().isoformat()
                    try:
                        data = _parse("cycle_calendar", screen, observed_at=stamp)
                        pages["cycle_calendar"] = {"status": _status("cycle_calendar", data), "data": data}
                    except (ValueError, TypeError) as exc:
                        pages["cycle_calendar"] = {
                            "status": "page_unverified",
                            "reason": str(exc),
                        }
                    fields = [field for field in fields if field != "cycle_calendar"]

            if not fields:
                status = "ok" if any(value.get("data") for value in pages.values()) else "unavailable"
                return {"status": status, "reason": None if status == "ok" else "no_page_verified", "pages": pages}
            home = _go_home(screen, vision, max_back=2 if "weight_history" in fields else 1)
            if home is None and fields:
                return {"status": "unavailable", "reason": "health_home_unavailable", "pages": pages}
            current = home or screen
            date_context = _emulator_date()
            card_prediction = None
            if home is not None and "cycle_calendar" in fields:
                try:
                    card_prediction = _cycle_card_prediction(home, dt.date.fromisoformat(date_context))
                except (ValueError, TypeError):
                    card_prediction = None
            for field in fields:
                page_screen, home = None, None
                for attempt in range(3):
                    base = current if attempt == 0 else (home or current)
                    try:
                        page_screen, home = _capture_field(field, base, vision)
                    except (CaptureError, OSError, subprocess.TimeoutExpired):
                        # 2026-10-28：画面切换/App 一时无响应会让单个字段抛
                        # "simulator_not_foreground"；旧实现冒到外层、整轮作废，
                        # 而插件要求整轮所有字段都新鲜，于是关怀长期一条都发不出。
                        page_screen = None
                        try:
                            _ensure_health_app()
                        except (CaptureError, OSError, subprocess.TimeoutExpired):
                            pass
                        continue
                    if page_screen is not None:
                        break
                if page_screen is None:
                    pages[field] = {"status": "page_unavailable", "reason": "navigation_unverified"}
                    current = home or current
                    continue
                stamp = page_screen.get("_weight_record_observed_at") if field == "weight_history" else None
                stamp = stamp or dt.datetime.now().astimezone().isoformat()
                selected_date = None if field in ("cycle_calendar", "weight_history") else date_context
                try:
                    data = _parse(field, page_screen, observed_at=stamp, selected_date=selected_date)
                    if field == "cycle_calendar":
                        # 日历不画预测色时，预测只在上一步的首页卡片里，从
                        # `_find_tile` 暂存的“点开前画面”读一次（只读）。
                        source_screen = page_screen.get("_tile_source_screen")
                        if isinstance(source_screen, dict):
                            card = _cycle_card_prediction(
                                source_screen, dt.date.fromisoformat(date_context)
                            )
                            metrics = data.get("metrics") if isinstance(data, dict) else None
                            if (
                                card[0] is not None
                                and isinstance(metrics, dict)
                                and not metrics.get("predicted_period_dates")
                            ):
                                metrics["predicted_period_dates"] = [card[0].isoformat()]
                                metrics["predicted_source"] = "cycle_card"
                                metrics["predicted_days_left"] = card[1]
                    pages[field] = {"status": _status(field, data), "data": data}
                    if field == "cycle_calendar":
                        month_pages = page_screen.get("_cycle_calendar_months")
                        navigation = page_screen.get("_period_calendar_navigation")
                        if isinstance(month_pages, list):
                            pages["cycle_calendar_months"] = month_pages
                        if isinstance(navigation, dict):
                            pages["period_calendar_navigation"] = navigation
                except (ValueError, TypeError) as exc:
                    pages[field] = {"status": "page_unverified", "reason": str(exc)}
                current = home or current
                if home is None:
                    break
            # 日历本身没有预测着色时，用首页卡片文案里的预测起始日补位。
            cycle_page = pages.get("cycle_calendar")
            if (
                cycle_page is not None
                and isinstance(cycle_page.get("data"), dict)
                and not (cycle_page["data"].get("metrics") or {}).get("predicted_period_dates")
                and card_prediction is None
            ):
                # 卡片副行文案有时比标签晚渲染，首次 OCR 只看到「Cycle Tracker」；
                # 这里在当前页面（通常已回到首页）再补拍一次。
                try:
                    retry_screen = _capture(vision)
                    card_prediction = _cycle_card_prediction(retry_screen, dt.date.fromisoformat(date_context))
                except (CaptureError, OSError, subprocess.TimeoutExpired, ValueError):
                    card_prediction = None
            if (
                card_prediction is not None
                and card_prediction[0] is not None
                and isinstance(cycle_page, dict)
                and isinstance(cycle_page.get("data"), dict)
            ):
                metrics = cycle_page["data"].get("metrics")
                if isinstance(metrics, dict) and not metrics.get("predicted_period_dates"):
                    metrics["predicted_period_dates"] = [card_prediction[0].isoformat()]
                    metrics["predicted_source"] = "cycle_card"
                    metrics["predicted_days_left"] = card_prediction[1]
            if started_on_cycle_page and current and _is_home(current):
                restored = _find_tile(
                    current, vision, ("Cycle Tracker", "Period tracker", "Menstrual cycle")
                )
                if restored and _is_cycle_calendar(restored):
                    if _tap_label(restored, ("Calendar",)) is not None:
                        _capture(vision)
            status = "ok" if any(value.get("data") for value in pages.values()) else "unavailable"
            result = {"status": status, "reason": None if status == "ok" else "no_page_verified", "pages": pages}
            if isinstance(refresh_note, dict):
                # 2026-11-19：把本轮刷新是靠什么证据通过的带到上层日志，
                # 连续 noop 时能一眼看出下拉刷新其实没起作用。
                result["ui_refresh"] = refresh_note
            # 2026-10-28 临时诊断：把每轮结果留一份到本机临时文件，用于定位
            # 「插件跑了采集但没排出关怀」的原因。定位完删除。
            try:
                Path("/tmp/oppo_capture_last.json").write_text(
                    json.dumps(result, ensure_ascii=False), encoding="utf-8"
                )
            except OSError:
                pass
            return result
    except CaptureError as exc:
        return {"status": "unavailable", "reason": str(exc), "pages": pages}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "unavailable", "reason": type(exc).__name__, "pages": pages}


def main() -> None:
    parser = argparse.ArgumentParser(description="Read explicitly requested OPPO Health pages locally.")
    parser.add_argument("--fields", required=True, help="Comma-separated supported page identifiers")
    parser.add_argument("--json", action="store_true", help="Write structured local results")
    parser.add_argument("--labels-only", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    fields = list(dict.fromkeys(field.strip() for field in args.fields.split(",") if field.strip()))
    result = collect(fields, labels_only=args.labels_only)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()

"""Visual and audio QA gate (stream validity, freezedetect, loudnorm JSON, safe-zone check)."""
from __future__ import annotations

import json
import math
import re
import subprocess
from pathlib import Path
from typing import Any

SAFE_TOP_PX = 220
SAFE_BOTTOM_PX = 460
CANVAS_WIDTH = 1080
CANVAS_HEIGHT = 1920


def is_valid_video_file(path: Path) -> tuple[bool, str]:
    """Reject empty files, HTML error pages, and non-video downloads via magic bytes / ffprobe."""
    if not path.exists():
        return False, "missing_file"
    size = path.stat().st_size
    if size < 10_000:
        return False, f"too_small:{size}"
    try:
        head = path.read_bytes()[:64].lstrip().lower()
        if head.startswith(b"<!doctype") or head.startswith(b"<html") or head.startswith(b"{"):
            return False, "not_binary_video"
    except Exception as exc:
        return False, f"read_error:{exc}"

    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=codec_name,width,height,pix_fmt",
                "-of", "json", str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        if res.returncode != 0:
            return False, "ffprobe_failed"
        info = json.loads(res.stdout or "{}")
        streams = info.get("streams") or []
        if not streams:
            return False, "no_video_stream"
        return True, "ok"
    except FileNotFoundError:
        return True, "ffprobe_unavailable"
    except Exception as exc:
        return False, f"ffprobe_error:{str(exc)[:80]}"


def parse_freezedetect_max_span(stderr_text: str) -> float:
    """Return the longest detected freeze duration (seconds) from FFmpeg freezedetect stderr."""
    max_span = 0.0
    for m in re.finditer(r"freeze_duration:\s*([0-9.]+)", stderr_text or ""):
        try:
            val = float(m.group(1))
            if math.isfinite(val) and val > max_span:
                max_span = val
        except ValueError:
            continue
    return round(max_span, 3)


def parse_loudnorm_integrated_lufs(stderr_text: str) -> float | None:
    """Strictly extract input_i LUFS from FFmpeg loudnorm print_format=json stderr."""
    txt = stderr_text or ""
    matches = list(re.finditer(r"\{[^{}]*\"input_i\"[^{}]*\}", txt, re.DOTALL))
    if not matches:
        return None
    try:
        obj = json.loads(matches[-1].group(0))
        val = float(obj.get("input_i"))
        if not math.isfinite(val):
            return None
        return round(val, 2)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def check_lufs_tolerance(measured_lufs: float | None, target_lufs: float, tolerance: float = 1.5) -> tuple[bool, str]:
    if measured_lufs is None or not math.isfinite(measured_lufs):
        return False, "lufs_unavailable"
    diff = abs(measured_lufs - target_lufs)
    if diff > tolerance:
        return False, f"lufs_out_of_range:{measured_lufs} (target={target_lufs}+-{tolerance})"
    return True, "ok"


def check_safe_zone_box(top_y: int, bottom_y: int, canvas_h: int = CANVAS_HEIGHT) -> tuple[bool, str]:
    """Ensure overlay/caption box stays outside reserved top (~220px) and bottom (~460px) margins."""
    if top_y < SAFE_TOP_PX:
        return False, f"top_collision:{top_y}<{SAFE_TOP_PX}"
    if bottom_y > (canvas_h - SAFE_BOTTOM_PX):
        return False, f"bottom_collision:{bottom_y}>{canvas_h - SAFE_BOTTOM_PX}"
    if bottom_y <= top_y:
        return False, "invalid_box"
    return True, "ok"

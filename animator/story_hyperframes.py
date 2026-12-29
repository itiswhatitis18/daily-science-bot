"""Optional $0/mo CPU headless HyperFrames adapter (dormant unless SERIES_ENGINE=hyperframes)."""
from __future__ import annotations

import base64
import html
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from animator.brand_theme import CANVAS_FPS, CANVAS_HEIGHT, CANVAS_WIDTH
from animator.story_cf_flux import _generate_cf_flux_png, build_flux_prompt

MIN_NODE_VERSION = (22, 19)


def _check_node_and_npx() -> tuple[bool, str]:
    """Verify npx is installed and Node version >= 22.19."""
    npx = shutil.which("npx")
    if not npx:
        return False, "npx not found on PATH"
    node = shutil.which("node")
    if not node:
        return False, "node not found on PATH"
    try:
        res = subprocess.run([node, "--version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
        if res.returncode != 0:
            return False, "node --version failed"
        m = re.search(r"v?(\d+)\.(\d+)", (res.stdout or "").strip())
        if not m:
            return False, f"unrecognized node version: {(res.stdout or '').strip()}"
        ver = (int(m.group(1)), int(m.group(2)))
        if ver < MIN_NODE_VERSION:
            return False, f"node {ver[0]}.{ver[1]} < required {MIN_NODE_VERSION[0]}.{MIN_NODE_VERSION[1]}"
    except Exception as exc:
        return False, str(exc)[:160]
    return True, ""


def _build_hyperframes_html(
    beat: dict,
    duration_sec: float,
    img_path: Path | None,
) -> str:
    """Build a self-contained vertical 1080x1920 HTML/CSS/SVG composition."""
    dur = max(0.6, float(duration_sec))
    cam = str(beat.get("camera") or "zoom_in").strip().lower()
    fx = str(beat.get("fx") or "none").strip().lower()
    hold_ms = max(0, min(220, int(beat.get("impact_hold_ms") or 0)))
    title_txt = html.escape(str(beat.get("scene") or "Station Zero").replace("_", " ").title()[:40])

    if cam == "zoom_out":
        kf = "0% { transform: scale(1.16); } 100% { transform: scale(1.0); }"
    elif cam == "pan_left":
        kf = "0% { transform: scale(1.14) translateX(4%); } 100% { transform: scale(1.14) translateX(-4%); }"
    elif cam == "pan_right":
        kf = "0% { transform: scale(1.14) translateX(-4%); } 100% { transform: scale(1.14) translateX(4%); }"
    elif cam == "shake_hit":
        kf = (
            "0% { transform: scale(1.08) translate(0, 0); } "
            "8% { transform: scale(1.11) translate(-12px, 6px); } "
            "16% { transform: scale(1.12) translate(10px, -5px); } "
            "100% { transform: scale(1.16) translate(0, 0); }"
        )
    else:
        kf = "0% { transform: scale(1.0); } 100% { transform: scale(1.14); }"

    bg_layer = ""
    if img_path and img_path.exists() and img_path.stat().st_size > 512:
        b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
        bg_layer = f'<img class="bg" src="data:image/png;base64,{b64}" alt="{title_txt}" />'
    else:
        bg_layer = (
            '<div class="bg" style="background: radial-gradient(circle at 30% 25%, #19E6FF33, transparent 45%), '
            'radial-gradient(circle at 75% 70%, #FFB70328, transparent 40%), '
            'linear-gradient(180deg, #0B132B 0%, #060A18 100%);"></div>'
        )

    fx_overlay = ""
    if fx == "flash":
        fx_overlay = '<div class="fx-flash"></div>'
    elif fx == "vignette_pulse":
        fx_overlay = '<div class="fx-vig"></div>'
    elif fx == "rain":
        fx_overlay = '<div class="fx-rain"></div>'

    delay_s = round(hold_ms / 1000.0, 3)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: {CANVAS_WIDTH}px;
    height: {CANVAS_HEIGHT}px;
    overflow: hidden;
    background: #0B132B;
  }}
  .stage {{
    position: relative;
    width: {CANVAS_WIDTH}px;
    height: {CANVAS_HEIGHT}px;
    overflow: hidden;
  }}
  .bg {{
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    object-fit: cover;
    animation: camMove {dur:.3f}s ease-out {delay_s:.3f}s forwards;
  }}
  @keyframes camMove {{ {kf} }}
  .fx-flash {{
    position: absolute; inset: 0; background: #ffffff;
    opacity: 0; animation: flashAnim 0.25s ease-out forwards;
  }}
  @keyframes flashAnim {{ 0% {{ opacity: 0.45; }} 100% {{ opacity: 0; }} }}
  .fx-vig {{
    position: absolute; inset: 0;
    background: radial-gradient(circle, transparent 48%, rgba(11,19,43,0.78) 100%);
  }}
  .fx-rain {{
    position: absolute; inset: 0;
    background-image: repeating-linear-gradient(108deg, rgba(25,230,255,0.12) 0px, rgba(25,230,255,0.12) 2px, transparent 2px, transparent 42px);
  }}
</style>
</head>
<body>
  <div class="stage" data-duration="{dur:.3f}">
    {bg_layer}
    {fx_overlay}
  </div>
</body>
</html>
"""


def _normalize_mp4(raw_mp4: Path, out_mp4: Path, duration_sec: float) -> bool:
    dur = max(0.6, float(duration_sec))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-i", str(raw_mp4),
        "-t", f"{dur:.3f}",
        "-vf", (
            f"scale={CANVAS_WIDTH}:{CANVAS_HEIGHT}:force_original_aspect_ratio=increase,"
            f"crop={CANVAS_WIDTH}:{CANVAS_HEIGHT},setsar=1,fps={CANVAS_FPS},format=yuv420p"
        ),
        "-fps_mode", "cfr", "-r", str(CANVAS_FPS), "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-an",
        str(out_mp4),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
    return res.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 10_000


def render_hyperframes_beat(
    beat: dict,
    duration_sec: float,
    out_mp4: Path,
    series_ctx: dict | None = None,
) -> dict[str, Any]:
    """Render a vertical beat MP4 via headless HyperFrames (returns ok=False cleanly if unavailable)."""
    ok_env, reason = _check_node_and_npx()
    if not ok_env:
        return {"ok": False, "engine": "hyperframes", "path": "", "error": reason}

    work_dir = Path(tempfile.mkdtemp(prefix="mrbot_hf_"))
    try:
        anchor_png = work_dir / "anchor.png"
        prompt = build_flux_prompt(beat, series_ctx=series_ctx)
        has_img = _generate_cf_flux_png(prompt, anchor_png)

        html_path = work_dir / "index.html"
        html_path.write_text(
            _build_hyperframes_html(beat, duration_sec, anchor_png if has_img else None),
            encoding="utf-8",
        )
        raw_mp4 = work_dir / "raw_hf.mp4"
        cmd = [
            "npx", "--yes", "hyperframes", "render",
            str(html_path),
            "--output", str(raw_mp4),
            "--width", str(CANVAS_WIDTH),
            "--height", str(CANVAS_HEIGHT),
            "--fps", str(CANVAS_FPS),
            "--duration", f"{max(0.6, float(duration_sec)):.3f}",
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180)
        if res.returncode != 0 or not raw_mp4.exists():
            err_msg = (res.stderr or res.stdout or "hyperframes render failed").strip()[:200]
            return {"ok": False, "engine": "hyperframes", "path": "", "error": err_msg}

        if not _normalize_mp4(raw_mp4, Path(out_mp4), duration_sec):
            return {"ok": False, "engine": "hyperframes", "path": "", "error": "ffmpeg normalize failed"}
        return {"ok": True, "engine": "hyperframes", "path": str(out_mp4), "error": ""}
    except Exception as exc:
        return {"ok": False, "engine": "hyperframes", "path": "", "error": str(exc)[:200]}
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

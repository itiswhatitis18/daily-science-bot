"""Optional paid native video engine using gemini-omni-1.2-flash (dormant unless SERIES_ENGINE=omni_12_flash)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from animator.brand_theme import CANVAS_FPS, CANVAS_HEIGHT, CANVAS_WIDTH

ROOT = Path(__file__).resolve().parent.parent
OMNI_MODEL = "gemini-omni-1.2-flash"
ALLOWED_RESOLUTIONS = {"360p", "720p", "1080p"}


def _get_resolution() -> str:
    res = (os.environ.get("OMNI_RESOLUTION") or "720p").strip().lower()
    return res if res in ALLOWED_RESOLUTIONS else "720p"


def _load_reference_images(month_key: str) -> list[Path]:
    if not month_key:
        return []
    ref_dir = ROOT / "assets" / "seasons" / month_key / "refs"
    if not ref_dir.exists():
        return []
    refs: list[Path] = []
    for ext in ("*.png", "*.jpg", "*.jpeg", "*.webp"):
        refs.extend(sorted(ref_dir.glob(ext)))
    return refs[:3]


def _normalize_omni_clip(raw_mp4: Path, out_mp4: Path, duration_sec: float) -> bool:
    dur = max(0.6, float(duration_sec))
    cmd = [
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(raw_mp4),
        "-t", f"{dur:.3f}",
        "-vf", f"scale={CANVAS_WIDTH}:{CANVAS_HEIGHT}:force_original_aspect_ratio=increase,"
               f"crop={CANVAS_WIDTH}:{CANVAS_HEIGHT},setsar=1,fps={CANVAS_FPS},format=yuv420p",
        "-fps_mode", "cfr", "-r", str(CANVAS_FPS), "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-an",
        str(out_mp4),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
    return res.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 10_000


def render_omni_beat(
    beat: dict,
    duration_sec: float,
    out_mp4: Path,
    series_ctx: dict | None = None,
) -> dict[str, Any]:
    """Generate a native 9:16 video clip via gemini-omni-1.2-flash when SERIES_ENGINE=omni_12_flash."""
    engine = (os.environ.get("SERIES_ENGINE") or "cf_flux_storyboard").strip().lower()
    if engine != "omni_12_flash":
        return {"ok": False, "engine": "omni_12_flash", "path": "", "error": "dormant (SERIES_ENGINE != omni_12_flash)"}

    gemini_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not gemini_key:
        return {"ok": False, "engine": "omni_12_flash", "path": "", "error": "GEMINI_API_KEY missing"}

    resolution = _get_resolution()
    clip_sec = int(max(3, min(15, round(float(duration_sec)))))
    month_key = str((series_ctx or {}).get("month_key") or "")
    refs = _load_reference_images(month_key)
    from animator.story_cf_flux import build_flux_prompt
    prompt = build_flux_prompt(beat, series_ctx=series_ctx).strip() or str(beat.get("visual_prompt") or beat.get("narration") or "Atmospheric animated scene").strip()

    try:
        from google import genai
        client = genai.Client(api_key=gemini_key)
        interaction = client.interactions.create(
            model=OMNI_MODEL,
            input=prompt,
            generation_config={
                "aspect_ratio": "9:16",
                "resolution": resolution,
                "duration_seconds": clip_sec,
                **({"reference_images": [str(r) for r in refs]} if refs else {}),
            },
        )
        video_bytes = getattr(interaction, "video_bytes", None)
        if not video_bytes:
            return {"ok": False, "engine": "omni_12_flash", "path": "", "error": "No video bytes returned by interactions.create"}

        raw_mp4 = out_mp4.with_name(f"{out_mp4.stem}_omni_raw.mp4")
        raw_mp4.write_bytes(video_bytes)
        ok = _normalize_omni_clip(raw_mp4, out_mp4, duration_sec)
        raw_mp4.unlink(missing_ok=True)
        if not ok:
            return {"ok": False, "engine": "omni_12_flash", "path": "", "error": "ffmpeg normalize failed"}
        return {"ok": True, "engine": "omni_12_flash", "path": str(out_mp4), "error": ""}
    except Exception as exc:
        return {"ok": False, "engine": "omni_12_flash", "path": "", "error": str(exc)[:240]}

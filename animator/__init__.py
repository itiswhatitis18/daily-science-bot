"""Unified animator package entrypoint for Mr.bot's 3-show automated visual pipeline."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from animator.manim_templates import render_manim_beat
from animator.story_cf_flux import render_cf_flux_beat
from animator.story_omni import render_omni_beat


def render_beat_visual(
    slot: str,
    beat: dict,
    duration_sec: float,
    out_mp4: Path,
    series_ctx: dict | None = None,
) -> dict[str, Any]:
    """Render one beat visual using the slot's primary animation engine.

    Returns dict: {"ok": bool, "engine": str, "path": str, "error": str}.
    Caller falls back cleanly to stock B-roll if ok is False.
    """
    slot_key = (slot or "science_morning").strip().lower()
    out_path = Path(out_mp4)

    if slot_key in {"science_morning", "finance_midday"}:
        return render_manim_beat(slot_key, beat, duration_sec, out_path)

    if slot_key == "night_series":
        engine = (os.environ.get("SERIES_ENGINE") or "cf_flux_storyboard").strip().lower()
        if engine == "omni_12_flash":
            res = render_omni_beat(beat, duration_sec, out_path, series_ctx=series_ctx)
            if res.get("ok"):
                return res
            print(f"[Animator] omni_12_flash failed ({res.get('error')}); trying cf_flux_storyboard fallback...")
            return render_cf_flux_beat(beat, duration_sec, out_path, series_ctx=series_ctx)
        if engine == "gpu_i2v_queue":
            from animator.story_gpu_i2v import render_gpu_i2v_beat
            res = render_gpu_i2v_beat(beat, duration_sec, out_path, series_ctx=series_ctx)
            if res.get("ok"):
                return res
            require_real = os.environ.get("SERIES_REQUIRE_REAL_ANIMATION", "false").strip().lower() in {"1", "true", "yes"}
            if require_real:
                return res
            print(f"[Animator] gpu_i2v_queue clip missing ({res.get('error')}); trying cf_flux_storyboard fallback...")
            return render_cf_flux_beat(beat, duration_sec, out_path, series_ctx=series_ctx)
        if engine == "hyperframes":
            from animator.story_hyperframes import render_hyperframes_beat
            res = render_hyperframes_beat(beat, duration_sec, out_path, series_ctx=series_ctx)
            if res.get("ok"):
                return res
            print(f"[Animator] hyperframes failed ({res.get('error')}); trying cf_flux_storyboard fallback...")
            return render_cf_flux_beat(beat, duration_sec, out_path, series_ctx=series_ctx)
        if engine == "cf_flux_storyboard":
            return render_cf_flux_beat(beat, duration_sec, out_path, series_ctx=series_ctx)
        return {"ok": False, "engine": engine, "path": "", "error": f"delegate to {engine}"}

    return {"ok": False, "engine": "none", "path": "", "error": f"no animator configured for slot={slot_key}"}


def render_episode_visuals(
    beats: list[dict],
    out_dir: Path,
    series_ctx: dict | None = None,
) -> list[dict[str, Any]]:
    """Render a sequence of night_series beats when SERIES_ENGINE is set."""
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    for idx, beat in enumerate(beats):
        dur = float(beat.get("duration") or 3.5)
        out_mp4 = out_dir / f"seg_{idx}.mp4"
        results.append(render_beat_visual("night_series", beat, dur, out_mp4, series_ctx=series_ctx))
    return results

"""Default $0/mo AI storyboard engine using Cloudflare Workers AI FLUX.1-schnell."""
from __future__ import annotations

import base64
import json
import math
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import requests

from animator.brand_theme import CANVAS_FPS, CANVAS_HEIGHT, CANVAS_WIDTH

ROOT = Path(__file__).resolve().parent.parent
BIBLE_PATH = ROOT / "series_bible.json"
CF_FLUX_MODEL = "@cf/black-forest-labs/flux-1-schnell"
CF_STEPS = 4  # ~43.2 neurons/image at 512x512, well within 10,000 Neurons/day free tier


def _load_bible() -> dict:
    if BIBLE_PATH.exists():
        try:
            data = json.loads(BIBLE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def build_flux_prompt(beat: dict, series_ctx: dict | None = None) -> str:
    """Prepend locked house style + character/location descriptions from series_bible.json."""
    bible = _load_bible()
    style_lock = str(
        bible.get("style_lock")
        or "cel-shaded graphic-novel noir, bold ink linework, deep navy, ice cyan, amber accents, stylized 2D animation, no text"
    ).strip()
    chars = bible.get("characters") or {}
    locs = bible.get("locations") or {}

    parts = [style_lock]
    scene_key = str(beat.get("scene") or "").strip().lower()
    if scene_key and scene_key in locs:
        parts.append(f"Setting: {locs[scene_key]}")
    elif scene_key:
        parts.append(f"Setting: {scene_key.replace('_', ' ')}")

    char_key = str(beat.get("character") or "").strip().lower()
    if char_key and char_key in chars:
        ch = chars[char_key]
        if isinstance(ch, dict):
            ch_name = str(ch.get("name") or "").strip()
            ch_desc = str(ch.get("description") or "").strip()
            if ch_name and ch_desc:
                parts.append(f"Character: {ch_name} — {ch_desc}")
            elif ch_desc:
                parts.append(f"Character: {ch_desc}")
        elif ch:
            parts.append(f"Character: {ch}")

    subj_type = str(beat.get("subject_type") or "").strip().lower()
    char_desc = str(beat.get("character_desc") or "").strip()
    if subj_type and subj_type not in {"none", "environment"}:
        parts.append(f"Subject type: {subj_type}")
    if char_desc and (not char_key or char_key not in chars):
        parts.append(f"Character appearance: {char_desc[:200]}")

    pose = str(beat.get("expression") or beat.get("pose") or "").strip()
    if pose:
        parts.append(f"Expression/pose: {pose}")

    action_motion = str(beat.get("action_motion") or "").strip()
    if action_motion:
        parts.append(f"Action: {action_motion[:180]}")

    action = str(beat.get("visual_prompt") or beat.get("stock_query") or beat.get("narration") or "").strip()
    if action:
        parts.append(action[:220])

    return " | ".join(parts)[:1100]


def _animate_png_to_mp4(img_path: Path, out_mp4: Path, duration_sec: float, camera: str, fx: str) -> bool:
    """Upscale and animate a storyboard PNG into a 1080x1920 CFR 30 yuv420p beat MP4 via FFmpeg."""
    dur = max(0.6, float(duration_sec))
    frames = max(24, int(math.ceil(dur * CANVAS_FPS)))
    cam = (camera or "zoom_in").strip().lower()
    fx_low = (fx or "none").strip().lower()

    zoom_speed = 0.0018
    max_z = round(1.0 + min(0.20, zoom_speed * frames), 3)
    if cam == "zoom_out":
        z_expr = f"if(eq(on,1),{max_z},max(zoom-{zoom_speed},1.0))"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif cam == "pan_left":
        z_expr = "1.14"
        x_expr = f"(iw-iw/zoom)*(1-on/{frames})"
        y_expr = "ih/2-(ih/zoom/2)"
    elif cam == "pan_right":
        z_expr = "1.14"
        x_expr = f"(iw-iw/zoom)*(on/{frames})"
        y_expr = "ih/2-(ih/zoom/2)"
    elif cam == "shake_hit":
        z_expr = f"min(zoom+0.0022,{round(1.0 + min(0.22, 0.0022 * frames), 3)})"
        x_expr = "iw/2-(iw/zoom/2)+14*sin(on*1.9)*exp(-on/28)"
        y_expr = "ih/2-(ih/zoom/2)+8*cos(on*2.3)*exp(-on/28)"
    else:
        z_expr = f"min(zoom+{zoom_speed},{max_z})"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"

    fx_chain = ["noise=alls=7:allf=t+u"]
    if fx_low == "flash":
        fx_chain.append("eq=brightness='if(lt(t,0.18),0.18,0)'")
    elif fx_low == "vignette_pulse":
        fx_chain.append("vignette=angle='PI/4+0.12*sin(t*3.2)'")
    elif fx_low == "rain":
        fx_chain.append("eq=contrast=1.08:saturation=0.92")

    vf = (
        f"scale={CANVAS_WIDTH * 2}:{CANVAS_HEIGHT * 2}:force_original_aspect_ratio=increase,"
        f"crop={CANVAS_WIDTH * 2}:{CANVAS_HEIGHT * 2},"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={frames}:s={CANVAS_WIDTH * 2}x{CANVAS_HEIGHT * 2}:fps={CANVAS_FPS},"
        f"scale={CANVAS_WIDTH}:{CANVAS_HEIGHT}:flags=lanczos,"
        f"{','.join(fx_chain)},setsar=1,format=yuv420p"
    )
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-loop", "1", "-i", str(img_path),
        "-vf", vf,
        "-t", f"{dur:.3f}",
        "-fps_mode", "cfr", "-r", str(CANVAS_FPS), "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-an",
        str(out_mp4),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
    return res.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 10_000


def render_cf_flux_beat(
    beat: dict,
    duration_sec: float,
    out_mp4: Path,
    series_ctx: dict | None = None,
) -> dict[str, Any]:
    """Generate a storyboard frame via Cloudflare Workers AI FLUX.1-schnell and animate via FFmpeg."""
    account_id = (os.environ.get("CF_ACCOUNT_ID") or "").strip()
    api_token = (os.environ.get("CF_API_TOKEN") or "").strip()
    if not account_id or not api_token:
        return {
            "ok": False,
            "engine": "cf_flux_storyboard",
            "path": "",
            "error": "CF_ACCOUNT_ID or CF_API_TOKEN missing",
        }

    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{CF_FLUX_MODEL}"
    prompt = build_flux_prompt(beat, series_ctx=series_ctx)
    headers = {"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"}
    payload = {"prompt": prompt, "steps": CF_STEPS}

    tmp_img = None
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
        if not resp.ok:
            return {
                "ok": False,
                "engine": "cf_flux_storyboard",
                "path": "",
                "error": f"CF HTTP {resp.status_code}",
            }
        data = resp.json()
        b64_img = ((data.get("result") or {}).get("image") or "").strip()
        if not b64_img:
            return {
                "ok": False,
                "engine": "cf_flux_storyboard",
                "path": "",
                "error": "CF response missing result.image",
            }
        img_bytes = base64.b64decode(b64_img)
        if len(img_bytes) < 512:
            return {
                "ok": False,
                "engine": "cf_flux_storyboard",
                "path": "",
                "error": "CF decoded image too small",
            }

        fd, tmp_name = tempfile.mkstemp(prefix="mrbot_flux_", suffix=".png")
        os.close(fd)
        tmp_img = Path(tmp_name)
        tmp_img.write_bytes(img_bytes)

        ok = _animate_png_to_mp4(
            tmp_img,
            out_mp4,
            duration_sec=duration_sec,
            camera=str(beat.get("camera") or "zoom_in"),
            fx=str(beat.get("fx") or "none"),
        )
        if not ok:
            return {
                "ok": False,
                "engine": "cf_flux_storyboard",
                "path": "",
                "error": "ffmpeg storyboard animation failed",
            }
        return {"ok": True, "engine": "cf_flux_storyboard", "path": str(out_mp4), "error": ""}
    except Exception as exc:
        return {
            "ok": False,
            "engine": "cf_flux_storyboard",
            "path": "",
            "error": str(exc)[:240],
        }
    finally:
        if tmp_img and tmp_img.exists():
            try:
                tmp_img.unlink()
            except OSError:
                pass

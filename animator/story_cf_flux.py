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


def _get_style_and_negative(bible: dict) -> tuple[str, str, str]:
    """Return (preset_name, style_prompt, negative_prompt) from series_bible.json."""
    presets = bible.get("style_presets") if isinstance(bible.get("style_presets"), dict) else {}
    preset_name = str(bible.get("active_style_preset") or "modern_sharp").strip().lower()
    base_lock = str(
        bible.get("style_lock")
        or "cel-shaded graphic-novel noir, bold ink linework, deep navy, ice cyan, amber accents, stylized 2D animation, no text"
    ).strip()
    if preset_name in presets and str(presets[preset_name]).strip():
        preset_text = str(presets[preset_name]).strip()
        if "cel-shaded graphic-novel noir" not in preset_text.lower():
            style_text = f"cel-shaded graphic-novel noir, {preset_text}"
        else:
            style_text = preset_text
    else:
        style_text = base_lock
    neg_prompt = str(
        bible.get("negative_prompt")
        or "3D render, CGI sheen, plastic skin, photorealistic lighting, blurry face, extra limbs, text, watermark, logo"
    ).strip()
    return preset_name, style_text, neg_prompt


def build_flux_prompt(beat: dict, series_ctx: dict | None = None) -> str:
    """Prepend locked house style + character/location descriptions from series_bible.json."""
    bible = _load_bible()
    _preset_name, style_lock, neg_prompt = _get_style_and_negative(bible)
    chars = bible.get("characters") or {}
    locs = bible.get("locations") or {}

    parts = [style_lock]
    shot_type = str(beat.get("shot_type") or "").strip().lower()
    if shot_type:
        parts.append(f"Shot: {shot_type.replace('_', ' ')}")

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
                parts.append(f"Character: {ch_name} - {ch_desc}")
            elif ch_desc:
                parts.append(f"Character: {ch_desc}")
        elif ch:
            parts.append(f"Character: {ch}")

    subj_type = str(beat.get("subject_type") or "").strip().lower()
    char_desc = str(beat.get("character_desc") or "").strip()
    if subj_type and subj_type not in {"none", "environment"}:
        parts.append(f"Subject type: {subj_type}")
    if char_desc and (not char_key or char_key not in chars):
        parts.append(f"Character appearance: {char_desc[:220]}")

    pose = str(beat.get("expression") or beat.get("pose") or "").strip()
    if pose:
        parts.append(f"Expression/pose: {pose}")

    action_motion = str(beat.get("action_motion") or "").strip()
    if action_motion:
        parts.append(f"Action: {action_motion[:200]}")

    action = str(beat.get("visual_prompt") or beat.get("stock_query") or beat.get("narration") or "").strip()
    if action:
        parts.append(action[:200])

    # Concise negative bans appended without truncating action_motion or character identity
    core_text = " | ".join(parts)
    neg_suffix = f" | Avoid: {neg_prompt[:140]}"
    if len(core_text) + len(neg_suffix) <= 1400:
        return core_text + neg_suffix
    return core_text + " | Avoid: 3D, CGI, photorealistic, text, watermark"


def _animate_png_to_mp4(
    img_path: Path,
    out_mp4: Path,
    duration_sec: float,
    camera: str,
    fx: str,
    impact_hold_ms: int = 0,
) -> bool:
    """Upscale and animate a storyboard PNG into a 1080x1920 CFR 30 yuv420p beat MP4 via FFmpeg."""
    dur = max(0.6, float(duration_sec))
    frames = max(24, int(math.ceil(dur * CANVAS_FPS)))
    cam = (camera or "zoom_in").strip().lower()
    fx_low = (fx or "none").strip().lower()
    hold_ms = max(0, min(220, int(impact_hold_ms or 0)))

    from tools.ffmpeg_cmds import build_animate_png_cmd
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = build_animate_png_cmd(
        img_path,
        out_mp4,
        duration_sec=duration_sec,
        camera=camera,
        fx=fx,
        impact_hold_ms=impact_hold_ms,
        width=CANVAS_WIDTH,
        height=CANVAS_HEIGHT,
        fps=CANVAS_FPS,
    )
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", timeout=120)
    return res.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 10_000


def _score_keyframe_with_gemini(img_path: Path, prompt: str) -> float:
    """Score a candidate PNG via Gemini Vision (0..10), returning 5.0 if unavailable."""
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key or not img_path.exists():
        return 5.0
    try:
        b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={api_key}"
        body = {
            "contents": [
                {
                    "parts": [
                        {
                            "text": (
                                "Rate this animated storyboard frame from 0 to 10 for visual clarity, "
                                "dramatic framing, clean stylized 2D line art, no text/watermarks, and "
                                "alignment with: " + prompt[:240] + ". Reply with ONLY a single number."
                            )
                        },
                        {"inline_data": {"mime_type": "image/png", "data": b64}},
                    ]
                }
            ]
        }
        resp = requests.post(url, json=body, timeout=20)
        if not resp.ok:
            return 5.0
        txt = (
            (((resp.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or [{}])[0]
            .get("text", "5")
            .strip()
        )
        for tok in txt.replace(",", " ").split():
            try:
                val = float(tok)
                if 0.0 <= val <= 10.0:
                    return val
            except ValueError:
                continue
    except Exception:
        pass
    return 5.0


def _generate_cf_flux_png(prompt: str, out_png: Path) -> bool:
    """Generate a single PNG via Cloudflare Workers AI FLUX.1-schnell free tier."""
    account_id = (os.environ.get("CF_ACCOUNT_ID") or "").strip()
    api_token = (os.environ.get("CF_API_TOKEN") or "").strip()
    if not account_id or not api_token:
        return False
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{CF_FLUX_MODEL}"
    headers = {"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"}
    try:
        resp = requests.post(url, headers=headers, json={"prompt": prompt, "steps": CF_STEPS}, timeout=60)
        if not resp.ok:
            return False
        data = resp.json()
        b64_img = ((data.get("result") or {}).get("image") or "").strip()
        if not b64_img:
            return False
        img_bytes = base64.b64decode(b64_img)
        if len(img_bytes) < 512:
            return False
        out_png.parent.mkdir(parents=True, exist_ok=True)
        out_png.write_bytes(img_bytes)
        return True
    except Exception:
        return False


def select_best_hook_keyframe(
    prompt: str,
    out_png: Path,
    candidates: int = 3,
    scorer_fn=None,
) -> bool:
    """Generate up to N candidate PNGs, score them, save the winner to out_png, and clean temps."""
    n = max(1, min(4, int(candidates or 1)))
    scorer = scorer_fn or _score_keyframe_with_gemini
    tmp_files: list[Path] = []
    best_path: Path | None = None
    best_score = -1.0
    try:
        for i in range(n):
            fd, tmp_name = tempfile.mkstemp(prefix=f"mrbot_hook_{i}_", suffix=".png")
            os.close(fd)
            cand_path = Path(tmp_name)
            tmp_files.append(cand_path)
            if not _generate_cf_flux_png(prompt, cand_path):
                continue
            try:
                score = float(scorer(cand_path, prompt))
            except Exception:
                score = 0.0
            if best_path is None or score > best_score:
                best_score = score
                best_path = cand_path
        if best_path is None or not best_path.exists():
            return False
        out_png.parent.mkdir(parents=True, exist_ok=True)
        out_png.write_bytes(best_path.read_bytes())
        return True
    finally:
        for tf in tmp_files:
            if tf.exists():
                try:
                    tf.unlink()
                except OSError:
                    pass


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
    ctx = series_ctx or {}
    try:
        multitake = int(os.environ.get("HOOK_MULTITAKE_COUNT", "1").strip() or "1")
    except ValueError:
        multitake = 1
    use_multitake = multitake > 1 and int(ctx.get("beat_index") if ctx.get("beat_index") is not None else -1) == 0

    tmp_img = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="mrbot_flux_", suffix=".png")
        os.close(fd)
        tmp_img = Path(tmp_name)

        if use_multitake:
            if not select_best_hook_keyframe(prompt, tmp_img, candidates=multitake):
                return {
                    "ok": False,
                    "engine": "cf_flux_storyboard",
                    "path": "",
                    "error": "hook multitake keyframe generation failed",
                }
        else:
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
            tmp_img.write_bytes(img_bytes)

        ok = _animate_png_to_mp4(
            tmp_img,
            out_mp4,
            duration_sec=duration_sec,
            camera=str(beat.get("camera") or "zoom_in"),
            fx=str(beat.get("fx") or "none"),
            impact_hold_ms=int(beat.get("impact_hold_ms") or 0),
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

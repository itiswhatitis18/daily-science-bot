from __future__ import annotations

import base64
import datetime
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import requests

from animator.brand_theme import CANVAS_FPS, CANVAS_HEIGHT, CANVAS_WIDTH
from animator.story_cf_flux import CF_FLUX_MODEL, CF_STEPS, _get_style_and_negative, _load_bible, build_flux_prompt

ROOT = Path(__file__).resolve().parent.parent
QUEUE_ROOT = ROOT / "out" / "i2v_queue"
READY_ROOT = ROOT / "out" / "i2v_ready"


def _safe_slug(val: str, fallback: str = "episode") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", (val or "").strip()).strip("._")
    return cleaned or fallback


def _build_motion_prompt(beat: dict) -> str:
    subj = str(beat.get("subject_type") or "").strip().lower()
    expr = str(beat.get("expression") or beat.get("pose") or "").strip()
    action = str(beat.get("action_motion") or beat.get("visual_prompt") or beat.get("narration") or "").strip()
    cam = str(beat.get("camera") or "slow_push_in").strip().replace("_", " ")
    parts = ["smooth stylized character animation, natural continuous motion, no static freeze"]
    if subj in {"woman", "man", "animal", "group"}:
        parts.append(f"subject: {subj}")
    if expr:
        parts.append(f"expression: {expr}")
    if action:
        parts.append(action[:260])
    if cam:
        parts.append(f"camera: {cam}")
    parts.append("no text, no watermark, clean consistent silhouette and face")
    return " | ".join(parts)[:700]


def _normalize_i2v_clip(raw_mp4: Path, out_mp4: Path, duration_sec: float) -> bool:
    dur = max(0.6, float(duration_sec))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(raw_mp4),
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


def _generate_anchor_png(prompt: str, out_png: Path) -> bool:
    if out_png.exists() and out_png.stat().st_size > 2_000:
        return True
    account_id = (os.environ.get("CF_ACCOUNT_ID") or "").strip()
    api_token = (os.environ.get("CF_API_TOKEN") or "").strip()
    if not account_id or not api_token:
        return False
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{CF_FLUX_MODEL}"
    try:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"},
            json={"prompt": prompt, "steps": CF_STEPS},
            timeout=90,
        )
        if resp.status_code != 200:
            return False
        ctype = (resp.headers.get("content-type") or "").lower()
        img_bytes = b""
        if "application/json" in ctype:
            j = resp.json()
            b64 = ((j.get("result") or {}).get("image") or "").strip()
            if b64:
                img_bytes = base64.b64decode(b64)
        else:
            img_bytes = resp.content or b""
        if len(img_bytes) < 2_000:
            return False
        out_png.parent.mkdir(parents=True, exist_ok=True)
        out_png.write_bytes(img_bytes)
        return True
    except Exception:
        return False


def fetch_ready_clips_from_github_release(
    item_id: str,
    ready_root: Path | None = None,
    repo: str | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Download pre-rendered beat_*.mp4 / seg_*.mp4 assets from GitHub Release i2v-ready-{slug}."""
    enabled = os.environ.get("I2V_RELEASE_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}
    if not enabled:
        return {"ok": False, "downloaded": 0, "reason": "disabled"}

    gh_repo = (repo or os.environ.get("GITHUB_REPOSITORY") or "").strip()
    gh_token = (token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if not gh_repo or not gh_token:
        return {"ok": False, "downloaded": 0, "reason": "missing_credentials"}

    slug = _safe_slug(item_id)
    tag = f"i2v-ready-{slug}"
    url = f"https://api.github.com/repos/{gh_repo}/releases/tags/{tag}"
    headers = {
        "Authorization": f"Bearer {gh_token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=30)
        if resp.status_code == 404:
            return {"ok": False, "downloaded": 0, "reason": "not_found", "release_tag": tag}
        if not resp.ok:
            return {"ok": False, "downloaded": 0, "reason": f"http_{resp.status_code}", "release_tag": tag}
        data = resp.json()
        assets = data.get("assets") or []
    except Exception as exc:
        return {"ok": False, "downloaded": 0, "reason": str(exc)[:160], "release_tag": tag}

    target_dir = (Path(ready_root) if ready_root else READY_ROOT) / slug
    target_dir.mkdir(parents=True, exist_ok=True)
    downloaded = 0
    for asset in assets:
        name = str(asset.get("name") or "").strip()
        if not re.match(r"^(beat|seg)_\d+\.mp4$", name):
            continue
        dest = target_dir / name
        if dest.exists() and dest.stat().st_size > 10_000:
            continue
        dl_url = str(asset.get("url") or asset.get("browser_download_url") or "").strip()
        if not dl_url:
            continue
        dl_headers = {
            "Authorization": f"Bearer {gh_token}",
            "Accept": "application/octet-stream",
        }
        try:
            r_bin = requests.get(dl_url, headers=dl_headers, timeout=120)
            if not r_bin.ok or not r_bin.content:
                continue
            part = target_dir / f"{name}.part"
            part.write_bytes(r_bin.content)
            part.replace(dest)
            downloaded += 1
        except Exception:
            continue
    return {"ok": True, "downloaded": downloaded, "release_tag": tag, "target_dir": str(target_dir)}


def _upsert_manifest_entry(
    manifest_path: Path,
    item_id: str,
    entry: dict,
    meta: dict | None = None,
) -> None:
    data: dict[str, Any] = {"schema_version": 2, "item_id": item_id, "beats": []}
    if manifest_path.exists():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("beats"), list):
                data = loaded
        except Exception:
            pass
    beats = [b for b in data["beats"] if isinstance(b, dict) and b.get("beat_index") != entry["beat_index"]]
    beats.append(entry)
    beats.sort(key=lambda x: int(x.get("beat_index") or 0))
    data["schema_version"] = 2
    data["item_id"] = item_id
    data["release_tag"] = f"i2v-ready-{_safe_slug(item_id)}"
    data["updated_at_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    if meta:
        for k in ("month_key", "season_number", "episode", "style_preset", "negative_prompt"):
            if k in meta:
                data[k] = meta[k]
    data["beats"] = beats
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def render_gpu_i2v_beat(
    beat: dict,
    duration_sec: float,
    out_mp4: Path,
    series_ctx: dict | None = None,
    ready_root: Path | None = None,
    queue_root: Path | None = None,
) -> dict[str, Any]:
    ctx = series_ctx or {}
    item_id = _safe_slug(str(ctx.get("item_id") or out_mp4.parent.name or "episode"))
    beat_idx = int(ctx.get("beat_index") if ctx.get("beat_index") is not None else 0)
    r_root = Path(ready_root) if ready_root else READY_ROOT
    q_root = Path(queue_root) if queue_root else QUEUE_ROOT

    ready_dir = r_root / item_id
    for cand_name in (f"beat_{beat_idx}.mp4", f"seg_{beat_idx}.mp4"):
        cand = ready_dir / cand_name
        if cand.exists() and cand.stat().st_size > 10_000:
            if _normalize_i2v_clip(cand, Path(out_mp4), duration_sec):
                return {"ok": True, "engine": "gpu_i2v", "path": str(out_mp4), "error": ""}
            return {"ok": False, "engine": "gpu_i2v", "path": "", "error": f"ffmpeg normalize failed for {cand.name}"}

    prompt = build_flux_prompt(beat, series_ctx=ctx)
    motion_prompt = _build_motion_prompt(beat)
    preset_name, _style_txt, neg_prompt = _get_style_and_negative(_load_bible())
    q_dir = q_root / item_id
    keyframe_png = q_dir / f"beat_{beat_idx}.png"
    has_png = _generate_anchor_png(prompt, keyframe_png)
    manifest_path = q_dir / "manifest.json"
    _upsert_manifest_entry(
        manifest_path,
        item_id,
        {
            "beat_index": beat_idx,
            "duration_sec": round(float(duration_sec), 3),
            "style_preset": preset_name,
            "negative_prompt": neg_prompt,
            "shot_type": str(beat.get("shot_type") or ""),
            "impact_hold_ms": max(0, min(220, int(beat.get("impact_hold_ms") or 0))),
            "subject_type": str(beat.get("subject_type") or ""),
            "character_desc": str(beat.get("character_desc") or ""),
            "character": str(beat.get("character") or ""),
            "scene": str(beat.get("scene") or ""),
            "expression": str(beat.get("expression") or beat.get("pose") or ""),
            "action_motion": str(beat.get("action_motion") or ""),
            "camera": str(beat.get("camera") or "zoom_in"),
            "image_prompt": prompt,
            "motion_prompt": motion_prompt,
            "keyframe_png": str(keyframe_png) if has_png else "",
            "expected_output_mp4": f"out/i2v_ready/{item_id}/beat_{beat_idx}.mp4",
        },
        meta={
            "month_key": str(ctx.get("month_key") or ""),
            "season_number": int(ctx.get("season_number") or 1),
            "episode": int(ctx.get("episode") or 1),
            "style_preset": preset_name,
            "negative_prompt": neg_prompt,
        },
    )
    return {
        "ok": False,
        "engine": "gpu_i2v_queue",
        "awaiting_i2v": True,
        "manifest": str(manifest_path),
        "keyframe_png": str(keyframe_png) if has_png else "",
        "path": "",
        "error": f"awaiting GPU I2V clip at out/i2v_ready/{item_id}/beat_{beat_idx}.mp4",
    }

"""Autonomous strict-isolation music publisher (MUSIC_* secrets ONLY)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
KILL_SWITCH_PATH = OUT_DIR / "kill_switch.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _is_kill_switch_active(path: Path | None = None) -> bool:
    p = path or KILL_SWITCH_PATH
    if not p.exists():
        return False
    try:
        return bool((json.loads(p.read_text(encoding="utf-8")) or {}).get("active", False))
    except Exception:
        return False


def get_music_credentials(env: dict[str, str] | None = None) -> dict[str, str]:
    """Read ONLY MUSIC_* secrets. NEVER fall back to YT_REFRESH_TOKEN, META_*, or SERIES_*."""
    e = env if env is not None else os.environ
    return {
        "yt_refresh_token": str(e.get("MUSIC_YT_REFRESH_TOKEN") or "").strip(),
        "ig_user_id": str(e.get("MUSIC_IG_USER_ID") or "").strip(),
        "meta_page_id": str(e.get("MUSIC_META_PAGE_ID") or "").strip(),
        "meta_access_token": str(e.get("MUSIC_META_ACCESS_TOKEN") or "").strip(),
        "yt_playlist": str(e.get("MUSIC_YT_PLAYLIST") or "").strip(),
    }


def build_music_yt_insert_body(
    data: dict[str, Any],
    publish_at_utc: str | None = None,
    include_paid_promo: bool = True,
) -> dict[str, Any]:
    """Build YouTube videos.insert body for music_drop with explicit hasPaidProductPlacement=False."""
    title = str(data.get("yt_title") or data.get("title") or data.get("slug") or "Music Short")[:100]
    desc = str(data.get("yt_description") or data.get("caption") or "").strip()[:4900]
    status: dict[str, Any] = {
        "privacyStatus": "private" if publish_at_utc else "public",
        "selfDeclaredMadeForKids": False,
    }
    if publish_at_utc:
        status["publishAt"] = str(publish_at_utc).strip()
    body: dict[str, Any] = {
        "snippet": {
            "title": title,
            "description": desc,
            "categoryId": "10",
        },
        "status": status,
    }
    if include_paid_promo:
        body["paidProductPlacementDetails"] = {"hasPaidProductPlacement": False}
    return body


def publish_music_track(
    meta_path: Path,
    force_manual: bool = False,
    env: dict[str, str] | None = None,
    overrides: dict[str, Any] | None = None,
    kill_switch_path: Path | None = None,
    yt_uploader: Callable[[dict[str, Any], dict[str, str]], str] | None = None,
    ig_uploader: Callable[[dict[str, Any], dict[str, str]], str] | None = None,
    fb_uploader: Callable[[dict[str, Any], dict[str, str]], str] | None = None,
) -> dict[str, Any]:
    """Autonomously publish a rendered music track when QA passes, respecting strict MUSIC_* isolation."""
    if not meta_path.exists():
        return {"ok": False, "reason": "meta_missing"}
    data = json.loads(meta_path.read_text(encoding="utf-8"))

    if overrides is None:
        try:
            import channel_config
            overrides = channel_config.get_effective_overrides("music")
        except Exception:
            overrides = {}

    autopublish = bool(overrides.get("autopublish", True))
    min_qa_score = float(overrides.get("min_qa_score", 7.0) or 7.0)
    hard_pass = bool(data.get("hard_qa_pass", False))
    qa_score = float(data.get("qa_score") or 0.0)

    if _is_kill_switch_active(kill_switch_path):
        data["status"] = "held_kill_switch"
        _atomic_write_json(meta_path, data)
        return {"ok": False, "status": "held_kill_switch", "reason": "kill_switch_active"}

    if not force_manual:
        if not autopublish:
            data["status"] = "rendered_pending_approval"
            _atomic_write_json(meta_path, data)
            return {"ok": False, "status": "rendered_pending_approval", "reason": "autopublish_disabled"}
        if not hard_pass:
            data["status"] = "held_below_threshold"
            _atomic_write_json(meta_path, data)
            return {"ok": False, "status": "held_below_threshold", "reason": "hard_qa_failed"}
        if qa_score < min_qa_score:
            data["status"] = "held_below_threshold"
            _atomic_write_json(meta_path, data)
            return {"ok": False, "status": "held_below_threshold", "reason": f"qa_score:{qa_score}<{min_qa_score}"}

    creds = get_music_credentials(env)
    published = data.get("published") if isinstance(data.get("published"), dict) else {"yt": "", "ig": "", "fb": ""}
    results: dict[str, str] = {}
    skipped: list[str] = []

    # Resolve peak IST window + build YT insert body with explicit hasPaidProductPlacement=False
    publish_at_utc = None
    try:
        from tools import peak_scheduler
        pw = peak_scheduler.resolve_peak_publish_window("music", overrides=overrides)
        if pw.get("use_yt_publish_at"):
            publish_at_utc = pw.get("target_publish_utc")
        data["peak_window_ist"] = pw.get("target_publish_ist")
        data["peak_source"] = pw.get("peak_source")
    except Exception as exc:
        print(f"[MusicPublish] peak_scheduler fallback: {exc}")
    yt_insert_body = build_music_yt_insert_body(data, publish_at_utc=publish_at_utc)
    data["_yt_insert_body_preview"] = yt_insert_body

    # YouTube (MUSIC_YT_REFRESH_TOKEN only)
    if published.get("yt"):
        results["yt"] = str(published["yt"])
        skipped.append("yt:already_published")
    elif not creds["yt_refresh_token"]:
        skipped.append("yt:manual_only: MUSIC_* secret not configured")
    elif yt_uploader is not None:
        yt_id = str(yt_uploader(data, creds) or "").strip()
        if yt_id:
            published["yt"] = yt_id
            results["yt"] = yt_id
            data["published"] = published
            _atomic_write_json(meta_path, data)
    else:
        skipped.append("yt:uploader_not_wired")

    # Instagram (MUSIC_IG_USER_ID + MUSIC_META_ACCESS_TOKEN only)
    if published.get("ig"):
        results["ig"] = str(published["ig"])
        skipped.append("ig:already_published")
    elif not (creds["ig_user_id"] and creds["meta_access_token"]):
        skipped.append("ig:manual_only: MUSIC_* secret not configured")
    elif ig_uploader is not None:
        ig_id = str(ig_uploader(data, creds) or "").strip()
        if ig_id:
            published["ig"] = ig_id
            results["ig"] = ig_id
            data["published"] = published
            _atomic_write_json(meta_path, data)
    else:
        skipped.append("ig:uploader_not_wired")

    # Facebook (MUSIC_META_PAGE_ID + MUSIC_META_ACCESS_TOKEN only)
    if published.get("fb"):
        results["fb"] = str(published["fb"])
        skipped.append("fb:already_published")
    elif not (creds["meta_page_id"] and creds["meta_access_token"]):
        skipped.append("fb:manual_only: MUSIC_* secret not configured")
    elif fb_uploader is not None:
        fb_id = str(fb_uploader(data, creds) or "").strip()
        if fb_id:
            published["fb"] = fb_id
            results["fb"] = fb_id
            data["published"] = published
            _atomic_write_json(meta_path, data)
    else:
        skipped.append("fb:uploader_not_wired")

    data["published"] = published
    if any(published.get(k) for k in ("yt", "ig", "fb")):
        data["status"] = "published"
    _atomic_write_json(meta_path, data)
    return {
        "ok": True,
        "status": data.get("status", "manual_only"),
        "slug": data.get("slug", meta_path.stem),
        "published": dict(published),
        "skipped": skipped,
    }


def format_music_publish_receipt(data: dict[str, Any], pub_result: dict[str, Any]) -> str:
    pub = pub_result.get("published") or {}
    lines = [
        f"Music Drop Published: {data.get('slug', '')}",
        f"Lang: {data.get('language', '')} | Mood: {data.get('mood', '')} | Dur: {data.get('target_duration_s', '')}s",
        f"QA: {data.get('qa_score', 0)}/10 | Sync: {data.get('sync_mode', '')}",
        f"YT: {pub.get('yt') or '-'} | IG: {pub.get('ig') or '-'} | FB: {pub.get('fb') or '-'}",
    ]
    return "\n".join(lines)[:3800]

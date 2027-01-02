import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import requests

from mrbot_utils import (
    iter_all_item_jsons,
    now_utc,
    parse_iso_utc,
    read_json,
    write_json,
)

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
GRAPH_VER = os.environ.get("META_GRAPH_VER", "v22.0").strip() or "v22.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VER}"
YT_DAILY_CAP = 4
QUOTA_DEFER_OLDEST_HOURS = 22.0


def _account_prefix(lang: str = "", is_series: bool = False) -> str:
    """Resolve optional account env prefix (SERIES_ACCOUNT_PREFIX or multi_account_map)."""
    if is_series:
        series_prefix = (os.environ.get("SERIES_ACCOUNT_PREFIX") or "").strip()
        if series_prefix:
            return series_prefix
    channel_mode = (os.environ.get("CHANNEL_MODE") or "single_channel_hybrid").strip().lower()
    if lang and channel_mode == "multi_account_map":
        return f"{lang.upper()}_"
    return ""


def _account_scope_key(lang: str = "", is_series: bool = False) -> str:
    prefix = _account_prefix(lang=lang, is_series=is_series)
    return prefix.rstrip("_").lower() if prefix else "primary"


def _env(name: str, lang: str = "", is_series: bool = False) -> str:
    prefix = _account_prefix(lang=lang, is_series=is_series)
    if prefix:
        scoped = os.environ.get(f"{prefix}{name}", "").strip()
        if scoped:
            return scoped
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing env var: {prefix + name if prefix else name}")
    return val


def _opt_env(name: str, lang: str = "", default: str = "", is_series: bool = False) -> str:
    prefix = _account_prefix(lang=lang, is_series=is_series)
    if prefix:
        scoped = os.environ.get(f"{prefix}{name}", "").strip()
        if scoped:
            return scoped
    return (os.environ.get(name) or default).strip()


def _yt_token(lang: str = "", is_series: bool = False) -> str:
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": _env("YT_CLIENT_ID", lang, is_series=is_series),
            "client_secret": _env("YT_CLIENT_SECRET", lang, is_series=is_series),
            "refresh_token": _env("YT_REFRESH_TOKEN", lang, is_series=is_series),
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if not r.ok:
        raise RuntimeError(f"YT OAuth {r.status_code}: {r.text}")
    tok = r.json().get("access_token")
    if not tok:
        raise RuntimeError(f"YT OAuth missing token: {r.text}")
    return tok


def check_rolling_24h_yt_cap(
    out_dir: Path | None = None,
    account_scope: str = "primary",
    now_dt: datetime.datetime | None = None,
    cap: int = YT_DAILY_CAP,
) -> dict:
    """Count unique YT publish timestamps in the last rolling 24h for the target account.

    Ignores IG-only `ab` trial tests (items without yt_video_id / published_results.youtube).
    Returns dict with: count, allowed, status ('ok' | 'defer' | 'block'), oldest_age_hours.
    """
    target_dir = out_dir or OUT_DIR
    ref_now = now_dt or now_utc()
    seen_ts: list[datetime.datetime] = []
    seen_keys: set[str] = set()

    for p, info in iter_all_item_jsons(target_dir, include_legacy_shadowed=False):
        data = read_json(p)
        if not data:
            continue
        # Only count items targeting the same YT account scope.
        is_ser = info["cohort"] == "series"
        item_scope = str(data.get("_yt_account_scope") or _account_scope_key(info["lang"], is_series=is_ser)).lower()
        if item_scope != account_scope.lower():
            continue
        # Never count IG-only `ab` trial tests.
        pub_res = data.get("published_results") if isinstance(data.get("published_results"), dict) else {}
        has_yt = bool(data.get("yt_video_id") or pub_res.get("youtube"))
        if not has_yt:
            continue
        ts_str = str(data.get("_published_at") or data.get("_yt_published_at") or "").strip()
        if not ts_str:
            continue
        dt = parse_iso_utc(ts_str)
        if dt is None:
            continue
        age_h = (ref_now - dt).total_seconds() / 3600.0
        if 0.0 <= age_h < 24.0:
            uniq_key = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            if uniq_key not in seen_keys:
                seen_keys.add(uniq_key)
                seen_ts.append(dt)

    count = len(seen_ts)
    if count < cap:
        return {"count": count, "allowed": True, "status": "ok", "oldest_age_hours": None}

    oldest = min(seen_ts)
    oldest_age_h = round((ref_now - oldest).total_seconds() / 3600.0, 2)
    if oldest_age_h >= QUOTA_DEFER_OLDEST_HOURS:
        return {"count": count, "allowed": False, "status": "defer", "oldest_age_hours": oldest_age_h}
    return {"count": count, "allowed": False, "status": "block", "oldest_age_hours": oldest_age_h}


def _fb_page_token(user_tok: str, page_id: str) -> str:
    try:
        r = requests.get(
            f"{GRAPH_BASE}/{page_id}",
            params={"fields": "access_token", "access_token": user_tok},
            timeout=20,
        )
        if r.ok:
            pt = (r.json().get("access_token") or "").strip()
            if pt:
                return pt
    except Exception as exc:
        print(f"[FB] Page token note: {exc}")
    return user_tok


def _ensure_mp4(meta_path: Path, mp4_path: Path, day: int, lang: str):
    if mp4_path.exists() and mp4_path.stat().st_size > 50_000:
        return
    pre = json.loads(meta_path.read_text(encoding="utf-8"))
    keep = ("yt_video_id", "yt_url", "fb_reel_id", "ig_media_id", "ig_trial_media_id", "_published_at")
    saved = {k: pre[k] for k in keep if pre.get(k)}

    cmd = [sys.executable, str(ROOT / "make_video.py"), "--day", str(day)]
    if lang:
        cmd.extend(["--lang", lang])
    print(f"[Render] Building {mp4_path.name}...")
    subprocess.run(cmd, check=True)

    if saved and meta_path.exists():
        post = json.loads(meta_path.read_text(encoding="utf-8"))
        for k, v in saved.items():
            if not post.get(k):
                post[k] = v
        meta_path.write_text(json.dumps(post, indent=2, ensure_ascii=False), encoding="utf-8")
    if not mp4_path.exists():
        raise FileNotFoundError(f"Missing video after render: {mp4_path}")


def _probe_duration(path: Path) -> float:
    res = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        return float(res.stdout.strip())
    except ValueError:
        return 0.0


def _prep_meta_mp4(src: Path, dst: Path) -> Path:
    """Normalize and compress MP4 (<18 MB, <=58s, 1080x1920 30fps) for FB & IG Reels."""
    if dst.exists() and dst.stat().st_size > 50_000:
        return dst

    dur = _probe_duration(src)
    speed = min(1.45, dur / 58.0) if dur > 58.5 else 1.0

    vf_parts = []
    if speed > 1.0:
        vf_parts.append(f"setpts=PTS/{speed:.4f}")
    vf_parts.extend([
        "scale=1080:1920:force_original_aspect_ratio=decrease",
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2",
        "setsar=1",
        "fps=30",
        "format=yuv420p",
    ])

    cmd = ["ffmpeg", "-y", "-i", str(src), "-t", "59.0", "-vf", ",".join(vf_parts)]
    if speed > 1.0:
        cmd.extend(["-af", f"atempo={speed:.4f}"])

    cmd.extend([
        "-fps_mode", "cfr",
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.0",
        "-g", "30", "-keyint_min", "30", "-sc_threshold", "0",
        "-b:v", "2000k", "-maxrate", "2400k", "-bufsize", "4800k",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
        "-map_metadata", "-1", "-shortest", "-movflags", "+faststart",
        str(dst),
    ])
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0 or not dst.exists() or dst.stat().st_size < 50_000:
        return src
    print(f"[Meta] Normalized {dst.name}: size={dst.stat().st_size} speed={speed:.2f}x")
    return dst


def _resolve_cover_path(mp4_path: Path, data: dict) -> Path | None:
    qa = data.get("qa_report") or {}
    if qa.get("cover_path"):
        cand = OUT_DIR / str(qa["cover_path"])
        if cand.exists():
            return cand
    cand2 = mp4_path.with_name(f"{mp4_path.stem}_cover.jpg")
    if cand2.exists():
        return cand2
    return None


def sanitize_series_yt_title(title: str) -> str:
    """Move leading '[Ep X/Y]' or '[Ep X/Y | ...]' off the front of YouTube Shorts titles."""
    t = str(title or "").strip()
    m = re.match(r"^\s*\[(Ep\s*\d+(?:/\d+)?(?:\s*\|[^\]]*)?)\]\s*(.+)$", t, re.IGNORECASE)
    if not m:
        return t[:100]
    ep_tag = m.group(1).strip()
    rest = m.group(2).strip()
    if ep_tag.lower() in rest.lower():
        return rest[:100]
    return f"{rest} | {ep_tag}"[:100]


def compute_publish_state(data: dict) -> str:
    """Compute unified publish_state from platform IDs."""
    yt_id = str(data.get("yt_video_id") or "").strip()
    ig_id = str(data.get("ig_media_id") or "").strip()
    fb_id = str(data.get("fb_video_id") or data.get("fb_reel_id") or "").strip()
    pmode = str(data.get("platform_mode") or "").strip().lower()
    if pmode == "yt_only":
        return "yt_only_complete" if yt_id else "unpublished"
    if yt_id and ig_id and fb_id:
        return "complete"
    if yt_id or ig_id or fb_id:
        return "partial"
    return "unpublished"


def check_yt_channel_id_lock(tok: str, expected_channel_id: str) -> bool:
    """Verify the dedicated refresh token maps to expected_channel_id before uploading."""
    exp = str(expected_channel_id or "").strip()
    if not exp:
        return True
    r = requests.get(
        "https://www.googleapis.com/youtube/v3/channels",
        params={"part": "id", "mine": "true"},
        headers={"Authorization": f"Bearer {tok}"},
        timeout=20,
    )
    if not r.ok:
        raise RuntimeError(f"Channel ID lock check failed ({r.status_code}): {r.text[:140]}")
    items = r.json().get("items") or []
    actual = str((items[0] or {}).get("id") or "").strip() if items else ""
    if actual != exp:
        raise RuntimeError(f"Channel ID lock mismatch: expected={exp}, actual={actual or 'none'}")
    return True


def find_existing_yt_video_by_title(tok: str, title: str, max_results: int = 15) -> tuple[str | None, str | None]:
    """Check recent uploads via playlistItems.list (1 unit) for matching normalized title."""
    norm_target = re.sub(r"\s+", " ", str(title or "").strip().lower())
    if not norm_target:
        return None, None
    try:
        ch = requests.get(
            "https://www.googleapis.com/youtube/v3/channels",
            params={"part": "contentDetails", "mine": "true"},
            headers={"Authorization": f"Bearer {tok}"},
            timeout=20,
        )
        if not ch.ok:
            return None, f"channels_http_{ch.status_code}"
        items = ch.json().get("items") or []
        uploads_id = ((items[0].get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads", "") if items else ""
        if not uploads_id:
            return None, "missing_uploads_playlist"
        pl = requests.get(
            "https://www.googleapis.com/youtube/v3/playlistItems",
            params={"part": "snippet,contentDetails", "playlistId": uploads_id, "maxResults": max_results},
            headers={"Authorization": f"Bearer {tok}"},
            timeout=20,
        )
        if not pl.ok:
            return None, f"playlist_http_{pl.status_code}"
        for it in pl.json().get("items") or []:
            snip = it.get("snippet") or {}
            cd = it.get("contentDetails") or {}
            vid = str(cd.get("videoId") or (snip.get("resourceId") or {}).get("videoId") or "").strip()
            t = re.sub(r"\s+", " ", str(snip.get("title") or "").strip().lower())
            if vid and t == norm_target:
                return vid, None
        return None, None
    except Exception as exc:
        return None, str(exc)[:80]


def _build_yt_payload(
    data: dict,
    lang: str,
    is_series: bool = False,
    include_paid_promo: bool = True,
    publish_at_utc: str | None = None,
) -> dict:
    privacy = (_opt_env("YT_PRIVACY", lang, "public", is_series=is_series) or "public").lower()
    if privacy not in {"public", "unlisted", "private"}:
        privacy = "public"

    raw_t = data.get("yt_title") or data.get("title") or data.get("topic")
    title = (raw_t or "Science Short")[:100]
    if is_series:
        title = sanitize_series_yt_title(title)
    desc = (data.get("yt_description") or data.get("description") or "").strip()

    related_id = (data.get("yt_related_video_id") or os.environ.get("YT_RELATED_VIDEO_ID", "")).strip()
    if related_id and related_id not in desc:
        desc = f"{desc}\n\nWatch next: https://youtube.com/shorts/{related_id}".strip()

    htags = [
        "#" + re.sub(r"[^\w]", "", str(t).lstrip("#"))
        for t in (data.get("yt_hashtags") or ["#Shorts"])
        if re.sub(r"[^\w]", "", str(t).lstrip("#"))
    ][:12]
    hstr = " ".join(htags)
    if hstr and "#" not in desc:
        desc = f"{desc}\n\n{hstr}".strip()

    tags = [
        re.sub(r"[^\w ]", "", str(t).lstrip("#")).strip()[:30]
        for t in (data.get("yt_tags") or [])
        if re.sub(r"[^\w ]", "", str(t).lstrip("#")).strip()
    ][:18]

    status_obj = {
        "privacyStatus": privacy,
        "selfDeclaredMadeForKids": False,
    }
    if publish_at_utc:
        status_obj["privacyStatus"] = "private"
        status_obj["publishAt"] = str(publish_at_utc).strip()
    if data.get("_ai_generated") or data.get("_contains_synthetic_media") is True:
        status_obj["containsSyntheticMedia"] = True
    elif "_contains_synthetic_media" in data:
        status_obj["containsSyntheticMedia"] = bool(data["_contains_synthetic_media"])

    payload = {
        "snippet": {
            "title": title,
            "description": desc[:4900],
            "tags": tags,
            "categoryId": "24" if is_series else "28",
        },
        "status": status_obj,
    }
    if include_paid_promo:
        payload["paidProductPlacementDetails"] = {"hasPaidProductPlacement": False}
    return payload


def _yt_is_processed(vid: str, tok: str) -> bool:
    try:
        r = requests.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "status", "id": vid},
            headers={"Authorization": f"Bearer {tok}"},
            timeout=20,
        )
        if not r.ok:
            print(f"[YouTube] videos.list(status) failed ({r.status_code}): {r.text[:140]}")
            return False
        items = r.json().get("items") or []
        if not items:
            return False
        up_status = str(((items[0].get("status") or {}).get("uploadStatus")) or "").lower()
        return up_status == "processed"
    except Exception as exc:
        print(f"[YouTube] videos.list(status) error: {exc}")
        return False


def _post_yt_first_comment(vid: str, comment_text: str, tok: str) -> bool:
    text = (comment_text or "").strip()
    if not text:
        return False
    try:
        r = requests.post(
            "https://www.googleapis.com/youtube/v3/commentThreads",
            params={"part": "snippet"},
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            json={
                "snippet": {
                    "videoId": vid,
                    "topLevelComment": {"snippet": {"textOriginal": text[:500]}},
                }
            },
            timeout=20,
        )
        if r.ok:
            print(f"[YouTube] Posted first comment on {vid}")
            return True
        print(f"[YouTube] First comment skipped ({r.status_code}): {r.text[:160]}")
        return False
    except Exception as exc:
        print(f"[YouTube] First comment warning: {exc}")
        return False


def _try_set_yt_thumbnail(vid: str, cover_path: Path, tok: str) -> str:
    """Attempt thumbnails.set ONLY after uploadStatus == 'processed' (else defer)."""
    if not cover_path or not cover_path.exists():
        return "missing"
    if cover_path.stat().st_size > 50 * 1024 * 1024:
        print(f"[YouTube] Skipping cover > 50 MB: {cover_path.name}")
        return "oversize"
    if not _yt_is_processed(vid, tok):
        print(f"[YouTube] {vid} not yet processed; deferring thumbnails.set to next poll tick.")
        return "deferred"
    try:
        thumb_resp = requests.post(
            "https://www.googleapis.com/upload/youtube/v3/thumbnails/set",
            params={"videoId": vid, "uploadType": "media"},
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "image/jpeg"},
            data=cover_path.read_bytes(),
            timeout=30,
        )
        if thumb_resp.ok:
            print(f"[YouTube] Custom cover thumbnail set for {vid}")
            return "set"
        print(f"[YouTube] Thumbnail rejected ({thumb_resp.status_code}): {thumb_resp.text[:160]}")
        return "rejected"
    except Exception as exc:
        print(f"[YouTube] Thumbnail warning: {exc}")
        return "error"


SLOT_PLAYLIST_ENV = {
    "science_morning": "YT_PLAYLIST_SCIENCE",
    "science_midday": "YT_PLAYLIST_SCIENCE",
    "finance_midday": "YT_PLAYLIST_FINANCE",
    "night_series": "YT_PLAYLIST_SERIES",
}


def _assign_slot_playlist(vid: str, data: dict, tok: str, is_series: bool = False) -> str | None:
    """Assign uploaded YouTube video to slot-specific playlist env var if configured."""
    slot = str(data.get("slot") or ("night_series" if is_series else "science_morning")).strip().lower()
    env_name = SLOT_PLAYLIST_ENV.get(slot, "")
    pl_id = (os.environ.get(env_name) or "").strip() if env_name else ""
    if not pl_id:
        return None
    try:
        ins = requests.post(
            "https://www.googleapis.com/youtube/v3/playlistItems",
            params={"part": "snippet"},
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            json={
                "snippet": {
                    "playlistId": pl_id,
                    "resourceId": {"kind": "youtube#video", "videoId": vid},
                }
            },
            timeout=20,
        )
        if ins.ok:
            print(f"[YouTube] Added {vid} to slot playlist {env_name} ({pl_id})")
            return pl_id
        print(f"[YouTube] Slot playlist warning ({ins.status_code}): {ins.text[:160]}")
    except Exception as exc:
        print(f"[YouTube] Slot playlist integration warning: {exc}")
    return None


def _assign_series_playlist(vid: str, data: dict, tok: str) -> str | None:
    """Find/create `Season {s}: {topic}`, cache yt_playlist_id in series_catalog.json, and append episode."""
    try:
        import series_manager
        season_num = int(data.get("season_number") or 1)
        month_key = str(data.get("month_key") or "")
        catalog = series_manager.load_series_catalog()
        season = (catalog.get("seasons") or {}).get(month_key) or {}
        pl_title = f"Season {season_num}: {season.get('title') or season.get('topic') or month_key}"
        pl_id = str(season.get("yt_playlist_id") or "").strip()

        if not pl_id:
            cr = requests.post(
                "https://www.googleapis.com/youtube/v3/playlists",
                params={"part": "snippet,status"},
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                json={
                    "snippet": {"title": pl_title[:100], "description": str(season.get("premise") or "")[:400]},
                    "status": {"privacyStatus": "public"},
                },
                timeout=20,
            )
            if cr.ok:
                pl_id = str(cr.json().get("id") or "")
                if pl_id and month_key in (catalog.get("seasons") or {}):
                    catalog["seasons"][month_key]["yt_playlist_id"] = pl_id
                    series_manager.save_series_catalog(catalog)
                    print(f"[YouTube] Created playlist '{pl_title}' ({pl_id})")
            else:
                print(f"[YouTube] Playlist create warning ({cr.status_code}): {cr.text[:160]}")
                return None

        if pl_id:
            ins = requests.post(
                "https://www.googleapis.com/youtube/v3/playlistItems",
                params={"part": "snippet"},
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                json={
                    "snippet": {
                        "playlistId": pl_id,
                        "resourceId": {"kind": "youtube#video", "videoId": vid},
                    }
                },
                timeout=20,
            )
            if ins.ok:
                print(f"[YouTube] Added {vid} to playlist {pl_id}")
                return pl_id
            print(f"[YouTube] Playlist append warning ({ins.status_code}): {ins.text[:160]}")
    except Exception as exc:
        print(f"[YouTube] Playlist integration warning: {exc}")
    return None


def _resolve_yt_account(data: dict, is_series: bool = False) -> str:
    """Resolve strict 4-way account tag: 'finance', 'series', or 'science'."""
    slot = str(data.get("slot") or "").strip().lower()
    if slot == "finance_midday" or str(data.get("yt_account") or "").strip().lower() == "finance":
        return "finance"
    if is_series or slot == "night_series" or str(data.get("yt_account") or "").strip().lower() == "series":
        return "series"
    return "science"


def _strict_yt_token_for_account(yt_account: str) -> tuple[str, str]:
    """Strict 4-way YT refresh token lookup (ZERO cross-channel fallback).

    Returns (refresh_token, expected_channel_id). Raises RuntimeError if missing.
    """
    if yt_account == "finance":
        rtok = os.environ.get("FINANCE_YT_REFRESH_TOKEN", "").strip()
        if not rtok:
            raise RuntimeError("manual_only: FINANCE_YT_REFRESH_TOKEN not configured")
        ch_id = os.environ.get("FINANCE_YT_CHANNEL_ID", "").strip()
        return rtok, ch_id
    if yt_account == "series":
        rtok = os.environ.get("SERIES_YT_REFRESH_TOKEN", "").strip()
        if not rtok:
            raise RuntimeError("manual_only: SERIES_YT_REFRESH_TOKEN not configured")
        ch_id = os.environ.get("SERIES_YT_CHANNEL_ID", "").strip()
        return rtok, ch_id
    rtok = os.environ.get("YT_REFRESH_TOKEN", "").strip()
    if not rtok:
        raise RuntimeError("Missing env var: YT_REFRESH_TOKEN")
    return rtok, ""


def _series_meta_configured() -> bool:
    return all(
        os.environ.get(k, "").strip()
        for k in ("SERIES_IG_USER_ID", "SERIES_META_PAGE_ID", "SERIES_META_ACCESS_TOKEN")
    )


def _exchange_yt_access_token(refresh_token: str) -> str:
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": _env("YT_CLIENT_ID"),
            "client_secret": _env("YT_CLIENT_SECRET"),
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if not r.ok:
        raise RuntimeError(f"YT OAuth {r.status_code}: {r.text}")
    tok = r.json().get("access_token")
    if not tok:
        raise RuntimeError(f"YT OAuth missing token: {r.text}")
    return tok


def publish_youtube(mp4_path: Path, data: dict, lang: str = "", dry_run: bool = False, is_series: bool = False) -> tuple[str, str]:
    yt_account = _resolve_yt_account(data, is_series=is_series)
    data["yt_account"] = yt_account

    publish_at_utc = None
    if yt_account == "finance":
        try:
            from tools import peak_scheduler
            pw = peak_scheduler.resolve_peak_publish_window("finance")
            if pw.get("use_yt_publish_at"):
                publish_at_utc = pw.get("target_publish_utc")
            data["peak_window_ist"] = pw.get("target_publish_ist")
            data["peak_source"] = pw.get("peak_source")
        except Exception as exc:
            print(f"[YouTube] peak_scheduler fallback for finance: {exc}")

    payload = _build_yt_payload(
        data,
        lang,
        is_series=(is_series or yt_account == "series"),
        include_paid_promo=True,
        publish_at_utc=publish_at_utc,
    )
    if dry_run:
        print(f"[DryRun:YouTube] Would upload {mp4_path.name} -> account={yt_account} title='{payload['snippet']['title']}' status={payload['status']}")
        return "dryrun_yt_id", "https://youtube.com/shorts/dryrun_yt_id"

    rtok, expected_ch_id = _strict_yt_token_for_account(yt_account)
    tok = _exchange_yt_access_token(rtok)

    # Pre-upload Channel-ID safety lock for dedicated accounts
    if expected_ch_id:
        if not check_yt_channel_id_lock(tok, expected_ch_id):
            raise RuntimeError(f"Channel ID lock mismatch: expected={expected_ch_id}")

    # Ambiguous retry guard: before re-uploading a missing yt_video_id, check recent 15 uploads via playlistItems.list
    has_other_live = bool(data.get("ig_media_id") or data.get("fb_video_id") or data.get("fb_reel_id"))
    if not data.get("yt_video_id") and (has_other_live or data.get("yt_upload_attempted_at")):
        existing_vid, lookup_err = find_existing_yt_video_by_title(tok, payload["snippet"]["title"])
        if existing_vid:
            data["yt_retry_state"] = "backfilled_existing_yt_id"
            print(f"[YouTube] backfilled_existing_yt_id={existing_vid}")
            return existing_vid, f"https://youtube.com/shorts/{existing_vid}"
        if lookup_err:
            data["yt_retry_state"] = "partial_publish_needs_check"
            raise RuntimeError(f"partial_publish_needs_check: {lookup_err}")

    data["yt_upload_attempted_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    size = mp4_path.stat().st_size

    def _init_upload(body: dict, parts: str) -> requests.Response:
        return requests.post(
            "https://www.googleapis.com/upload/youtube/v3/videos",
            params={"uploadType": "resumable", "part": parts},
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(size),
                "X-Upload-Content-Type": "video/mp4",
            },
            json=body,
            timeout=30,
        )

    init = _init_upload(payload, "snippet,status,paidProductPlacementDetails")
    if not init.ok and ("paidProductPlacementDetails" in init.text or init.status_code == 400):
        print(f"[YouTube] paidProductPlacementDetails rejected ({init.status_code}); retrying without field.")
        payload_fb = _build_yt_payload(data, lang, is_series=is_series, include_paid_promo=False)
        init = _init_upload(payload_fb, "snippet,status")
    if not init.ok:
        raise RuntimeError(f"YT Init {init.status_code}: {init.text}")

    up_url = init.headers.get("Location")
    if not up_url:
        raise RuntimeError("YT missing Location header")

    with mp4_path.open("rb") as vf:
        up = requests.put(
            up_url,
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Length": str(size),
                "Content-Type": "video/mp4",
            },
            data=vf,
            timeout=240,
        )
    if not up.ok:
        raise RuntimeError(f"YT Upload {up.status_code}: {up.text}")

    vid = str(up.json().get("id") or "")
    if not vid:
        raise RuntimeError(f"YT missing id: {up.text}")

    # Thumbnail (only after uploadStatus == 'processed')
    cover_path = _resolve_cover_path(mp4_path, data)
    if cover_path and os.environ.get("YT_UPLOAD_THUMBNAIL", "1").strip() != "0":
        t_state = _try_set_yt_thumbnail(vid, cover_path, tok)
        data["_thumbnail_pending"] = (t_state == "deferred")

    # First-hour boost: post debate question comment (never fail upload on missing scope)
    debate_q = str(data.get("debate_question") or "").strip()
    if debate_q:
        posted = _post_yt_first_comment(vid, debate_q, tok)
        data["_first_comment_posted"] = posted

    # Slot playlist auto-assignment (science / finance / series env vars; never fail upload)
    assigned_pl = _assign_slot_playlist(vid, data, tok, is_series=is_series)
    if is_series and not assigned_pl:
        _assign_series_playlist(vid, data, tok)

    return vid, f"https://youtube.com/shorts/{vid}"


def publish_facebook_reel(mp4_path: Path, data: dict, lang: str = "", dry_run: bool = False, is_series: bool = False) -> str:
    cap = (data.get("fb_caption") or data.get("description") or data.get("title") or "").strip()[:2200]
    if dry_run:
        print(f"[DryRun:Facebook] Would upload {mp4_path.name} -> cap_len={len(cap)}")
        return "dryrun_fb_id"

    page_id = _env("META_PAGE_ID", lang, is_series=is_series)
    ptok = _fb_page_token(_env("META_ACCESS_TOKEN", lang, is_series=is_series), page_id)
    tmp_dst = Path(tempfile.gettempdir()) / f"meta_{mp4_path.stem}.mp4"
    meta_mp4 = _prep_meta_mp4(mp4_path, tmp_dst)
    size = meta_mp4.stat().st_size
    last_err = ""

    for attempt in (1, 2):
        init = requests.post(
            f"{GRAPH_BASE}/{page_id}/video_reels",
            params={"access_token": ptok},
            json={"upload_phase": "start"},
            timeout=30,
        )
        if not init.ok:
            last_err = f"FB Start {init.status_code}: {init.text}"
            time.sleep(5 * attempt)
            continue

        idata = init.json()
        vid = idata.get("video_id")
        if not vid:
            raise RuntimeError(f"FB missing video_id: {init.text}")
        up_url = idata.get("upload_url") or f"https://rupload.facebook.com/video-upload/{GRAPH_VER}/{vid}"

        with meta_mp4.open("rb") as vf:
            up = requests.post(
                up_url,
                headers={
                    "Authorization": f"OAuth {ptok}",
                    "offset": "0",
                    "file_size": str(size),
                    "Content-Type": "application/octet-stream",
                },
                data=vf,
                timeout=240,
            )
        if not up.ok:
            last_err = f"FB Upload {up.status_code} (size={size}): {up.text}"
            time.sleep(5 * attempt)
            continue

        fin = requests.post(
            f"{GRAPH_BASE}/{page_id}/video_reels",
            params={"access_token": ptok},
            json={
                "upload_phase": "finish",
                "video_id": vid,
                "video_state": "PUBLISHED",
                "description": cap,
            },
            timeout=30,
        )
        if not fin.ok:
            raise RuntimeError(f"FB Finish {fin.status_code}: {fin.text}")
        return str(vid)

    raise RuntimeError(last_err)


def _normalize_ig_trial_strategy(raw: str) -> str:
    val = (raw or "AUTO").strip().upper()
    if val in {"AUTO", "SS_PERFORMANCE"}:
        return "SS_PERFORMANCE"
    return "MANUAL"


def _build_ig_container_params(
    data: dict,
    caption: str,
    token: str,
    cover_url: str = "",
    active_trial: bool = False,
    trial_strategy: str = "MANUAL",
) -> dict:
    """Build Instagram Reels container payload (sets is_ai_generated=true when _ai_generated is truthy)."""
    params = {
        "media_type": "REELS",
        "upload_type": "resumable",
        "caption": caption,
        "access_token": token,
    }
    if cover_url:
        params["cover_url"] = cover_url
    else:
        params["thumb_offset"] = "500"
    if data.get("_ai_generated"):
        params["is_ai_generated"] = True
    if active_trial:
        params["trial_params"] = json.dumps({"graduation_strategy": trial_strategy})
    else:
        params["share_to_feed"] = "true"
    return params


def publish_instagram_reel(
    mp4_path: Path,
    data: dict,
    lang: str = "",
    use_trial: bool | None = None,
    dry_run: bool = False,
    is_series: bool = False,
) -> str:
    raw_cap = (data.get("ig_caption") or data.get("description") or data.get("title") or "").strip()[:2200]
    trial_enabled = (
        use_trial
        if use_trial is not None
        else (os.environ.get("IG_USE_TRIAL_REELS", "false").strip().lower() in {"1", "true", "yes"})
    )
    trial_strategy = _normalize_ig_trial_strategy(os.environ.get("IG_TRIAL_STRATEGY", "AUTO"))

    if dry_run:
        print(
            f"[DryRun:Instagram] Would upload {mp4_path.name} -> trial={trial_enabled} "
            f"(strategy={trial_strategy}), cap_len={len(raw_cap)}"
        )
        return "dryrun_ig_id"

    tok = _env("META_ACCESS_TOKEN", lang, is_series=is_series)
    ig_id = _env("IG_USER_ID", lang, is_series=is_series)

    tmp_dst = Path(tempfile.gettempdir()) / f"meta_{mp4_path.stem}.mp4"
    meta_mp4 = _prep_meta_mp4(mp4_path, tmp_dst)
    vbytes = meta_mp4.read_bytes()
    size = len(vbytes)

    cover_url = (data.get("cover_url") or "").strip()
    if not cover_url and os.environ.get("COVER_BASE_URL"):
        cover_path = _resolve_cover_path(mp4_path, data)
        if cover_path:
            cover_url = f"{os.environ['COVER_BASE_URL'].rstrip('/')}/{cover_path.name}"

    cid = ""
    last_err = ""
    active_trial = trial_enabled

    for attempt in range(1, 4):
        cap = raw_cap if attempt == 1 else re.sub(r"[^\w\s.,!?#:;()\-/\n]", "", raw_cap)[:1000]
        params = _build_ig_container_params(
            data,
            caption=cap,
            token=tok,
            cover_url=cover_url,
            active_trial=active_trial,
            trial_strategy=trial_strategy,
        )

        init = requests.post(f"{GRAPH_BASE}/{ig_id}/media", params=params, timeout=30)
        if not init.ok:
            last_err = f"IG Init {init.status_code}: {init.text}"
            if active_trial:
                print(f"[IG] Trial Reels rejected ({init.status_code}); falling back to regular Reel...")
                active_trial = False
                continue
            if attempt < 3:
                time.sleep(6 * attempt)
            continue

        idata = init.json()
        cid = str(idata.get("id") or "")
        up_url = idata.get("uri")
        if not cid or not up_url:
            raise RuntimeError(f"IG missing id/uri: {init.text}")

        up = requests.post(
            up_url,
            headers={
                "Authorization": f"OAuth {tok}",
                "offset": "0",
                "file_size": str(size),
                "Content-Type": "application/octet-stream",
            },
            data=vbytes,
            timeout=240,
        )
        if up.ok:
            last_err = ""
            break
        last_err = f"IG Binary Upload {up.status_code} (size={size}): {up.text}"
        if attempt < 3:
            time.sleep(6 * attempt)

    if last_err:
        raise RuntimeError(last_err)

    status = ""
    last_detail = ""
    poll_fields = "status_code,status"
    for poll_idx in range(36):
        try:
            st = requests.get(
                f"{GRAPH_BASE}/{cid}",
                params={"fields": poll_fields, "access_token": tok},
                timeout=20,
            )
        except Exception as exc:
            last_detail = f"poll_exc={exc}"
            print(f"[IG] Status poll {poll_idx + 1}/36 error: {last_detail}")
            if poll_idx < 35:
                time.sleep(5)
            continue

        if st.ok:
            try:
                sdata = st.json()
            except ValueError:
                last_detail = f"non_json_200={st.text[:220]}"
                print(f"[IG] Status poll {poll_idx + 1}/36 warning: {last_detail}")
            else:
                status = (sdata.get("status_code") or "").upper()
                last_detail = str(sdata)[:220]
                if status == "FINISHED":
                    break
                if status in {"ERROR", "EXPIRED"}:
                    raise RuntimeError(f"IG Processing Failed: {sdata}")
        else:
            detail = f"HTTP {st.status_code}: {st.text[:220]}"
            if detail != last_detail or poll_idx == 0:
                print(f"[IG] Status poll {poll_idx + 1}/36 error: {detail}")
            last_detail = detail
            if (
                st.status_code == 400
                and poll_fields != "status_code"
                and "status" in st.text.lower()
                and "field" in st.text.lower()
            ):
                poll_fields = "status_code"
                print("[IG] Retrying status poll with fields=status_code only.")
                continue
            if st.status_code in {401, 403}:
                raise RuntimeError(f"IG Status Auth Failed: {detail}")
            try:
                err_code = (st.json().get("error") or {}).get("code")
            except ValueError:
                err_code = None
            if err_code in {190, 200}:
                raise RuntimeError(f"IG Status OAuth Failed (code={err_code}): {detail}")
        if poll_idx < 35:
            time.sleep(5)

    if status != "FINISHED":
        raise RuntimeError(
            f"IG timeout status={status or 'UNKNOWN'} detail={last_detail or 'none'}"
        )

    pub = requests.post(
        f"{GRAPH_BASE}/{ig_id}/media_publish",
        params={"creation_id": cid, "access_token": tok},
        timeout=30,
    )
    if not pub.ok:
        raise RuntimeError(f"IG Publish {pub.status_code}: {pub.text}")
    return str(pub.json().get("id") or cid)


def _tg(text: str):
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if tok and cid:
        try:
            requests.post(
                f"https://api.telegram.org/bot{tok}/sendMessage",
                data={"chat_id": cid, "text": text, "disable_web_page_preview": "true"},
                timeout=20,
            )
        except Exception as exc:
            print(f"[TG] Warning: {exc}")


def format_compact_publish_receipt(
    slot: str,
    item_id: str,
    data: dict,
    errs: list[str] | None = None,
) -> str:
    """Format an ultra-compact ID-only Telegram publish receipt."""
    err_map: dict[str, str] = {}
    for e in (errs or []):
        low = str(e).lower()
        if low.startswith("youtube:"):
            err_map["YT"] = str(e).split(":", 1)[1].strip()[:60]
        elif low.startswith("instagram:"):
            err_map["IG"] = str(e).split(":", 1)[1].strip()[:60]
        elif low.startswith("facebook:"):
            err_map["FB"] = str(e).split(":", 1)[1].strip()[:60]

    yt_id = str(data.get("yt_video_id") or "").strip()
    ig_id = str(data.get("ig_media_id") or "").strip()
    fb_id = str(data.get("fb_video_id") or data.get("fb_reel_id") or "").strip()

    def _line(tag: str, val: str) -> str:
        if val:
            return f"{tag}: {val}"
        if tag in err_map:
            return f"{tag}: FAIL ({err_map[tag]})"
        return f"{tag}: FAIL (unknown)"

    has_fail = not (yt_id and ig_id and fb_id)
    icon = "⚠️" if has_fail else "✅"
    return "\n".join([
        f"{icon} {slot} | {item_id}",
        _line("YT", yt_id),
        _line("IG", ig_id),
        _line("FB", fb_id),
    ])


def _publish_one(
    meta_path: Path,
    mp4_path: Path,
    label: str,
    day: int,
    lang: str,
    force: bool,
    ig_trial_only: bool = False,
    dry_run: bool = False,
    out_dir: Path | None = None,
    compact_receipt: bool = False,
):
    data = read_json(meta_path)
    is_series = str(data.get("slot") or "").startswith("night_series") or meta_path.name.startswith("series_")
    scope = _account_scope_key(lang=lang, is_series=is_series)
    target_out = out_dir or meta_path.parent

    def _save():
        if not dry_run:
            write_json(meta_path, data)

    if ig_trial_only:
        hook_b_mp4 = target_out / f"{meta_path.stem}_hookB.mp4"
        src_mp4 = hook_b_mp4 if hook_b_mp4.exists() else mp4_path
        alt_data = dict(data)
        hb_narr = (data.get("hook_b") or {}).get("narration") or data.get("alt_hook_narration")
        if hb_narr:
            alt_data["ig_caption"] = f"{hb_narr}\n\n{data.get('ig_caption', '')}"[:2200]
        iid = publish_instagram_reel(src_mp4, alt_data, lang=lang, use_trial=True, dry_run=dry_run, is_series=is_series)
        if not dry_run:
            data["ig_trial_media_id"] = iid
            _save()
        msg = f"🧪 {label} Hook B published as IG Trial Reel: {iid}"
        if not dry_run:
            _tg(msg)
        print(msg)
        return

    if data.get("_published") is True and not force:
        print(f"[Skip] {label} already marked _published=True")
        return

    # Rolling 24h YT cap guard (channel-scoped; ignores IG-only ab tests).
    need_yt = not (data.get("yt_video_id") and not force)
    if need_yt:
        cap_res = check_rolling_24h_yt_cap(out_dir=target_out, account_scope=scope)
        if not cap_res["allowed"]:
            if cap_res["status"] == "defer":
                data["waiting_for_quota"] = True
                if not data.get("quota_notified"):
                    msg = (
                        f"⏳ {label} deferred (rolling 24h YT cap: {cap_res['count']}/{YT_DAILY_CAP}, "
                        f"oldest upload is {cap_res['oldest_age_hours']}h old >= 22h). "
                        f"Will auto-retry on next poll once it crosses 24h."
                    )
                    if not dry_run:
                        _tg(msg)
                        data["quota_notified"] = True
                    print(msg)
                _save()
                return
            else:
                msg = (
                    f"🛑 {label} HARD-BLOCKED by rolling 24h YT cap ({cap_res['count']}/{YT_DAILY_CAP}, "
                    f"oldest upload is {cap_res['oldest_age_hours']}h old < 22h — manual burst guard). No retry."
                )
                data["waiting_for_quota"] = False
                data["quota_blocked"] = True
                _save()
                if not dry_run:
                    _tg(msg)
                print(msg)
                return

    if not dry_run:
        if not is_series and day > 0:
            _ensure_mp4(meta_path, mp4_path, day, lang)
        elif not mp4_path.exists():
            raise FileNotFoundError(f"Missing video for {label}: {mp4_path}")
        data = read_json(meta_path)

    title = data.get("yt_title") or data.get("title") or label
    done, skipped, errs = [], [], []
    yt_account = _resolve_yt_account(data, is_series=is_series)
    data["yt_account"] = yt_account
    data["_yt_account_scope"] = scope

    if yt_account == "finance":
        data["platform_mode"] = "yt_only"
        meta_skipped_reason = "skipped_yt_only"
    elif yt_account == "series" and not _series_meta_configured():
        data["platform_mode"] = "yt_only"
        meta_skipped_reason = "skipped_yt_only"
    else:
        data["platform_mode"] = data.get("platform_mode") or "multi_platform"
        meta_skipped_reason = ""

    # Per-platform idempotency: save each platform ID immediately upon success!
    if data.get("yt_video_id") and not force:
        url = data.get("yt_url") or f"https://youtube.com/shorts/{data['yt_video_id']}"
        skipped.append(f"• YouTube Shorts (already live): {url}")
    else:
        try:
            yid, url = publish_youtube(mp4_path, data, lang=lang, dry_run=dry_run, is_series=is_series)
            if not dry_run:
                data["yt_video_id"], data["yt_url"] = yid, url
                data["waiting_for_quota"] = False
                data.pop("quota_blocked", None)
                if not data.get("_published_at"):
                    data["_published_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                data["publish_state"] = compute_publish_state(data)
                _save()
            done.append(f"• YouTube Shorts: {url}")
            if data.get("_first_comment_posted"):
                done.append("  ↳ First debate comment posted! Please pin it manually in YouTube Studio.")
        except Exception as exc:
            errs.append(f"YouTube: {exc}")

    fb_existing = data.get("fb_video_id") or data.get("fb_reel_id")
    if meta_skipped_reason:
        skipped.append(f"• Facebook Reel ({meta_skipped_reason})")
    elif fb_existing and not force:
        skipped.append(f"• Facebook Reel (already live): {fb_existing}")
    else:
        try:
            fid = publish_facebook_reel(mp4_path, data, lang=lang, dry_run=dry_run, is_series=is_series)
            if not dry_run:
                data["fb_reel_id"] = fid
                data["fb_video_id"] = fid
                data["publish_state"] = compute_publish_state(data)
                _save()
            done.append(f"• Facebook Reel ID: {fid}")
        except Exception as exc:
            errs.append(f"Facebook: {exc}")

    if not dry_run and not meta_skipped_reason:
        time.sleep(3)

    if meta_skipped_reason:
        skipped.append(f"• Instagram Reel ({meta_skipped_reason})")
    elif data.get("ig_media_id") and not force:
        skipped.append(f"• Instagram Reel (already live): {data['ig_media_id']}")
    else:
        try:
            iid = publish_instagram_reel(mp4_path, data, lang=lang, dry_run=dry_run, is_series=is_series)
            if not dry_run:
                data["ig_media_id"] = iid
                data["publish_state"] = compute_publish_state(data)
                _save()
            done.append(f"• Instagram Reel ID: {iid}")
        except Exception as exc:
            errs.append(f"Instagram: {exc}")

    if not dry_run:
        data["publish_state"] = compute_publish_state(data)
        all_live = data["publish_state"] in {"complete", "yt_only_complete"}
        if all_live:
            data["_published"] = True
            if not data.get("_published_at"):
                data["_published_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            _save()
            # Merge _pending_continuity into series_state.json ONLY on confirmed publish.
            if is_series and data.get("_pending_continuity"):
                try:
                    import series_manager
                    series_manager.commit_episode_continuity(data)
                    data.pop("_pending_continuity", None)
                    _save()
                    done.append("• Series continuity committed to series_state.json")
                except Exception as exc:
                    errs.append(f"Continuity commit warning: {exc}")

    if not done and not skipped:
        msg = f"❌ {label} failed on all platforms:\n" + "\n".join(errs)
        if not dry_run:
            use_compact = compact_receipt or os.environ.get("COMPACT_TG_RECEIPT", "").strip().lower() in {"1", "true", "yes"}
            if use_compact:
                slot_name = str(data.get("slot") or ("night_series" if is_series else "science_morning"))
                _tg(format_compact_publish_receipt(slot_name, meta_path.stem, data, errs=errs))
            else:
                _tg(msg)
        raise RuntimeError(msg)

    use_compact = compact_receipt or os.environ.get("COMPACT_TG_RECEIPT", "").strip().lower() in {"1", "true", "yes"}
    if use_compact:
        slot_name = str(data.get("slot") or ("night_series" if is_series else "science_morning"))
        report = format_compact_publish_receipt(slot_name, meta_path.stem, data, errs=errs)
    else:
        lines = [f"✅ {label} Published ({title})", *done, *skipped]
        if errs:
            lines.extend(["\n⚠️ Partial warnings:", *errs])
        report = "\n".join(lines)
    if not dry_run:
        _tg(report)
    print(report)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--day", type=int, default=0)
    p.add_argument("--lang", type=str, default="")
    p.add_argument("--meta", type=str, default="", help="Explicit metadata JSON path (sci_day* / series_*)")
    p.add_argument("--slot", type=str, default="")
    p.add_argument("--force", action="store_true")
    p.add_argument("--ig-trial", action="store_true", help="Publish Hook B / cut to Instagram Trial Reels only")
    p.add_argument("--dry-run", action="store_true", help="Validate payloads & idempotency without uploading")
    args = p.parse_args()

    targets = []
    if args.meta:
        mp = Path(args.meta)
        data = read_json(mp)
        lang = (args.lang or str(data.get("lang") or "en")).strip().lower()
        day_n = int(data.get("day") or data.get("episode") or 0)
        targets.append((mp, mp.with_suffix(".mp4"), mp.stem, lang, day_n))
    elif args.day > 0:
        if args.lang:
            lang = args.lang.strip().lower()
            sci_cand = OUT_DIR / f"sci_day{args.day}_{lang}.json"
            leg_cand = OUT_DIR / f"day{args.day}_{lang}.json"
            mp = sci_cand if sci_cand.exists() else leg_cand
            targets.append((mp, mp.with_suffix(".mp4"), f"Day {args.day} [{lang.upper()}]", lang, args.day))
        else:
            variants = sorted(list(OUT_DIR.glob(f"sci_day{args.day}_*.json")) + list(OUT_DIR.glob(f"day{args.day}_*.json")))
            if variants:
                for mp in variants:
                    lang = mp.stem.rsplit("_", 1)[1]
                    targets.append((mp, mp.with_suffix(".mp4"), f"Day {args.day} [{lang.upper()}]", lang, args.day))
            else:
                targets.append((OUT_DIR / f"day{args.day}.json", OUT_DIR / f"day{args.day}.mp4", f"Day {args.day}", "", args.day))
    else:
        raise ValueError("Provide --meta <path> or --day <N>.")

    for idx, (meta_path, mp4_path, label, lang, day_n) in enumerate(targets):
        if not meta_path.exists():
            raise FileNotFoundError(f"Missing {meta_path}")
        if idx > 0 and not args.dry_run:
            time.sleep(5)
        _publish_one(
            meta_path, mp4_path, label, day_n, lang, args.force,
            ig_trial_only=args.ig_trial, dry_run=args.dry_run,
        )


if __name__ == "__main__":
    main()

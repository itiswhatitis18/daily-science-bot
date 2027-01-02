from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import time
from collections import defaultdict
from pathlib import Path
import requests

from mrbot_utils import (
    GEMINI_MODELS,
    call_gemini_generate,
    extract_platform_ids,
    iter_all_item_jsons,
    read_json,
)

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
ANALYTICS_PATH = OUT_DIR / "analytics.json"
STRATEGY_PATH = OUT_DIR / "strategy_profile.json"
GRAPH_VERSION = os.environ.get("META_GRAPH_VER", "v22.0").strip() or "v22.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"
MATURATION_48H_DAYS = 2.0
MATURATION_DAYS = 7.0

STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "your", "have", "what",
    "when", "where", "which", "who", "why", "how", "into", "about", "shorts",
    "science", "facts", "history", "didyouknow", "viral", "trending"
}


def _count_units(text: str, lang_code: str) -> int:
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean:
        return 0
    if lang_code in {"ja", "zh"}:
        cjk_chars = len(re.findall(r"[\u3040-\u30FF\u4E00-\u9FFF]", clean))
        latin_words = len(re.findall(r"[A-Za-z0-9]+", clean))
        return max(1, round(cjk_chars / 2.4) + latin_words)
    return len(clean.split(" "))


def _runtime_bucket(d: dict, lang_code: str) -> str:
    actual = float(d.get("actual_duration_sec") or d.get("est_runtime_sec") or 0)
    if actual <= 0:
        units = sum(_count_units(b.get("narration", ""), lang_code) for b in (d.get("beats") or []))
        actual = units / 2.65
    if actual <= 27.0:
        return "18-26s"
    if actual <= 39.0:
        return "28-38s"
    return "39s+"


def _parse_iso_utc(ts: str) -> datetime.datetime | None:
    if not ts:
        return None
    try:
        clean = str(ts).strip().replace("Z", "+00:00")
        clean = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", clean)
        dt = datetime.datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def _video_age_days(day_data: dict, now_utc: datetime.datetime) -> float:
    pub_dt = _parse_iso_utc(str(day_data.get("_published_at") or day_data.get("published_at") or ""))
    if pub_dt is None:
        gen_date = str(day_data.get("_generated_date") or "").strip()
        if gen_date:
            pub_dt = _parse_iso_utc(f"{gen_date}T03:30:00+00:00")
    if pub_dt is None:
        return 0.0
    return max(0.0, (now_utc - pub_dt).total_seconds() / 86400.0)


def _google_err_reason(resp: requests.Response) -> str:
    try:
        err = (resp.json().get("error") or {})
        reasons = [e.get("reason") for e in (err.get("errors") or []) if e.get("reason")]
        msg = err.get("message", "")
        if reasons:
            return f"{reasons[0]}: {msg[:60]}"
        return msg[:80] or f"HTTP {resp.status_code}"
    except Exception:
        return f"HTTP {resp.status_code}"


def _deep_extract_ids(day_data: dict) -> dict[str, str]:
    found = {"yt": "", "ig": "", "fb": ""}
    yt_keys = ("yt_video_id", "youtube_video_id", "youtube_id", "yt_id")
    ig_keys = ("ig_media_id", "instagram_media_id", "instagram_id", "ig_id")
    fb_keys = ("fb_reel_id", "fb_video_id", "facebook_reel_id", "facebook_video_id", "facebook_id", "fb_id", "fb_post_id")

    def walk(obj, parent_key: str = ""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                if isinstance(v, (str, int)) and str(v).strip():
                    sv = str(v).strip()
                    if not found["yt"] and kl in yt_keys:
                        found["yt"] = sv
                    elif not found["ig"] and kl in ig_keys:
                        found["ig"] = sv
                    elif not found["fb"] and kl in fb_keys:
                        found["fb"] = sv
                    elif kl in ("id", "video_id") and "youtube" in parent_key:
                        found["yt"] = found["yt"] or sv
                    elif kl in ("id", "media_id") and ("insta" in parent_key or parent_key == "ig"):
                        found["ig"] = found["ig"] or sv
                    elif kl in ("id", "video_id", "reel_id") and ("face" in parent_key or parent_key == "fb"):
                        found["fb"] = found["fb"] or sv

                    if not found["yt"] and ("youtu.be/" in sv or "youtube.com/" in sv):
                        m = re.search(r"(?:shorts/|youtu\.be/|[?&]v=)([A-Za-z0-9_-]{8,15})", sv)
                        if m:
                            found["yt"] = m.group(1)
                elif isinstance(v, (dict, list)):
                    walk(v, kl)
        elif isinstance(obj, list):
            for item in obj:
                walk(item, parent_key)

    walk(day_data)
    return found


def _refresh_yt_token(diag: dict) -> str:
    cid = os.environ.get("YT_CLIENT_ID", "").strip()
    csec = os.environ.get("YT_CLIENT_SECRET", "").strip()
    rtok = os.environ.get("YT_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rtok):
        diag["yt"] = "Missing YT secrets"
        return ""
    try:
        r = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": cid,
                "client_secret": csec,
                "refresh_token": rtok,
                "grant_type": "refresh_token",
            },
            timeout=20,
        )
        if r.ok:
            return r.json().get("access_token", "")
        diag["yt"] = f"Token HTTP {r.status_code}"
    except Exception as e:
        diag["yt"] = f"Token error: {str(e)[:40]}"
    return ""


def _resolve_fb_page_token(meta_token: str, page_id: str) -> str:
    if not (meta_token and page_id):
        return meta_token
    try:
        r = requests.get(
            f"{GRAPH_BASE}/{page_id}",
            params={"fields": "access_token", "access_token": meta_token},
            timeout=15,
        )
        if r.ok:
            pt = (r.json().get("access_token") or "").strip()
            if pt:
                return pt
    except Exception:
        pass
    return meta_token


def _discover_recent_platform_posts(
    yt_token: str, meta_token: str, page_token: str, diag: dict
) -> tuple[list[dict], list[dict], list[dict]]:
    yt_posts, ig_posts, fb_posts = [], [], []
    seen_yt, seen_fb = set(), set()

    if yt_token:
        try:
            ch = requests.get(
                "https://www.googleapis.com/youtube/v3/channels",
                params={"part": "contentDetails,statistics", "mine": "true"},
                headers={"Authorization": f"Bearer {yt_token}"},
                timeout=20,
            )
            if ch.ok:
                items = ch.json().get("items") or []
                if not items:
                    diag["yt"] = "0 channels on token"
                else:
                    ch_stats = items[0].get("statistics") or {}
                    uploads_id = ((items[0].get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads", "")
                    if uploads_id:
                        pl = requests.get(
                            "https://www.googleapis.com/youtube/v3/playlistItems",
                            params={"part": "snippet,contentDetails", "playlistId": uploads_id, "maxResults": 50},
                            headers={"Authorization": f"Bearer {yt_token}"},
                            timeout=20,
                        )
                        if pl.ok:
                            for it in pl.json().get("items") or []:
                                snip = it.get("snippet") or {}
                                cd = it.get("contentDetails") or {}
                                vid = cd.get("videoId") or (snip.get("resourceId") or {}).get("videoId", "")
                                if vid and vid not in seen_yt:
                                    seen_yt.add(vid)
                                    yt_posts.append({
                                        "id": vid,
                                        "title": snip.get("title", ""),
                                        "description": snip.get("description", ""),
                                        "published_at": cd.get("videoPublishedAt") or snip.get("publishedAt", ""),
                                    })
                    diag["yt"] = f"{len(yt_posts)} vids (ch {ch_stats.get('viewCount', '?')}v)"
            else:
                diag["yt"] = f"channels: {_google_err_reason(ch)}"
        except Exception as e:
            diag["yt"] = f"Err: {str(e)[:45]}"

    ig_user_id = os.environ.get("IG_USER_ID", "").strip()
    if meta_token and ig_user_id:
        try:
            r = requests.get(
                f"{GRAPH_BASE}/{ig_user_id}/media",
                params={
                    "fields": "id,caption,media_product_type,timestamp,like_count,comments_count",
                    "limit": 50,
                    "access_token": meta_token,
                },
                timeout=20,
            )
            if r.ok:
                ig_posts = r.json().get("data") or []
                diag["ig"] = f"{len(ig_posts)} media"
            else:
                err_msg = ((r.json().get("error") or {}).get("message") or r.text)[:60]
                diag["ig"] = f"HTTP {r.status_code}: {err_msg}"
        except Exception as e:
            diag["ig"] = f"Err: {str(e)[:45]}"
    else:
        diag["ig"] = "Missing IG secrets"

    fb_page_id = os.environ.get("META_PAGE_ID", "").strip()
    if page_token and fb_page_id:
        for edge in ("video_reels", "videos"):
            try:
                fields = (
                    "id,description,created_time"
                    if edge == "video_reels"
                    else "id,title,description,created_time,views,likes.summary(true),comments.summary(true)"
                )
                r = requests.get(
                    f"{GRAPH_BASE}/{fb_page_id}/{edge}",
                    params={"fields": fields, "limit": 50, "access_token": page_token},
                    timeout=20,
                )
                if r.ok:
                    for item in r.json().get("data") or []:
                        fid = str(item.get("id") or "")
                        if fid and fid not in seen_fb:
                            seen_fb.add(fid)
                            fb_posts.append(item)
            except Exception:
                pass
        diag["fb"] = f"{len(fb_posts)} reels/vids"
    else:
        diag["fb"] = "Missing FB secrets"

    return yt_posts, ig_posts, fb_posts


def _tokenize(s: str) -> set[str]:
    clean = re.sub(r"#\S+", " ", (s or "").lower())
    words = re.findall(r"[a-z0-9\u0900-\u0D7F]{3,}", clean)
    return {w for w in words if w not in STOPWORDS}


def _match_posts_to_days(
    loaded_items: list[tuple[Path, int, str, dict[str, str], dict]],
    posts: list[dict],
    id_slot: str,
    text_keys: tuple[str, ...],
    ts_key: str,
) -> dict[int, dict]:
    matched_by_idx: dict[int, dict] = {}
    used_post_ids: set[str] = set()

    posts_by_id = {str(p.get("id")): p for p in posts if p.get("id")}
    for idx, (_, _, _, ids, _) in enumerate(loaded_items):
        existing_id = ids.get(id_slot, "")
        if existing_id and existing_id in posts_by_id:
            matched_by_idx[idx] = posts_by_id[existing_id]
            used_post_ids.add(existing_id)

    for idx, (_, _, _, ids, d) in enumerate(loaded_items):
        if idx in matched_by_idx or ids.get(id_slot):
            continue
        day_tokens = _tokenize(
            f"{d.get('yt_title', '')} {d.get('title', '')} {d.get('topic', '')} {d.get('angle', '')}"
        )
        if not day_tokens:
            continue

        best_post = None
        best_score = 0.0
        for post in posts:
            pid = str(post.get("id") or "")
            if not pid or pid in used_post_ids:
                continue
            post_tokens = _tokenize(" ".join(str(post.get(k) or "") for k in text_keys))
            if not post_tokens:
                continue
            overlap = len(day_tokens & post_tokens)
            ratio = overlap / max(1, min(len(day_tokens), len(post_tokens)))
            if overlap >= 2 and ratio >= 0.35 and ratio > best_score:
                best_score = ratio
                best_post = post

        if best_post:
            matched_by_idx[idx] = best_post
            used_post_ids.add(str(best_post["id"]))

    for idx, (_, _, _, ids, d) in enumerate(loaded_items):
        if idx in matched_by_idx or ids.get(id_slot):
            continue
        target_dt = _parse_iso_utc(str(d.get("_published_at") or ""))
        if target_dt is None and d.get("_generated_date"):
            target_dt = _parse_iso_utc(f"{d['_generated_date']}T03:30:00+00:00")
        if target_dt is None:
            continue

        best_post = None
        best_diff_sec = 14 * 3600.0
        for post in posts:
            pid = str(post.get("id") or "")
            if not pid or pid in used_post_ids:
                continue
            post_dt = _parse_iso_utc(str(post.get(ts_key) or ""))
            if post_dt is None:
                continue
            diff = abs((post_dt - target_dt).total_seconds())
            if diff < best_diff_sec:
                best_diff_sec = diff
                best_post = post

        if best_post:
            matched_by_idx[idx] = best_post
            used_post_ids.add(str(best_post["id"]))

    return matched_by_idx


def fetch_youtube_analytics(video_ids: list[str], yt_token: str, diag: dict) -> dict[str, dict]:
    """Query YouTube Analytics API v2 for true Shorts signals: engagedViews, averageViewDuration, averageViewPercentage, shares."""
    out: dict[str, dict] = {}
    if not video_ids or not yt_token:
        return out

    end_date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    start_date = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=180)).strftime("%Y-%m-%d")
    unique_ids = list(dict.fromkeys(video_ids))

    for i in range(0, len(unique_ids), 50):
        chunk = unique_ids[i:i + 50]
        try:
            r = requests.get(
                "https://youtubeanalytics.googleapis.com/v2/reports",
                params={
                    "ids": "channel==MINE",
                    "startDate": start_date,
                    "endDate": end_date,
                    "metrics": "views,engagedViews,averageViewDuration,averageViewPercentage,likes,comments,shares",
                    "dimensions": "video",
                    "filters": f"video=={','.join(chunk)}",
                },
                headers={"Authorization": f"Bearer {yt_token}"},
                timeout=20,
            )
            if not r.ok:
                reason = _google_err_reason(r)
                if r.status_code in (401, 403) or "insufficientpermissions" in reason.lower() or "insufficient" in reason.lower():
                    diag["yt_analytics"] = (
                        "insufficientPermissions — fix: re-auth YT_REFRESH_TOKEN with "
                        "https://www.googleapis.com/auth/yt-analytics.readonly (Data API v3 fallback active)"
                    )
                    print(f"[Analytics:YT] WARNING: {diag['yt_analytics']}")
                else:
                    diag["yt_analytics"] = f"HTTP {r.status_code}: {reason}"
                    print(f"[Analytics:YT] Error: {diag['yt_analytics']}")
                break

            body = r.json()
            headers = [h.get("name") for h in body.get("columnHeaders") or []]
            for row in body.get("rows") or []:
                rec = dict(zip(headers, row))
                vid = str(rec.get("video") or "")
                if not vid:
                    continue
                raw_v = int(rec.get("views", 0) or 0)
                eng_v = int(rec.get("engagedViews", 0) or 0)
                out[vid] = {
                    "analytics_views": raw_v,
                    "engaged_views": eng_v,
                    "avg_view_duration": round(float(rec.get("averageViewDuration", 0.0) or 0.0), 2),
                    "avg_view_percentage": round(float(rec.get("averageViewPercentage", 0.0) or 0.0), 2),
                    "shares": int(rec.get("shares", 0) or 0),
                    "engaged_ratio": round((eng_v / raw_v) * 100, 1) if raw_v > 0 else 0.0,
                }
            diag["yt_analytics"] = f"{len(out)}/{len(unique_ids)} vids (engagedViews+AVP)"
        except Exception as e:
            diag["yt_analytics"] = f"Err: {str(e)[:45]}"
            break

    return out


def fetch_youtube_stats(video_ids: list[str], yt_token: str, diag: dict) -> dict[str, dict]:
    results = {}
    if not video_ids:
        return results
    unique_ids = list(dict.fromkeys(video_ids))
    api_keys = [
        k for k in (
            os.environ.get("YOUTUBE_API_KEY", "").strip(),
            os.environ.get("YT_API_KEY", "").strip(),
            os.environ.get("GEMINI_API_KEY", "").strip(),
        )
        if k
    ]

    for i in range(0, len(unique_ids), 50):
        chunk = unique_ids[i:i + 50]
        ids_csv = ",".join(chunk)
        fetched = False

        if yt_token:
            try:
                r = requests.get(
                    "https://www.googleapis.com/youtube/v3/videos",
                    params={"part": "snippet,statistics", "id": ids_csv},
                    headers={"Authorization": f"Bearer {yt_token}"},
                    timeout=20,
                )
                if r.ok:
                    for item in r.json().get("items", []):
                        vid = item.get("id", "")
                        stats = item.get("statistics", {})
                        snip = item.get("snippet", {})
                        results[vid] = {
                            "views": int(stats.get("viewCount", 0) or 0),
                            "likes": int(stats.get("likeCount", 0) or 0),
                            "comments": int(stats.get("commentCount", 0) or 0),
                            "published_at": snip.get("publishedAt", ""),
                        }
                    fetched = True
                else:
                    diag["yt"] = f"videos.list: {_google_err_reason(r)}"
            except Exception as e:
                diag["yt"] = f"videos.list err: {str(e)[:45]}"

        if not fetched:
            for key in api_keys:
                try:
                    r = requests.get(
                        "https://www.googleapis.com/youtube/v3/videos",
                        params={"part": "snippet,statistics", "id": ids_csv, "key": key},
                        timeout=20,
                    )
                    if r.ok:
                        for item in r.json().get("items", []):
                            vid = item.get("id", "")
                            stats = item.get("statistics", {})
                            snip = item.get("snippet", {})
                            results[vid] = {
                                "views": int(stats.get("viewCount", 0) or 0),
                                "likes": int(stats.get("likeCount", 0) or 0),
                                "comments": int(stats.get("commentCount", 0) or 0),
                                "published_at": snip.get("publishedAt", ""),
                            }
                        diag["yt"] = f"{len(results)}/{len(unique_ids)} vids via API key"
                        fetched = True
                        break
                except Exception:
                    continue

    # Merge true YouTube Analytics v2 signals when OAuth scope allows
    yt_ana = fetch_youtube_analytics(unique_ids, yt_token, diag)
    for vid, extra in yt_ana.items():
        if vid in results:
            results[vid].update(extra)
        else:
            results[vid] = {
                "views": extra.get("analytics_views", 0),
                "likes": 0,
                "comments": 0,
                "published_at": "",
                **extra,
            }

    return results


def fetch_ig_stats(media_id: str, meta_token: str, diag: dict, cached_post: dict | None = None) -> dict | None:
    if not media_id or not meta_token:
        return None
    views = 0
    reach = 0
    shares = 0
    saved = 0
    avg_watch_ms = 0.0
    likes = int((cached_post or {}).get("like_count", 0) or 0)
    comments = int((cached_post or {}).get("comments_count", 0) or 0)
    published_at = str((cached_post or {}).get("timestamp") or "")

    try:
        r = requests.get(
            f"{GRAPH_BASE}/{media_id}",
            params={"fields": "like_count,comments_count,timestamp", "access_token": meta_token},
            timeout=20,
        )
        if r.ok:
            body = r.json()
            likes = int(body.get("like_count", likes) or 0)
            comments = int(body.get("comments_count", comments) or 0)
            published_at = str(body.get("timestamp") or published_at)
    except Exception:
        pass

    if not diag.get("_ig_insights_blocked"):
        # Batch request first for rich 2026 Reel insights, then individual fallback if needed
        metric_batches = [
            "views,reach,shares,saved,ig_reels_avg_watch_time",
            "views,reach,shares,saved",
            "plays,reach,shares,saved",
        ]
        batch_ok = False
        for mb in metric_batches:
            try:
                ins = requests.get(
                    f"{GRAPH_BASE}/{media_id}/insights",
                    params={"metric": mb, "access_token": meta_token},
                    timeout=20,
                )
                if ins.ok:
                    for m_item in ins.json().get("data", []):
                        m_name = m_item.get("name", "")
                        vals = m_item.get("values") or []
                        val = float(vals[0].get("value", 0) or 0) if vals else 0.0
                        if m_name in {"views", "plays"}:
                            views = max(views, int(val))
                        elif m_name == "reach":
                            reach = max(reach, int(val))
                        elif m_name == "shares":
                            shares = max(shares, int(val))
                        elif m_name == "saved":
                            saved = max(saved, int(val))
                        elif m_name == "ig_reels_avg_watch_time":
                            avg_watch_ms = max(avg_watch_ms, val)
                    batch_ok = True
                    break
                else:
                    err_obj = (ins.json().get("error") or {})
                    if err_obj.get("code") == 10:
                        diag["_ig_insights_blocked"] = "1"
                        diag["ig_err"] = "Missing instagram_manage_insights permission"
                        break
                    if not diag.get("ig_err"):
                        diag["ig_err"] = f"{mb[:18]}: {(err_obj.get('message') or ins.text)[:55]}"
            except Exception as e:
                if not diag.get("ig_err"):
                    diag["ig_err"] = str(e)[:55]

        if not batch_ok and not diag.get("_ig_insights_blocked"):
            for single in ("views", "reach", "shares", "saved"):
                try:
                    ins = requests.get(
                        f"{GRAPH_BASE}/{media_id}/insights",
                        params={"metric": single, "access_token": meta_token},
                        timeout=15,
                    )
                    if ins.ok:
                        for m_item in ins.json().get("data", []):
                            vals = m_item.get("values") or []
                            val = int(vals[0].get("value", 0) or 0) if vals else 0
                            if single == "views":
                                views = max(views, val)
                            elif single == "reach":
                                reach = max(reach, val)
                            elif single == "shares":
                                shares = max(shares, val)
                            elif single == "saved":
                                saved = max(saved, val)
                except Exception:
                    continue

    denom = max(reach, views)
    sends_per_reach = round((shares / denom) * 100.0, 2) if denom > 0 else 0.0
    saves_per_reach = round((saved / denom) * 100.0, 2) if denom > 0 else 0.0
    tier = "breakout" if sends_per_reach >= 2.5 else ("solid" if sends_per_reach >= 1.0 else "baseline")

    return {
        "views": views,
        "reach": reach,
        "shares": shares,
        "saved": saved,
        "likes": likes,
        "comments": comments,
        "avg_watch_sec": round(avg_watch_ms / 1000.0, 2) if avg_watch_ms > 0 else 0.0,
        "sends_per_reach_pct": sends_per_reach,
        "saves_per_reach_pct": saves_per_reach,
        "share_tier": tier,
        "published_at": published_at,
    }


def fetch_fb_stats(reel_id: str, page_token: str, meta_token: str, diag: dict, cached_post: dict | None = None, post_id: str = "") -> dict | None:
    if not reel_id or not (page_token or meta_token):
        return None

    views = int((cached_post or {}).get("views", 0) or 0)
    likes = int((((cached_post or {}).get("likes") or {}).get("summary") or {}).get("total_count", 0) or 0)
    comments = int((((cached_post or {}).get("comments") or {}).get("summary") or {}).get("total_count", 0) or 0)
    shares = 0
    blue_plays = 0
    total_plays = 0
    replays = 0
    avg_watch_sec = 0.0
    published_at = str((cached_post or {}).get("created_time") or "")
    fb_probe_notes: list[str] = []

    tokens_to_try = list(dict.fromkeys([t for t in (page_token, meta_token) if t]))

    for tok in tokens_to_try:
        for fields in (
            "views,created_time,shares,likes.summary(true),comments.summary(true)",
            "views,created_time,likes.summary(true),comments.summary(true)",
        ):
            try:
                r = requests.get(f"{GRAPH_BASE}/{reel_id}", params={"fields": fields, "access_token": tok}, timeout=20)
                if r.ok:
                    body = r.json()
                    views = max(views, int(body.get("views", 0) or 0))
                    likes = max(likes, int(((body.get("likes") or {}).get("summary") or {}).get("total_count", 0) or 0))
                    comments = max(comments, int(((body.get("comments") or {}).get("summary") or {}).get("total_count", 0) or 0))
                    shares = max(shares, int(((body.get("shares") or {}).get("count")) or 0))
                    published_at = str(body.get("created_time") or published_at)
                    break
                else:
                    fb_probe_notes.append(f"node:{r.status_code}")
            except Exception as exc:
                fb_probe_notes.append(f"node_err:{str(exc)[:40]}")
                continue
        if views or likes or comments:
            break

    if not diag.get("_fb_insights_blocked"):
        # Endpoint 1: /{video_id}/video_insights
        vid_endpoint_keys: list[str] = []
        for tok in tokens_to_try:
            for metric_name in (
                "blue_reels_play_count",
                "fb_reels_total_plays",
                "total_video_views",
                "fb_reels_replay_count",
                "post_video_avg_time_watched",
            ):
                try:
                    ins = requests.get(
                        f"{GRAPH_BASE}/{reel_id}/video_insights",
                        params={"metric": metric_name, "access_token": tok},
                        timeout=20,
                    )
                    if ins.ok:
                        for m_item in ins.json().get("data", []):
                            vals = m_item.get("values") or []
                            if not vals:
                                continue
                            val = float(vals[0].get("value", 0) or 0)
                            if val > 0:
                                vid_endpoint_keys.append(f"{metric_name}={int(val)}")
                            if metric_name == "blue_reels_play_count":
                                blue_plays = max(blue_plays, int(val))
                            elif metric_name in ("fb_reels_total_plays", "total_video_views"):
                                total_plays = max(total_plays, int(val))
                            elif metric_name == "fb_reels_replay_count":
                                replays = max(replays, int(val))
                            elif metric_name == "post_video_avg_time_watched":
                                avg_watch_sec = max(avg_watch_sec, round(val / 1000.0, 2) if val > 100 else round(val, 2))
                    else:
                        err_obj = (ins.json().get("error") or {})
                        if err_obj.get("code") in (10, 200):
                            diag["_fb_insights_blocked"] = "1"
                            diag["fb_err"] = "Missing read_insights permission"
                            break
                        fb_probe_notes.append(f"vi/{metric_name}:{(err_obj.get('message') or ins.text)[:35]}")
                except Exception as exc:
                    fb_probe_notes.append(f"vi_err/{metric_name}:{str(exc)[:30]}")
                    continue
            if blue_plays > 0 or total_plays > 0 or diag.get("_fb_insights_blocked"):
                break
        if vid_endpoint_keys:
            diag["fb_video_insights_hit"] = ",".join(vid_endpoint_keys[:4])

        # Endpoint 2: /{post_id}/insights (probed separately when plays return 0)
        if max(views, blue_plays, total_plays) == 0 and not diag.get("_fb_insights_blocked"):
            target_post_id = (post_id or reel_id).strip()
            post_endpoint_keys: list[str] = []
            for tok in tokens_to_try:
                for p_metric in ("post_video_views", "post_media_view"):
                    try:
                        pins = requests.get(
                            f"{GRAPH_BASE}/{target_post_id}/insights",
                            params={"metric": p_metric, "access_token": tok},
                            timeout=20,
                        )
                        if pins.ok:
                            for m_item in pins.json().get("data", []):
                                vals = m_item.get("values") or []
                                if not vals:
                                    continue
                                val = int(float(vals[0].get("value", 0) or 0))
                                if val > 0:
                                    post_endpoint_keys.append(f"{p_metric}={val}")
                                total_plays = max(total_plays, val)
                        else:
                            err_obj = (pins.json().get("error") or {})
                            fb_probe_notes.append(f"pi/{p_metric}:{(err_obj.get('message') or pins.text)[:35]}")
                    except Exception as exc:
                        fb_probe_notes.append(f"pi_err/{p_metric}:{str(exc)[:30]}")
                        continue
                if total_plays > 0:
                    break
            if post_endpoint_keys:
                diag["fb_post_insights_hit"] = ",".join(post_endpoint_keys[:4])

    if fb_probe_notes and not diag.get("fb_err"):
        diag["fb_err"] = "; ".join(fb_probe_notes[:3])[:140]

    views = max(views, blue_plays, total_plays)
    return {
        "views": views,
        "blue_plays": blue_plays,
        "total_plays": total_plays,
        "replays": replays,
        "shares": shares,
        "likes": likes,
        "comments": comments,
        "avg_watch_sec": avg_watch_sec,
        "published_at": published_at,
    }


def compute_algo_score(yt_s: dict, ig_s: dict, fb_s: dict) -> float:
    """Weighted true-signal ranking score prioritizing engagedViews, completion, sends/reach, and shares."""
    yt_eng = int(yt_s.get("engaged_views") or 0)
    yt_avp = float(yt_s.get("avg_view_percentage") or 0.0)
    yt_shares = int(yt_s.get("shares") or 0)
    yt_views = int(yt_s.get("views") or 0)

    ig_spr = float(ig_s.get("sends_per_reach_pct") or 0.0)
    ig_saves_r = float(ig_s.get("saves_per_reach_pct") or 0.0)
    ig_shares = int(ig_s.get("shares") or 0)
    ig_views = int(ig_s.get("views") or 0)

    fb_blue = int(fb_s.get("blue_plays") or fb_s.get("views") or 0)
    fb_replays = int(fb_s.get("replays") or 0)
    fb_shares = int(fb_s.get("shares") or 0)

    likes = int(yt_s.get("likes") or 0) + int(ig_s.get("likes") or 0) + int(fb_s.get("likes") or 0)
    comments = int(yt_s.get("comments") or 0) + int(ig_s.get("comments") or 0) + int(fb_s.get("comments") or 0)

    score = (
        (yt_eng * 2.5 if yt_eng > 0 else yt_views * 0.8)
        + (yt_avp * 6.0 if yt_avp >= 70.0 else yt_avp * 2.0)
        + (yt_shares * 25.0)
        + (ig_spr * 180.0)
        + (ig_saves_r * 90.0)
        + (ig_shares * 25.0)
        + (ig_views * 0.8)
        + (fb_blue * 0.8)
        + (fb_replays * 12.0)
        + (fb_shares * 25.0)
        + (likes * 6.0)
        + (comments * 15.0)
    )
    return round(score, 2)


def _derive_cohort_weights(pool: list[dict]) -> dict:
    """Compute data-backed winner weights STRICTLY from the science cohort (excludes series_*)."""
    science_pool = [r for r in pool if str(r.get("cohort") or "science") != "series"]
    by_arch = defaultdict(list)
    by_bucket = defaultdict(list)
    by_cluster = defaultdict(list)
    by_lang = defaultdict(list)

    for rec in science_pool:
        by_arch[rec.get("hook_archetype") or "legacy"].append(rec)
        by_bucket[rec.get("runtime_bucket") or "28-38s"].append(rec)
        by_cluster[rec.get("topic_cluster") or "everyday_invention"].append(rec)
        by_lang[rec.get("lang") or "en"].append(rec)

    def _rank_group(groups: dict) -> list[dict]:
        ranked = []
        for k, items in groups.items():
            avg_sc = round(sum(float(x.get("algo_score", 0)) for x in items) / len(items), 1)
            avg_views = round(sum(int(x.get("total_views", 0)) for x in items) / len(items), 1)
            ranked.append({"key": k, "count": len(items), "avg_algo_score": avg_sc, "avg_views": avg_views})
        return sorted(ranked, key=lambda r: (r["avg_algo_score"], r["avg_views"]), reverse=True)

    arch_ranked = [{"archetype": r["key"], **{k: v for k, v in r.items() if k != "key"}} for r in _rank_group(by_arch) if r["key"] != "legacy"]
    bucket_ranked = _rank_group(by_bucket)
    cluster_ranked = [r["key"] for r in _rank_group(by_cluster)]

    winning_bucket = bucket_ranked[0]["key"] if bucket_ranked else "18-26s"
    opt_duration = {
        "winning_bucket": winning_bucket,
        "punchy_min_sec": 18,
        "punchy_max_sec": 26,
        "midday_min_sec": 20,
        "midday_max_sec": 28,
        "narrative_min_sec": 28,
        "narrative_max_sec": 38,
    }

    lang_perf = {}
    for lc, items in by_lang.items():
        sprs = [float((x.get("instagram") or {}).get("sends_per_reach_pct") or 0.0) for x in items]
        lang_perf[lc] = {
            "count": len(items),
            "avg_views": round(sum(int(x.get("total_views", 0)) for x in items) / len(items), 1),
            "avg_algo_score": round(sum(float(x.get("algo_score", 0)) for x in items) / len(items), 1),
            "best_sends_per_reach_pct": max(sprs) if sprs else 0.0,
        }

    return {
        "winning_hook_archetypes": arch_ranked,
        "optimal_duration_range": opt_duration,
        "winning_topic_clusters": cluster_ranked,
        "language_performance": lang_perf,
        "science_language_performance": lang_perf,
    }


def _call_strategy_llm(prompt: str) -> dict | None:
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()

    if gemini_key:
        try:
            text, model_used = call_gemini_generate(
                contents=prompt,
                response_mime_type="application/json",
                temperature=0.25,
                models=GEMINI_MODELS,
                max_attempts=1,
            )
            clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.IGNORECASE)
            print(f"[Strategy] Generated via Gemini ({model_used})")
            return json.loads(clean)
        except Exception as e:
            print(f"[Strategy] Gemini fallback reason: {str(e)[:180]}")

    if groq_key:
        for model_name in ("llama-3.3-70b-versatile", "llama-3.1-8b-instant"):
            try:
                r = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                    json={
                        "model": model_name,
                        "messages": [{"role": "user", "content": prompt}],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.25,
                    },
                    timeout=30,
                )
                if r.ok:
                    return json.loads(r.json()["choices"][0]["message"]["content"])
            except Exception as e:
                print(f"[Strategy] Groq/{model_name} warning: {str(e)[:180]}")

    return None


def _default_strategy(matured: list[dict], maturing: list[dict], rapid_signals: dict) -> dict:
    ranked = sorted(matured, key=lambda x: (x.get("algo_score", 0), x["total_views"], x["total_likes"]), reverse=True)
    pool = ranked if ranked else sorted(maturing, key=lambda x: (x.get("algo_score", 0), x["total_views"]), reverse=True)
    best = pool[0] if pool else None
    weights = _derive_cohort_weights(pool)

    return {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "matured_count": len(matured),
        "maturing_count": len(maturing),
        "best_video": {
            "day": best["day"] if best else None,
            "lang": best["lang"] if best else "en",
            "topic": best["topic"] if best else "N/A",
            "title": best["title"] if best else "Waiting for first cohort",
            "week1_views": best["total_views"] if best else 0,
            "week1_likes": best["total_likes"] if best else 0,
            "algo_score": best.get("algo_score", 0) if best else 0,
            "why_it_won": "Highest weighted retention + share + engagement signal across platforms." if best else "Collecting baseline data.",
        },
        "target_audience": {
            "primary_demographic": "Curious tech, science, pop-culture, and everyday-history enthusiasts aged 18–34",
            "core_interests": ["hidden history of everyday inventions", "applied physics & engineering", "everyday science surprises"],
            "curiosity_triggers": ["counterintuitive origin facts", "accidental discoveries", "shocking numbers"],
            "platform_fit": "High completion & rewatch loops on tight 18–38s vertical stories",
        },
        "script_upgrades": {
            "target_word_count": 72,
            "beat_count": 7,
            "hook_formula": "Rotate across 5 hook archetypes (never repeat POV: consecutively).",
            "storytelling_structure": "Hook -> Tension -> Real Mechanism -> Creator Takeaway -> Seamless Verbal Loop",
            "prompt_guidance": "Size dynamically: 18-26s shockers (48-68w) or 28-38s mysteries (70-95w) with specific-recipient share triggers.",
        },
        "video_quality_upgrades": {
            "tts_voice": "en-US-AndrewNeural",
            "tts_rate": "+4%",
            "music_volume": 0.13,
            "sfx_gain": 0.18,
            "words_per_caption": 2,
            "caption_font_size": 68,
            "zoom_speed": 0.0020,
            "prefer_stock_video_ratio": 0.85,
        },
        "sfx_gain": 0.18,
        "voice_rate_profile": {"base": "+4%", "hook": "+8%", "reveal": "+1%"},
        "winning_hook_archetypes": weights["winning_hook_archetypes"],
        "optimal_duration_range": weights["optimal_duration_range"],
        "winning_topic_clusters": weights["winning_topic_clusters"],
        "language_performance": weights["language_performance"],
        "rapid_48h_signals": rapid_signals,
        "matured_videos": ranked,
        "maturing_videos": maturing,
    }


def generate_upgraded_strategy(
    matured: list[dict],
    maturing: list[dict],
    rapid_signals: dict,
    provisional: bool = False,
    dry_run: bool = False,
) -> dict:
    pool = matured if matured else maturing
    base = _default_strategy(matured, maturing, rapid_signals)
    if not pool or dry_run:
        return base

    compact_cohort = [
        {
            "day": m["day"],
            "lang": m["lang"],
            "topic": m["topic"],
            "hook_archetype": m.get("hook_archetype", "legacy"),
            "runtime_bucket": m.get("runtime_bucket", "28-38s"),
            "age_days": m.get("age_days", 0),
            "word_count": m.get("word_count", 75),
            "algo_score": m.get("algo_score", 0),
            "views": m.get("total_views", 0),
            "likes": m.get("total_likes", 0),
            "youtube": m.get("youtube"),
            "instagram": m.get("instagram"),
            "facebook": m.get("facebook"),
        }
        for m in sorted(pool, key=lambda x: (x.get("algo_score", 0), x.get("total_views", 0)), reverse=True)
    ][:20]

    window_label = "48h rapid-signal" if provisional else "7-day-matured"
    prompt = f"""You are a Principal Short-Form Algorithm Researcher analyzing {window_label} videos across YouTube Shorts, Instagram Reels, and Facebook Reels.

COHORT DATA (ranked by true algorithm score: engagedViews, AVP, IG sends_per_reach, FB plays/shares):
{json.dumps(compact_cohort, indent=2, ensure_ascii=False)}

TASK:
1. Identify the #1 Best Video from this cohort and explain why it outperformed on retention/shares.
2. Define the Target Audience.
3. Tune script & rendering parameters within safe bounds:
   - "target_word_count": integer between 50 and 95 (18-38s sweet spot)
   - "beat_count": integer between 6 and 8
   - "tts_voice": "en-US-AndrewNeural" or "en-US-BrianNeural"
   - "tts_rate": between "+0%" and "+6%"
   - "music_volume": float between 0.11 and 0.17
   - "sfx_gain": float between 0.14 and 0.24
   - "words_per_caption": integer 2 or 3
   - "caption_font_size": integer between 64 and 72
   - "zoom_speed": float between 0.0014 and 0.0022
   - "prefer_stock_video_ratio": float between 0.70 and 0.90

Return ONLY valid JSON:
{{
  "best_video": {{"day": 1, "lang": "en", "topic": "...", "title": "...", "week1_views": 0, "week1_likes": 0, "why_it_won": "..."}},
  "target_audience": {{"primary_demographic": "...", "core_interests": ["..."], "curiosity_triggers": ["..."], "platform_fit": "..."}},
  "script_upgrades": {{"target_word_count": 72, "beat_count": 7, "hook_formula": "...", "storytelling_structure": "...", "prompt_guidance": "..."}},
  "video_quality_upgrades": {{"tts_voice": "en-US-AndrewNeural", "tts_rate": "+4%", "music_volume": 0.13, "sfx_gain": 0.18, "words_per_caption": 2, "caption_font_size": 68, "zoom_speed": 0.0020, "prefer_stock_video_ratio": 0.85}}
}}"""

    llm_out = _call_strategy_llm(prompt)
    if not llm_out:
        return base

    if isinstance(llm_out.get("best_video"), dict):
        base["best_video"].update(llm_out["best_video"])
    if isinstance(llm_out.get("target_audience"), dict):
        base["target_audience"].update(llm_out["target_audience"])
    if isinstance(llm_out.get("script_upgrades"), dict):
        base["script_upgrades"].update(llm_out["script_upgrades"])
        wc = int(base["script_upgrades"].get("target_word_count", 72) or 72)
        base["script_upgrades"]["target_word_count"] = max(48, min(95, wc))
        bc = int(base["script_upgrades"].get("beat_count", 7) or 7)
        base["script_upgrades"]["beat_count"] = max(6, min(8, bc))
    if isinstance(llm_out.get("video_quality_upgrades"), dict):
        vq = llm_out["video_quality_upgrades"]
        if vq.get("tts_voice") in {"en-US-AndrewNeural", "en-US-BrianNeural", "en-GB-RyanNeural"}:
            base["video_quality_upgrades"]["tts_voice"] = vq["tts_voice"]
        if isinstance(vq.get("tts_rate"), str) and re.match(r"^[+-]\d+%$", vq["tts_rate"]):
            base["video_quality_upgrades"]["tts_rate"] = vq["tts_rate"]
            base["voice_rate_profile"]["base"] = vq["tts_rate"]
        if isinstance(vq.get("music_volume"), (int, float)):
            base["video_quality_upgrades"]["music_volume"] = max(0.10, min(0.18, float(vq["music_volume"])))
        if isinstance(vq.get("sfx_gain"), (int, float)):
            sg = max(0.12, min(0.25, float(vq["sfx_gain"])))
            base["video_quality_upgrades"]["sfx_gain"] = sg
            base["sfx_gain"] = sg
        if isinstance(vq.get("words_per_caption"), int):
            base["video_quality_upgrades"]["words_per_caption"] = max(2, min(3, int(vq["words_per_caption"])))
        if isinstance(vq.get("caption_font_size"), int):
            base["video_quality_upgrades"]["caption_font_size"] = max(60, min(74, int(vq["caption_font_size"])))
        if isinstance(vq.get("zoom_speed"), (int, float)):
            base["video_quality_upgrades"]["zoom_speed"] = max(0.0012, min(0.0024, float(vq["zoom_speed"])))
        if isinstance(vq.get("prefer_stock_video_ratio"), (int, float)):
            base["video_quality_upgrades"]["prefer_stock_video_ratio"] = max(0.6, min(0.92, float(vq["prefer_stock_video_ratio"])))

    return base


def format_telegram_upgrade_report(strategy: dict, newly_matured_labels: list[str], rapid_labels: list[str], diag: dict) -> str:
    matured = strategy.get("matured_videos") or []
    maturing = strategy.get("maturing_videos") or []
    best = strategy.get("best_video") or {}
    su = strategy.get("script_upgrades") or {}
    rapid = strategy.get("rapid_48h_signals") or {}

    if newly_matured_labels:
        header_note = f"🆕 Newly reached 7d mark: {', '.join(newly_matured_labels)}"
    elif rapid_labels:
        header_note = f"⚡ 48h rapid-signal check: {', '.join(rapid_labels)}"
    else:
        header_note = "📋 Dual-Horizon Algorithm Scorecard (48h + 7d)"

    lines = [
        "📈 Performance & Algorithm Signal Report",
        header_note,
        f"Matured (≥7d): {len(matured)} | Maturing (<7d): {len(maturing)}",
        "",
    ]

    if best.get("day"):
        tag_label = "Best 7d Video" if matured else "Current Leader (Pre-7d)"
        lines.extend([
            f"🏆 {tag_label}: Day {best['day']} [{str(best.get('lang', 'en')).upper()}] — {best.get('title', best.get('topic', ''))}",
            f"   Score: {best.get('algo_score', 0)} | Views: {best.get('week1_views', 0):,} | Likes: {best.get('week1_likes', 0):,}",
            f"   Why: {best.get('why_it_won', '')[:160]}",
            "",
        ])

    if matured:
        lines.append("📊 Top Cohort (Algo Score / True Signals):")
        for m in matured[:6]:
            yt = m.get("youtube") or {}
            ig = m.get("instagram") or {}
            fb = m.get("facebook") or {}
            item_tag = m.get("item_label") or f"D{m['day']}[{m['lang'].upper()}]"
            if yt.get("avg_view_percentage") is not None:
                yt_str = f"YT {yt.get('engaged_views', yt.get('views', 0))}ev/{yt['avg_view_percentage']}%"
            else:
                yt_str = f"YT {yt.get('views', 0)}v"
            ig_spr = ig.get("sends_per_reach_pct", 0)
            ig_badge = "🔥" if ig_spr >= 2.5 else ("✅" if ig_spr >= 1.0 else "")
            ig_str = f"IG {ig.get('views', 0)}v/{ig_spr}%send{ig_badge}"
            fb_str = f"FB {fb.get('blue_plays', fb.get('views', 0))}p/{fb.get('shares', 0)}sh"
            lines.append(f"• {item_tag} ({m.get('hook_archetype', 'std')[:10]}): {yt_str} | {ig_str} | {fb_str}")
        lines.append("")

    if maturing:
        lines.append("⏳ Maturing (<7d):")
        for m in sorted(maturing, key=lambda x: float(x.get("age_days", 0)), reverse=True)[:10]:
            days_left = max(0.0, MATURATION_DAYS - float(m.get("age_days", 0)))
            item_tag = m.get("item_label") or f"D{m['day']}[{m['lang'].upper()}]"
            lines.append(f"• {item_tag} | {m.get('total_views', 0):,}v | {days_left:.1f}d to 7d")
        lines.append("")

    if rapid.get("early_winners") or rapid.get("early_flops"):
        lines.append(
            f"⚡ 48h Signals — Winners: {', '.join(rapid.get('early_winners', [])[:3]) or 'none'} | "
            f"Weak: {', '.join(rapid.get('early_flops', [])[:3]) or 'none'}"
        )

    diag_parts = [f"YT: {diag.get('yt', '?')}", f"IG: {diag.get('ig', '?')}", f"FB: {diag.get('fb', '?')}"]
    if diag.get("yt_analytics"):
        diag_parts.append(f"YTA: {diag['yt_analytics']}")
    if diag.get("ig_err"):
        diag_parts.append(f"IG_note: {diag['ig_err']}")
    if diag.get("fb_video_insights_hit"):
        diag_parts.append(f"FB_vi: {diag['fb_video_insights_hit']}")
    if diag.get("fb_post_insights_hit"):
        diag_parts.append(f"FB_pi: {diag['fb_post_insights_hit']}")
    if diag.get("fb_err"):
        diag_parts.append(f"FB_note: {diag['fb_err']}")

    lines.extend([
        f"⚙️ Target Formula (science): ~{su.get('target_word_count', 72)}w, {su.get('beat_count', 7)} beats | Bucket: {(strategy.get('optimal_duration_range') or {}).get('winning_bucket', '18-26s')}",
        f"🔌 Diagnostics: {' | '.join(diag_parts)}",
    ])
    return "\n".join(lines)[:3950]


def _send_telegram(text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"},
            timeout=20,
        )
    except Exception as e:
        print(f"[Analytics] Telegram send warning: {e}")


def run_week1_cycle(mode: str = "auto", dry_run: bool = False) -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    diag: dict[str, str] = {}

    if dry_run:
        yt_token = meta_token = page_token = ""
        yt_posts, ig_posts, fb_posts = [], [], []
        diag = {"yt": "dry-run", "ig": "dry-run", "fb": "dry-run"}
    else:
        meta_token = os.environ.get("META_ACCESS_TOKEN", "").strip()
        fb_page_id = os.environ.get("META_PAGE_ID", "").strip()
        page_token = _resolve_fb_page_token(meta_token, fb_page_id)
        yt_token = _refresh_yt_token(diag)
        yt_posts, ig_posts, fb_posts = _discover_recent_platform_posts(yt_token, meta_token, page_token, diag)
        try:
            check_token_health()
        except Exception as exc:
            print(f"[TokenHealth] Warning: {exc}")
        try:
            rec = backfill_missing_ids(OUT_DIR, yt_posts=yt_posts, ig_posts=ig_posts, fb_posts=fb_posts)
            if rec:
                print(f"[Metrics] Backfilled {rec} missing platform ID(s).")
        except Exception as exc:
            print(f"[Metrics] Backfill warning: {exc}")
        if meta_token and ig_posts:
            try:
                _ig_sample_id = str(ig_posts[0].get("id") or "")
                if _ig_sample_id:
                    _ig_iso = fetch_ig_metrics_isolated(_ig_sample_id, meta_token)
                    diag["ig_isolated"] = str(_ig_iso.get("reason") or "ok")
                    diag["ig_isolated_views"] = str(_ig_iso.get("views"))
            except Exception as exc:
                print(f"[Metrics] IG isolated probe warning: {exc}")
        try:
            _hist_dir = OUT_DIR / "metrics_history"
            _real_snaps = []
            if _hist_dir.exists():
                for _sp in sorted(_hist_dir.glob("*.json")):
                    try:
                        _sd = json.loads(_sp.read_text(encoding="utf-8"))
                        if isinstance(_sd, dict) and _sd.get("schema") == 2:
                            _real_snaps.append(_sd)
                    except Exception:
                        continue
            build_metrics_report_v2(_real_snaps)
        except Exception as exc:
            print(f"[Metrics] Report v2 warning: {exc}")

    ig_by_id = {str(x.get("id")): x for x in ig_posts if x.get("id")}
    fb_by_id = {str(x.get("id")): x for x in fb_posts if x.get("id")}

    loaded_items = []
    item_meta_by_path: dict[Path, dict] = {}
    for p, info in iter_all_item_jsons(OUT_DIR, include_legacy_shadowed=False):
        d = read_json(p)
        if not d:
            continue
        cohort = info["cohort"]
        lang_code = str(d.get("lang") or info["lang"] or "en").lower()
        sort_num = int(info.get("day") or info.get("episode") or 0)
        ids = _deep_extract_ids(d)
        item_meta_by_path[p] = {
            "cohort": cohort,
            "kind": info["kind"],
            "label": (
                f"S{d.get('season_number', '?')}E{info['episode']:02d}[{lang_code.upper()}]"
                if cohort == "series"
                else f"D{sort_num}[{lang_code.upper()}]"
            ),
            "post_id": str(d.get("fb_post_id") or "").strip(),
        }
        loaded_items.append((p, sort_num, lang_code, ids, d))

    loaded_items.sort(key=lambda item: (item_meta_by_path[item[0]]["cohort"] == "series", item[1], 0 if item[2] == "en" else 1))

    yt_matches = _match_posts_to_days(loaded_items, yt_posts, "yt", ("title", "description"), "published_at") if not dry_run else {}
    ig_matches = _match_posts_to_days(loaded_items, ig_posts, "ig", ("caption",), "timestamp") if not dry_run else {}
    fb_matches = _match_posts_to_days(loaded_items, fb_posts, "fb", ("title", "description"), "created_time") if not dry_run else {}

    yt_ids = []
    for idx, (p, day_num, lang_code, ids, d) in enumerate(loaded_items):
        dirty = False
        if not ids["yt"] and idx in yt_matches:
            ids["yt"] = str(yt_matches[idx]["id"])
            d["yt_video_id"] = ids["yt"]
            if not d.get("_published_at") and yt_matches[idx].get("published_at"):
                d["_published_at"] = yt_matches[idx]["published_at"]
            dirty = True
        if not ids["ig"] and idx in ig_matches:
            ids["ig"] = str(ig_matches[idx]["id"])
            d["ig_media_id"] = ids["ig"]
            if not d.get("_published_at") and ig_matches[idx].get("timestamp"):
                d["_published_at"] = ig_matches[idx]["timestamp"]
            dirty = True
        if not ids["fb"] and idx in fb_matches:
            ids["fb"] = str(fb_matches[idx]["id"])
            d["fb_reel_id"] = ids["fb"]
            if not d.get("_published_at") and fb_matches[idx].get("created_time"):
                d["_published_at"] = fb_matches[idx]["created_time"]
            dirty = True

        if dirty and not dry_run:
            p.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
        if ids["yt"]:
            yt_ids.append(ids["yt"])

    yt_map = fetch_youtube_stats(yt_ids, yt_token, diag) if not dry_run else {}

    raw_ages = [_video_age_days(d, now_utc) for _, _, _, _, d in loaded_items]
    for idx in range(1, len(loaded_items) - 1):
        prev_age, next_age = raw_ages[idx - 1], raw_ages[idx + 1]
        if prev_age > next_age and not (prev_age >= raw_ages[idx] >= next_age):
            raw_ages[idx] = round((prev_age + next_age) / 2.0, 2)

    matured_records = []
    maturing_records = []
    newly_matured_labels = []
    rapid_48h_labels = []
    early_winners = []
    early_flops = []

    for idx, (p, day_num, lang_code, ids, d) in enumerate(loaded_items):
        yt_id, ig_id, fb_id = ids["yt"], ids["ig"], ids["fb"]
        if not (yt_id or ig_id or fb_id or d.get("_published")):
            continue

        if dry_run:
            w1 = d.get("week1_stats") or {}
            live_yt = w1.get("youtube") or {}
            live_ig = w1.get("instagram") or {}
            live_fb = w1.get("facebook") or {}
        else:
            live_yt = yt_map.get(yt_id) if yt_id else None
            live_ig = fetch_ig_stats(ig_id, meta_token, diag, ig_by_id.get(ig_id) or ig_matches.get(idx)) if ig_id else None
            post_id = item_meta_by_path[p]["post_id"]
            live_fb = fetch_fb_stats(fb_id, page_token, meta_token, diag, fb_by_id.get(fb_id) or fb_matches.get(idx), post_id=post_id) if fb_id else None

        if not dry_run and not d.get("_published_at"):
            api_ts = (live_yt or {}).get("published_at") or (live_ig or {}).get("published_at") or (live_fb or {}).get("published_at")
            if api_ts:
                d["_published_at"] = api_ts
                p.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")

        age_days = round(raw_ages[idx], 2)
        yt_s = live_yt or {}
        ig_s = live_ig or {}
        fb_s = live_fb or {}
        words = sum(_count_units(b.get("narration", ""), lang_code) for b in d.get("beats", []))
        rt_bucket = _runtime_bucket(d, lang_code)
        hook_arch = d.get("hook_archetype") or "legacy"
        topic_cluster = d.get("topic_cluster") or "everyday_invention"

        if age_days >= MATURATION_DAYS:
            if not dry_run and not d.get("_week1_locked"):
                d["week1_stats"] = {
                    "locked_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "age_days": age_days,
                    "youtube": live_yt,
                    "instagram": live_ig,
                    "facebook": live_fb,
                }
                d["_week1_locked"] = True
                p.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
                newly_matured_labels.append(f"Day {day_num}[{lang_code.upper()}]")

            w1 = d.get("week1_stats") or {}
            yt_s = w1.get("youtube") or yt_s
            ig_s = w1.get("instagram") or ig_s
            fb_s = w1.get("facebook") or fb_s
            total_views = int(yt_s.get("views", 0)) + int(ig_s.get("views", 0)) + int(fb_s.get("views", 0))
            total_likes = int(yt_s.get("likes", 0)) + int(ig_s.get("likes", 0)) + int(fb_s.get("likes", 0))
            eng_pct = round((total_likes / total_views) * 100, 2) if total_views > 0 else 0.0
            algo_score = compute_algo_score(yt_s, ig_s, fb_s)

            matured_records.append({
                "cohort": item_meta_by_path[p]["cohort"],
                "item_label": item_meta_by_path[p]["label"],
                "day": day_num,
                "lang": lang_code,
                "age_days": age_days,
                "topic": d.get("topic", ""),
                "topic_cluster": topic_cluster,
                "hook_archetype": hook_arch,
                "runtime_bucket": rt_bucket,
                "title": d.get("yt_title") or d.get("title", ""),
                "word_count": words,
                "hook": (d.get("beats") or [{}])[0].get("narration", "")[:140],
                "total_views": total_views,
                "total_likes": total_likes,
                "engagement_pct": eng_pct,
                "algo_score": algo_score,
                "youtube": yt_s,
                "instagram": ig_s,
                "facebook": fb_s,
            })
        else:
            total_views = int(yt_s.get("views", 0)) + int(ig_s.get("views", 0)) + int(fb_s.get("views", 0))
            total_likes = int(yt_s.get("likes", 0)) + int(ig_s.get("likes", 0)) + int(fb_s.get("likes", 0))
            eng_pct = round((total_likes / total_views) * 100, 2) if total_views > 0 else 0.0
            algo_score = compute_algo_score(yt_s, ig_s, fb_s)

            if age_days >= MATURATION_48H_DAYS:
                label = f"D{day_num}[{lang_code.upper()}]"
                if not dry_run and not d.get("_48h_checked"):
                    d["_48h_checked"] = True
                    d["_48h_algo_score"] = algo_score
                    p.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
                    rapid_48h_labels.append(label)
                if total_views >= 500 or float(ig_s.get("sends_per_reach_pct", 0)) >= 1.0 or float(yt_s.get("avg_view_percentage", 0)) >= 90.0:
                    early_winners.append(f"{label}({hook_arch})")
                elif total_views < 60 and total_likes <= 1:
                    early_flops.append(f"{label}({hook_arch})")

            # Persist live stats for maturing videos (24h to <168h) without waiting for 7d lock.
            if not dry_run:
                if age_days >= 1.0 and (live_yt is not None or live_ig is not None or live_fb is not None):
                    pmode = str(d.get("platform_mode") or "").strip().lower()
                    d["live_stats"] = {
                        "updated_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "age_days": age_days,
                        "youtube": live_yt,
                        "instagram": "skipped_yt_only" if pmode == "yt_only" else live_ig,
                        "facebook": "skipped_yt_only" if pmode == "yt_only" else live_fb,
                        "stats_skip_reason": "" if live_yt is not None else "yt_stats_unavailable",
                    }
                    p.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
                elif age_days < 1.0:
                    d["stats_skip_reason"] = "under_24h"
                elif not (yt_id or ig_id or fb_id):
                    d["stats_skip_reason"] = "missing_platform_ids"

            maturing_records.append({
                "cohort": item_meta_by_path[p]["cohort"],
                "item_label": item_meta_by_path[p]["label"],
                "day": day_num,
                "lang": lang_code,
                "age_days": age_days,
                "topic": d.get("topic", ""),
                "topic_cluster": topic_cluster,
                "hook_archetype": hook_arch,
                "runtime_bucket": rt_bucket,
                "title": d.get("yt_title") or d.get("title", ""),
                "word_count": words,
                "hook": (d.get("beats") or [{}])[0].get("narration", "")[:140],
                "total_views": total_views,
                "total_likes": total_likes,
                "engagement_pct": eng_pct,
                "algo_score": algo_score,
                "youtube": yt_s,
                "instagram": ig_s,
                "facebook": fb_s,
            })

    rapid_signals = {
        "checked_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "newly_checked_48h": rapid_48h_labels,
        "early_winners": early_winners,
        "early_flops": early_flops,
    }

    existing_strategy = None
    if STRATEGY_PATH.exists():
        try:
            existing_strategy = json.load(open(STRATEGY_PATH, encoding="utf-8"))
        except Exception:
            existing_strategy = None

    should_recompute = mode == "force" or bool(newly_matured_labels) or bool(rapid_48h_labels) or existing_strategy is None or dry_run
    if should_recompute:
        strategy = generate_upgraded_strategy(
            matured_records, maturing_records, rapid_signals,
            provisional=(len(matured_records) == 0), dry_run=dry_run,
        )
    else:
        strategy = existing_strategy
        strategy["updated_at"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        strategy["matured_count"] = len(matured_records)
        strategy["maturing_count"] = len(maturing_records)
        strategy["matured_videos"] = sorted(
            matured_records, key=lambda x: (x.get("algo_score", 0), x["total_views"], x["total_likes"]), reverse=True
        )
        strategy["maturing_videos"] = maturing_records
        strategy["rapid_48h_signals"] = rapid_signals
        weights = _derive_cohort_weights(matured_records if matured_records else maturing_records)
        strategy.update(weights)

    if dry_run:
        print("[DryRun:Analytics] Computed strategy summary (not written to disk):")
        print(format_telegram_upgrade_report(strategy, newly_matured_labels, rapid_48h_labels, diag))
        return strategy

    STRATEGY_PATH.write_text(json.dumps(strategy, indent=2, ensure_ascii=False), encoding="utf-8")

    if mode in {"force", "status"} or newly_matured_labels or rapid_48h_labels:
        _send_telegram(format_telegram_upgrade_report(strategy, newly_matured_labels, rapid_48h_labels, diag))

    return strategy


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["auto", "status", "force", "weekly", "daily"], default="auto")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-refresh", action="store_true")
    args = parser.parse_args()
    if args.mode == "daily":
        import ai_analyst
        ai_analyst.run_daily_analysis(dry_run=args.dry_run, refresh_stats=not args.skip_refresh)
        return
    if args.mode == "weekly":
        run_weekly_analysis(dry_run=args.dry_run)
        return
    run_week1_cycle(mode=args.mode, dry_run=args.dry_run)


WEEKLY_STRATEGY_PATH = OUT_DIR / "strategy.json"
STRATEGY_HISTORY_DIR = OUT_DIR / "strategy_history"

_DISALLOWED_RULE_PHRASES = (
    "buy ", "sell ", "price target", "target price", "stock tip", "guaranteed profit",
    "multibagger", "skip disclaimer", "remove disclaimer", "ignore sebi", "financial advice",
    "little did she know", "echoed through the shadows", "unbeknownst",
)


def _current_week_version() -> str:
    iso = datetime.datetime.now(datetime.timezone.utc).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def default_weekly_strategy() -> dict:
    return {
        "version": _current_week_version(),
        "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "slots": {
            "science_morning": {
                "hook_weights": {},
                "preferred_word_range": [48, 75],
                "preferred_runtime_sec": [18, 26],
                "preferred_manim_templates": ["stat_counter", "flow_chain", "timeline_steps"],
                "boosted_topic_clusters": [],
                "cooled_topic_clusters": [],
                "winning_tag_clusters": [],
                "script_rules": {"do_more": [], "avoid": [], "pacing_notes": ""},
                "sample_count": 0,
            },
            "finance_midday": {
                "compliance_locked": True,
                "hook_weights": {},
                "preferred_word_range": [48, 75],
                "preferred_runtime_sec": [18, 26],
                "preferred_manim_templates": ["stat_counter", "bar_compare", "growth_curve"],
                "boosted_topic_clusters": [],
                "cooled_topic_clusters": [],
                "winning_tag_clusters": [],
                "script_rules": {"do_more": [], "avoid": [], "pacing_notes": ""},
                "sample_count": 0,
            },
            "night_series": {
                "hook_weights": {},
                "preferred_word_range": [75, 110],
                "pacing_notes": "",
                "cliffhanger_style": "sharp unresolved reversal",
                "script_rules": {"do_more": [], "avoid": [], "pacing_notes": ""},
                "sample_count": 0,
            },
        },
    }


def _safe_rule_list(items: object, max_items: int = 4) -> list[str]:
    out: list[str] = []
    if not isinstance(items, list):
        return out
    for raw in items:
        txt = re.sub(r"\s+", " ", str(raw or "")).strip()[:120]
        if not txt:
            continue
        low = txt.lower()
        if any(bad in low for bad in _DISALLOWED_RULE_PHRASES):
            continue
        out.append(txt)
        if len(out) >= max_items:
            break
    return out


def sanitize_slot_strategy_rules(slot: str, raw: dict) -> dict:
    """Validate and clamp synthesized strategy fields so rules stay safe & compliance-locked."""
    base = default_weekly_strategy()["slots"].get(slot, {})
    cleaned = dict(base)
    if slot == "finance_midday":
        cleaned["compliance_locked"] = True

    lo_bound, hi_bound = (65, 130) if slot == "night_series" else (45, 95)
    wr = raw.get("preferred_word_range")
    if isinstance(wr, (list, tuple)) and len(wr) == 2:
        try:
            w_min = max(lo_bound, min(hi_bound - 5, int(wr[0])))
            w_max = max(w_min + 5, min(hi_bound, int(wr[1])))
            cleaned["preferred_word_range"] = [w_min, w_max]
        except (TypeError, ValueError):
            pass

    if isinstance(raw.get("hook_weights"), dict):
        cleaned["hook_weights"] = {
            str(k): round(max(0.05, min(5.0, float(v))), 3)
            for k, v in raw["hook_weights"].items()
            if isinstance(v, (int, float))
        }

    valid_templates = {"stat_counter", "bar_compare", "growth_curve", "flow_chain", "timeline_steps", "callout_diagram"}
    if isinstance(raw.get("preferred_manim_templates"), list) and slot != "night_series":
        tmpls = [str(t).strip().lower() for t in raw["preferred_manim_templates"] if str(t).strip().lower() in valid_templates]
        if tmpls:
            cleaned["preferred_manim_templates"] = tmpls[:4]

    for k in ("boosted_topic_clusters", "cooled_topic_clusters", "winning_tag_clusters"):
        if isinstance(raw.get(k), list) and slot != "night_series":
            cleaned[k] = [re.sub(r"\s+", "_", str(x).strip().lower())[:32] for x in raw[k] if str(x).strip()][:5]

    sr = raw.get("script_rules") if isinstance(raw.get("script_rules"), dict) else {}
    pacing = re.sub(r"\s+", " ", str(sr.get("pacing_notes") or raw.get("pacing_notes") or "")).strip()[:160]
    if any(bad in pacing.lower() for bad in _DISALLOWED_RULE_PHRASES):
        pacing = ""
    cleaned["script_rules"] = {
        "do_more": _safe_rule_list(sr.get("do_more")),
        "avoid": _safe_rule_list(sr.get("avoid")),
        "pacing_notes": pacing,
    }
    if slot == "night_series":
        cleaned["pacing_notes"] = pacing
        ch = re.sub(r"\s+", " ", str(raw.get("cliffhanger_style") or cleaned.get("cliffhanger_style") or "")).strip()[:100]
        if ch and not any(bad in ch.lower() for bad in _DISALLOWED_RULE_PHRASES):
            cleaned["cliffhanger_style"] = ch
    return cleaned


def compute_retention_score(rec: dict) -> float:
    views = float(rec.get("views") or 0.0)
    avp = float(rec.get("avg_pct_viewed") or 0.0)
    likes_1k = float(rec.get("likes_per_1k") or 0.0)
    comments_1k = float(rec.get("comments_per_1k") or 0.0)
    shares_1k = float(rec.get("shares_per_1k") or 0.0)
    return round(avp * 1.4 + shares_1k * 1.8 + comments_1k * 1.2 + likes_1k * 0.4 + min(views, 10000.0) * 0.005, 2)


def _synthesize_slot_rules_llm(slot: str, top_recs: list[dict], bottom_recs: list[dict]) -> dict:
    if not os.environ.get("GEMINI_API_KEY", "").strip():
        return {}
    prompt = (
        f"You are analyzing short-form video retention for slot '{slot}'.\n"
        f"Top 25% videos: {json.dumps([{'title': r.get('title'), 'words': r.get('word_count'), 'hook': r.get('hook_archetype'), 'avp': r.get('avg_pct_viewed'), 'views': r.get('views')} for r in top_recs], ensure_ascii=False)}\n"
        f"Bottom 25% videos: {json.dumps([{'title': r.get('title'), 'words': r.get('word_count'), 'hook': r.get('hook_archetype'), 'avp': r.get('avg_pct_viewed'), 'views': r.get('views')} for r in bottom_recs], ensure_ascii=False)}\n"
        "Return ONLY JSON with keys: script_rules ({do_more: [2-3 short strings], avoid: [2-3 short strings], pacing_notes: '1 line'})."
        " Do NOT suggest financial advice, stock tips, or removing disclaimers."
    )
    try:
        raw_text, _ = call_gemini_generate(contents=prompt, response_mime_type="application/json", models=GEMINI_MODELS, max_attempts=1)
        clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip(), flags=re.IGNORECASE)
        parsed = json.loads(clean)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def update_weekly_strategy(
    records: list[dict],
    existing_strategy: dict | None = None,
    strategy_path: Path | None = None,
    history_dir: Path | None = None,
    dry_run: bool = False,
    use_llm: bool = True,
    min_samples: int = 3,
) -> tuple[dict, list[str]]:
    """Compute per-slot strategy updates (strictly isolated, >= min_samples required)."""
    sp = strategy_path or WEEKLY_STRATEGY_PATH
    hd = history_dir or STRATEGY_HISTORY_DIR
    version = _current_week_version()
    strat = dict(existing_strategy) if isinstance(existing_strategy, dict) and existing_strategy.get("slots") else default_weekly_strategy()
    strat["version"] = version
    strat["updated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    changes: list[str] = []
    for slot in ("science_morning", "finance_midday", "night_series"):
        slot_recs = [dict(r) for r in records if str(r.get("slot") or "") == slot]
        for r in slot_recs:
            r["retention_score"] = compute_retention_score(r)
        if len(slot_recs) < min_samples:
            changes.append(f"{slot}: insufficient data ({len(slot_recs)}/{min_samples}) — keeping defaults")
            strat["slots"].setdefault(slot, default_weekly_strategy()["slots"][slot])["sample_count"] = len(slot_recs)
            continue

        slot_recs.sort(key=lambda x: x["retention_score"], reverse=True)
        q_n = max(1, len(slot_recs) // 4)
        top_recs = slot_recs[:q_n]
        bot_recs = slot_recs[-q_n:]

        hook_scores: dict[str, list[float]] = defaultdict(list)
        tmpl_scores: dict[str, list[float]] = defaultdict(list)
        cluster_scores: dict[str, list[float]] = defaultdict(list)
        tag_cluster_scores: dict[str, list[float]] = defaultdict(list)

        for r in slot_recs:
            hk = str(r.get("hook_archetype") or "").strip()
            if hk:
                hook_scores[hk].append(r["retention_score"])
            for t in (r.get("manim_templates") or []):
                tmpl_scores[str(t)].append(r["retention_score"])
            tc = str(r.get("topic_cluster") or "").strip()
            if tc:
                cluster_scores[tc].append(r["retention_score"])
            tci = str(r.get("tag_cluster_id") or "").strip()
            if tci:
                tag_cluster_scores[tci].append(r["retention_score"])

        hook_weights = {
            k: round(max(0.2, min(3.0, (sum(vs) / len(vs)) / 50.0)), 2)
            for k, vs in hook_scores.items()
        }
        top_words = [int(r.get("word_count") or 0) for r in top_recs if int(r.get("word_count") or 0) > 0]
        if top_words:
            avg_w = sum(top_words) / len(top_words)
            word_range = [int(avg_w - 10), int(avg_w + 10)]
        else:
            word_range = strat["slots"].get(slot, {}).get("preferred_word_range") or [48, 75]

        pref_tmpls = [k for k, _ in sorted(tmpl_scores.items(), key=lambda kv: sum(kv[1]) / len(kv[1]), reverse=True)][:3]
        sorted_clusters = sorted(cluster_scores.items(), key=lambda kv: sum(kv[1]) / len(kv[1]), reverse=True)
        boosted = [k for k, _ in sorted_clusters[:2]]
        cooled = [k for k, _ in sorted_clusters[-1:]] if len(sorted_clusters) >= 2 else []
        win_tag_clusters = [k for k, _ in sorted(tag_cluster_scores.items(), key=lambda kv: sum(kv[1]) / len(kv[1]), reverse=True)][:2]

        llm_rules = _synthesize_slot_rules_llm(slot, top_recs, bot_recs) if use_llm else {}
        candidate = {
            "hook_weights": hook_weights,
            "preferred_word_range": word_range,
            "preferred_manim_templates": pref_tmpls,
            "boosted_topic_clusters": boosted,
            "cooled_topic_clusters": cooled,
            "winning_tag_clusters": win_tag_clusters,
            "script_rules": llm_rules.get("script_rules") if isinstance(llm_rules.get("script_rules"), dict) else {},
        }
        sanitized = sanitize_slot_strategy_rules(slot, candidate)
        sanitized["sample_count"] = len(slot_recs)
        strat["slots"][slot] = sanitized
        changes.append(
            f"{slot}: n={len(slot_recs)}, words={sanitized['preferred_word_range']}, "
            f"top_hooks={list(sanitized['hook_weights'].keys())[:2]}"
        )

    if not dry_run:
        hd.mkdir(parents=True, exist_ok=True)
        snap_path = hd / f"{version}.json"
        if sp.exists() and not snap_path.exists():
            snap_path.write_text(sp.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            snap_path.write_text(json.dumps(strat, indent=2, ensure_ascii=False), encoding="utf-8")
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(json.dumps(strat, indent=2, ensure_ascii=False), encoding="utf-8")

    return strat, changes


def format_weekly_digest(strategy: dict, changes: list[str], tag_summary: dict | None = None) -> str:
    lines = [f"📊 Weekly Strategy Digest ({strategy.get('version', '?')})"]
    for ch in changes:
        lines.append(f"• {ch}")
    if tag_summary:
        for niche, info in tag_summary.items():
            prom = len(info.get("promoted") or [])
            ret = len(info.get("retired") or [])
            lines.append(f"• Tags[{niche}]: +{prom} promoted, -{ret} retired")
    return "\n".join(lines)


def _collect_slot_records_for_weekly(out_dir: Path | None = None) -> list[dict]:
    target = out_dir or OUT_DIR
    records: list[dict] = []
    for p, info in iter_all_item_jsons(target, include_legacy_shadowed=False):
        d = read_json(p)
        if not d:
            continue
        ids = _deep_extract_ids(d)
        if not (ids["yt"] or ids["ig"] or ids["fb"] or d.get("_published")):
            continue
        slot = str(d.get("slot") or ("night_series" if info["cohort"] == "series" else ("finance_midday" if info["cohort"] == "finance" else "science_morning")))
        w1 = d.get("week1_stats") or {}
        yt_s = w1.get("youtube") or {}
        ig_s = w1.get("instagram") or {}
        fb_s = w1.get("facebook") or {}
        views = int(yt_s.get("views", 0)) + int(ig_s.get("views", 0)) + int(fb_s.get("views", 0))
        likes = int(yt_s.get("likes", 0)) + int(ig_s.get("likes", 0)) + int(fb_s.get("likes", 0))
        comments = int(yt_s.get("comments", 0)) + int(ig_s.get("comments", 0)) + int(fb_s.get("comments", 0))
        shares = int(yt_s.get("shares", 0)) + int(ig_s.get("shares", 0)) + int(fb_s.get("shares", 0))
        manim_tmpls = [
            str((b.get("visual_spec") or {}).get("template"))
            for b in (d.get("beats") or [])
            if isinstance(b, dict) and isinstance(b.get("visual_spec"), dict) and (b["visual_spec"].get("template"))
        ]
        records.append({
            "slot": slot,
            "item_id": str(d.get("item_id") or p.stem),
            "title": str(d.get("yt_title") or d.get("title") or ""),
            "hook_archetype": str(d.get("hook_archetype") or "legacy"),
            "word_count": int(d.get("word_count") or 0),
            "est_runtime_sec": float(d.get("est_runtime_sec") or d.get("actual_duration_sec") or 0.0),
            "manim_templates": list(dict.fromkeys(manim_tmpls)),
            "topic_cluster": str(d.get("topic_cluster") or ""),
            "tag_cluster_id": str(d.get("tag_cluster_id") or ""),
            "tags_used": list(d.get("yt_tags") or []),
            "views": views,
            "avg_view_duration": float(yt_s.get("avg_view_duration") or 0.0),
            "avg_pct_viewed": float(yt_s.get("avg_view_percentage") or 0.0),
            "likes_per_1k": round((likes / views) * 1000.0, 2) if views > 0 else 0.0,
            "comments_per_1k": round((comments / views) * 1000.0, 2) if views > 0 else 0.0,
            "shares_per_1k": round((shares / views) * 1000.0, 2) if views > 0 else 0.0,
        })
    return records


def run_weekly_analysis(dry_run: bool = False) -> dict:
    """Run weekly per-slot analytics, update out/strategy.json + history snapshot + tag_bank.json, and send TG digest."""
    records = _collect_slot_records_for_weekly(OUT_DIR)
    existing = read_json(WEEKLY_STRATEGY_PATH) if WEEKLY_STRATEGY_PATH.exists() else None
    strat, changes = update_weekly_strategy(records, existing_strategy=existing, dry_run=dry_run)

    tag_summary: dict[str, dict] = {}
    if not dry_run:
        try:
            import tag_research
            sci_recs = [r for r in records if r["slot"] == "science_morning"]
            fin_recs = [r for r in records if r["slot"] == "finance_midday"]
            tag_summary["science"] = tag_research.update_tag_bank_performance("science", sci_recs)
            tag_summary["finance"] = tag_research.update_tag_bank_performance("finance", fin_recs)
            tag_research.refresh_tag_bank("science")
            tag_research.refresh_tag_bank("finance")
        except Exception as exc:
            print(f"[Weekly:Tags] Warning: {exc}")

    digest = format_weekly_digest(strat, changes, tag_summary)
    print(digest)
    if not dry_run:
        _send_telegram(digest)
    return strat


def fetch_ig_metrics_isolated(
    media_id: str,
    access_token: str,
    metrics: tuple[str, ...] = ("reach", "views", "likes", "comments", "shares", "saved"),
    get_fn=None,
) -> dict[str, int | float | None]:
    """Fetch Instagram insights one metric at a time so one invalid metric never zeros the rest."""
    out: dict[str, Any] = {m: None for m in metrics}
    reasons: dict[str, str] = {}
    if not media_id or not access_token:
        out["reason"] = "no_id" if not media_id else "scope_missing"
        return out
    caller = get_fn or requests.get
    for m in metrics:
        try:
            r = caller(
                f"{GRAPH_BASE}/{media_id}/insights",
                params={"metric": m, "access_token": access_token},
                timeout=15,
            )
            if r.status_code == 429:
                reasons[m] = "rate_limited"
                continue
            if not r.ok:
                reasons[m] = f"api_error:{r.status_code}"
                continue
            data = (r.json().get("data") or [])
            if data and isinstance(data[0], dict):
                vals = data[0].get("values") or []
                if vals and isinstance(vals[0], dict) and vals[0].get("value") is not None:
                    out[m] = vals[0]["value"]
                    continue
            reasons[m] = "not_ready"
        except Exception as exc:
            reasons[m] = f"api_error:{str(exc)[:60]}"
    out["reason"] = ",".join(f"{k}={v}" for k, v in reasons.items()) if reasons else ""
    return out


def build_metrics_report_v2(
    snapshots: list[dict[str, Any]],
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Group schema-v2 snapshots by (slot, lang, snap), excluding null metrics."""
    grouped: dict[str, dict[str, Any]] = {}
    for s in snapshots:
        slot = str(s.get("slot") or "science_morning")
        lang = str(s.get("lang") or "en")
        snap = str(s.get("snap") or "24h")
        key = f"{slot}:{lang}:{snap}"
        grp = grouped.setdefault(key, {"slot": slot, "lang": lang, "snap": snap, "yt_views": [], "ig_views": [], "fb_plays": []})
        plat = s.get("platform") or {}
        yv = (plat.get("yt") or {}).get("views")
        iv = (plat.get("ig") or {}).get("views")
        fv = (plat.get("fb") or {}).get("plays")
        if yv is not None:
            grp["yt_views"].append(float(yv))
        if iv is not None:
            grp["ig_views"].append(float(iv))
        if fv is not None:
            grp["fb_plays"].append(float(fv))
    summary = {}
    for k, g in grouped.items():
        summary[k] = {
            "slot": g["slot"],
            "lang": g["lang"],
            "snap": g["snap"],
            "n_yt": len(g["yt_views"]),
            "n_ig": len(g["ig_views"]),
            "n_fb": len(g["fb_plays"]),
            "avg_yt_views": round(sum(g["yt_views"]) / len(g["yt_views"]), 2) if g["yt_views"] else None,
            "avg_ig_views": round(sum(g["ig_views"]) / len(g["ig_views"]), 2) if g["ig_views"] else None,
            "avg_fb_plays": round(sum(g["fb_plays"]) / len(g["fb_plays"]), 2) if g["fb_plays"] else None,
        }
    report = {"schema": 2, "groups": summary}
    target = out_path or (OUT_DIR / "metrics_report.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
    return report


def backfill_missing_ids(
    out_dir: Path | None = None,
    yt_posts: list[dict] | None = None,
    ig_posts: list[dict] | None = None,
    fb_posts: list[dict] | None = None,
) -> int:
    """Recover missing platform IDs on published items atomically."""
    target = out_dir or OUT_DIR
    recovered = 0
    for p, _info in iter_all_item_jsons(target, include_legacy_shadowed=False):
        d = read_json(p)
        if not isinstance(d, dict) or not d.get("_published"):
            continue
        ids = _deep_extract_ids(d)
        changed = False
        title_low = str(d.get("yt_title") or d.get("title") or "").strip().lower()
        if not ids.get("yt") and yt_posts and title_low:
            for post in yt_posts:
                if title_low in str(post.get("title") or "").strip().lower() and post.get("id"):
                    d["yt_video_id"] = str(post["id"])
                    changed = True
                    recovered += 1
                    break
        if not ids.get("ig") and ig_posts and title_low:
            for post in ig_posts:
                if title_low in str(post.get("caption") or "").strip().lower() and post.get("id"):
                    d["ig_media_id"] = str(post["id"])
                    changed = True
                    recovered += 1
                    break
        if not ids.get("fb") and fb_posts and title_low:
            for post in fb_posts:
                txt = str(post.get("title") or post.get("description") or "").strip().lower()
                if title_low in txt and post.get("id"):
                    d["fb_video_id"] = str(post["id"])
                    changed = True
                    recovered += 1
                    break
        if changed:
            tmp = p.with_suffix(".json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(d, indent=2, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
    return recovered


def check_token_health(out_path: Path | None = None) -> dict[str, Any]:
    """Check YT refresh availability and Meta token presence, writing out/token_health.json atomically."""
    diag: dict[str, str] = {}
    yt_tok = _refresh_yt_token(diag)
    meta_tok = (os.environ.get("META_ACCESS_TOKEN") or "").strip()
    report = {
        "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "yt_ok": bool(yt_tok),
        "yt_reason": "" if yt_tok else str(diag.get("yt") or "refresh_failed"),
        "meta_ok": bool(meta_tok),
        "meta_reason": "" if meta_tok else "missing_meta_token",
    }
    target = out_path or (OUT_DIR / "token_health.json")
    today_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    prev_alert_date = ""
    if target.exists():
        try:
            prev_alert_date = str((json.loads(target.read_text(encoding="utf-8")) or {}).get("last_alert_date") or "")
        except Exception:
            prev_alert_date = ""
    report["last_alert_date"] = prev_alert_date
    if (not report["yt_ok"] or not report["meta_ok"]) and prev_alert_date != today_str:
        msg = f"Mr.bot Token Alert: yt_ok={report['yt_ok']} ({report['yt_reason'] or 'ok'}), meta_ok={report['meta_ok']} ({report['meta_reason'] or 'ok'})."
        try:
            _send_telegram(msg)
            report["last_alert_date"] = today_str
        except Exception as exc:
            print(f"[TokenHealth] Telegram alert warning: {exc}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
    return report


def resolve_yt_refresh_token_for_item(item: dict, env: dict[str, str] | None = None) -> tuple[str, str]:
    """Strict 4-way YouTube refresh token routing (zero cross-channel fallback).

    Returns (token, reason).
    """
    e = env if env is not None else os.environ
    acct = str(item.get("yt_account") or "").strip().lower()
    if acct == "finance":
        tok = str(e.get("FINANCE_YT_REFRESH_TOKEN") or "").strip()
        return (tok, "ok") if tok else ("", "missing_finance_yt_token")
    if acct == "series":
        tok = str(e.get("SERIES_YT_REFRESH_TOKEN") or "").strip()
        return (tok, "ok") if tok else ("", "missing_series_yt_token")
    if acct == "music" or str(item.get("slot") or "").strip().lower() == "music_drop":
        tok = str(e.get("MUSIC_YT_REFRESH_TOKEN") or "").strip()
        return (tok, "ok") if tok else ("", "missing_music_yt_token")
    tok = str(e.get("YT_REFRESH_TOKEN") or "").strip()
    return (tok, "ok") if tok else ("", "missing_default_yt_token")


def fetch_yt_batch_stats(
    video_ids: list[str],
    api_key: str = "",
    getter=None,
) -> tuple[dict[str, dict[str, int]], str]:
    """Fetch live YouTube stats in 1 call via videos.batchGetStats (fallback to videos.list)."""
    ids = [str(v).strip() for v in video_ids if str(v).strip()]
    # Deduplicate preserving order, max 50
    seen: set[str] = set()
    uniq: list[str] = []
    for vid in ids:
        if vid not in seen:
            seen.add(vid)
            uniq.append(vid)
    uniq = uniq[:50]
    if not uniq:
        return {}, "none"

    key = (api_key or os.environ.get("YOUTUBE_API_KEY") or "").strip()
    http_get = getter or requests.get
    out: dict[str, dict[str, int]] = {}

    if not key:
        return {}, "missing_youtube_api_key"

    try:
        r = http_get(
            "https://www.googleapis.com/youtube/v3/videos/batchGetStats",
            params={"id": ",".join(uniq), "key": key},
            timeout=20,
        )
        if r.ok:
            payload = r.json() or {}
            items = payload.get("items") or []
            for it in items:
                vid = str(it.get("id") or it.get("videoId") or "").strip()
                st = it.get("statistics") if isinstance(it.get("statistics"), dict) else it
                if vid:
                    out[vid] = {
                        "views": int(st.get("viewCount") or 0),
                        "likes": int(st.get("likeCount") or 0),
                        "comments": int(st.get("commentCount") or 0),
                    }
            return out, "batchGetStats"
        print(f"[Digest] videos.batchGetStats failed ({r.status_code}); falling back to videos.list.")
    except Exception as exc:
        print(f"[Digest] videos.batchGetStats error ({exc}); falling back to videos.list.")

    try:
        r2 = http_get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "statistics", "id": ",".join(uniq), "key": key},
            timeout=20,
        )
        if r2.ok:
            for it in (r2.json() or {}).get("items") or []:
                vid = str(it.get("id") or "").strip()
                st = it.get("statistics") or {}
                if vid:
                    out[vid] = {
                        "views": int(st.get("viewCount") or 0),
                        "likes": int(st.get("likeCount") or 0),
                        "comments": int(st.get("commentCount") or 0),
                    }
            return out, "videos.list_fallback"
        print(f"[Digest] videos.list fallback failed ({r2.status_code}).")
    except Exception as exc:
        print(f"[Digest] videos.list fallback error: {exc}")
    return {}, "unavailable"


def _extract_digest_ids(data: dict) -> dict[str, str]:
    pub = data.get("published") if isinstance(data.get("published"), dict) else {}
    yt_id = str(data.get("yt_video_id") or pub.get("yt") or "").strip()
    ig_id = str(data.get("ig_media_id") or pub.get("ig") or "").strip()
    fb_id = str(data.get("fb_video_id") or data.get("fb_reel_id") or data.get("fb_post_id") or pub.get("fb") or "").strip()
    return {"yt": yt_id, "ig": ig_id, "fb": fb_id}


def send_daily_5video_digest(
    out_dir: Path | None = None,
    send_tg: bool = True,
    api_key: str = "",
    getter=None,
) -> dict[str, Any]:
    """Build and send the plain-text daily 5-video Telegram views scoreboard (NO parse_mode)."""
    base = out_dir or OUT_DIR
    snap_path = base / "daily_views_snapshot.json"
    prev_snap: dict[str, int] = {}
    if snap_path.exists():
        try:
            raw = json.loads(snap_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                prev_snap = {str(k): int(v or 0) for k, v in (raw.get("yt_views") or {}).items()}
        except Exception as exc:
            print(f"[Digest] Failed to load snapshot: {exc}")

    stream_defs = [
        ("Science AM", "sci_*.json", "science_morning", False),
        ("Science PM", "sci_reg_*.json", "science_evening", False),
        ("Finance", "fin_*.json", "finance_midday", True),
        ("Music", "music_queue/*.json", "music_drop", False),
        ("Night", "series_*.json", "night_series", True),
    ]

    latest_by_stream: dict[str, dict[str, Any] | None] = {}
    yt_ids: list[str] = []

    for label, pattern, _slot, _default_yt_only in stream_defs:
        matches = sorted(base.glob(pattern))
        if pattern == "sci_*.json":
            matches = [m for m in matches if not m.name.startswith("sci_reg_")]
        chosen: dict[str, Any] | None = None
        for p in reversed(matches):
            d = read_json(p)
            if not d:
                continue
            ids = _extract_digest_ids(d)
            if ids["yt"] or ids["ig"] or ids["fb"] or d.get("_published_at") or d.get("published_at"):
                chosen = {"path": p, "data": d, "ids": ids}
                if ids["yt"]:
                    yt_ids.append(ids["yt"])
                break
        latest_by_stream[label] = chosen

    yt_stats, stats_source = fetch_yt_batch_stats(yt_ids, api_key=api_key, getter=getter)

    lines = ["Daily 5-Video Views Scoreboard"]
    new_snap: dict[str, int] = {}
    total_views = 0
    total_delta = 0

    for label, _pattern, _slot, default_yt_only in stream_defs:
        entry = latest_by_stream.get(label)
        if not entry:
            lines.append(f"[{label}] none | no published video found")
            continue
        d = entry["data"]
        ids = entry["ids"]
        title = str(d.get("yt_title") or d.get("title") or d.get("slug") or entry["path"].stem)[:42]
        lang = str(d.get("lang") or d.get("language") or "en")
        pmode = str(d.get("platform_mode") or "").strip().lower()
        is_yt_only = pmode == "yt_only" or default_yt_only and not (ids["ig"] or ids["fb"])

        if ids["yt"]:
            st = yt_stats.get(ids["yt"]) or {}
            views = int(st.get("views") or 0)
            likes = int(st.get("likes") or 0)
            prev_v = prev_snap.get(ids["yt"], views)
            delta = views - prev_v
            new_snap[ids["yt"]] = views
            total_views += views
            total_delta += delta
            yt_part = f"https://youtube.com/shorts/{ids['yt']} | YT: {views} (+{delta})"
            likes_part = f"Likes: {likes}"
        else:
            yt_part = "YT: missing"
            likes_part = "Likes: -"

        ig_part = "yt_only" if is_yt_only else (ids["ig"] if ids["ig"] else "-")
        fb_part = "yt_only" if is_yt_only else (ids["fb"] if ids["fb"] else "-")
        partial_note = " | PARTIAL: YT missing" if (not ids["yt"] and (ids["ig"] or ids["fb"])) else ""

        lines.append(
            f"[{label}] {title} | {lang} | {yt_part} | IG: {ig_part} | FB: {fb_part} | {likes_part}{partial_note}"
        )

    lines.append(f"Total YT Views: {total_views} (+{total_delta}) | Stats source: {stats_source}")
    text = "\n".join(lines)[:3950]

    # Save snapshot atomically
    snap_payload = {
        "updated_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "yt_views": new_snap,
    }
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = snap_path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(snap_payload, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, snap_path)

    if send_tg:
        try:
            _send_telegram(text)
        except Exception as exc:
            print(f"[Digest] Telegram send warning: {exc}")

    return {"text": text, "stats_source": stats_source, "total_views": total_views, "total_delta": total_delta}


if __name__ == "__main__":
    main()

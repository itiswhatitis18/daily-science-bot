from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import time
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
ANALYTICS_PATH = OUT_DIR / "analytics.json"
STRATEGY_PATH = OUT_DIR / "strategy_profile.json"
GRAPH_VERSION = "v21.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"
MATURATION_DAYS = 7.0

STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "your", "have", "what",
    "when", "where", "which", "who", "why", "how", "into", "about", "shorts",
    "science", "facts", "history", "didyouknow", "viral", "trending"
}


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

        # 1) Try OAuth token first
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

        # 2) Fallback to public API key (works even when OAuth token only has youtube.upload scope)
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

    return results


def fetch_ig_stats(media_id: str, meta_token: str, diag: dict, cached_post: dict | None = None) -> dict | None:
    if not media_id or not meta_token:
        return None
    views = 0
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

    if diag.get("_ig_insights_blocked"):
        return {"views": views, "likes": likes, "comments": comments, "published_at": published_at}

    for metric_name in ("views", "plays", "ig_reels_aggregated_all_plays_count", "reach"):
        try:
            ins = requests.get(
                f"{GRAPH_BASE}/{media_id}/insights",
                params={"metric": metric_name, "access_token": meta_token},
                timeout=20,
            )
            if ins.ok:
                for m_item in ins.json().get("data", []):
                    vals = m_item.get("values") or []
                    val = int(vals[0].get("value", 0) or 0) if vals else 0
                    if val > views:
                        views = val
                if views > 0:
                    break
            else:
                err_obj = (ins.json().get("error") or {})
                if err_obj.get("code") == 10:
                    diag["_ig_insights_blocked"] = "1"
                    diag["ig_err"] = "Missing instagram_manage_insights permission"
                    break
                if not diag.get("ig_err"):
                    diag["ig_err"] = f"{metric_name}: {(err_obj.get('message') or ins.text)[:55]}"
        except Exception as e:
            if not diag.get("ig_err"):
                diag["ig_err"] = str(e)[:55]

    return {
        "views": views,
        "likes": likes,
        "comments": comments,
        "published_at": published_at,
    }


def fetch_fb_stats(reel_id: str, page_token: str, meta_token: str, diag: dict, cached_post: dict | None = None) -> dict | None:
    if not reel_id or not (page_token or meta_token):
        return None

    views = int((cached_post or {}).get("views", 0) or 0)
    likes = int((((cached_post or {}).get("likes") or {}).get("summary") or {}).get("total_count", 0) or 0)
    comments = int((((cached_post or {}).get("comments") or {}).get("summary") or {}).get("total_count", 0) or 0)
    published_at = str((cached_post or {}).get("created_time") or "")

    tokens_to_try = list(dict.fromkeys([t for t in (page_token, meta_token) if t]))

    for tok in tokens_to_try:
        try:
            r = requests.get(
                f"{GRAPH_BASE}/{reel_id}",
                params={
                    "fields": "views,created_time,likes.summary(true),comments.summary(true)",
                    "access_token": tok,
                },
                timeout=20,
            )
            if r.ok:
                body = r.json()
                views = max(views, int(body.get("views", 0) or 0))
                likes = max(likes, int(((body.get("likes") or {}).get("summary") or {}).get("total_count", 0) or 0))
                comments = max(comments, int(((body.get("comments") or {}).get("summary") or {}).get("total_count", 0) or 0))
                published_at = str(body.get("created_time") or published_at)
                break
        except Exception:
            continue

    if views == 0 and not diag.get("_fb_insights_blocked"):
        for tok in tokens_to_try:
            for metric_name in ("fb_reels_total_plays", "total_video_views", "blue_reels_play_count", "total_video_impressions"):
                try:
                    ins = requests.get(
                        f"{GRAPH_BASE}/{reel_id}/video_insights",
                        params={"metric": metric_name, "access_token": tok},
                        timeout=20,
                    )
                    if ins.ok:
                        for m_item in ins.json().get("data", []):
                            vals = m_item.get("values") or []
                            if vals:
                                views = max(views, int(vals[0].get("value", 0) or 0))
                        if views > 0:
                            break
                    else:
                        err_obj = (ins.json().get("error") or {})
                        if err_obj.get("code") in (10, 200):
                            diag["_fb_insights_blocked"] = "1"
                            diag["fb_err"] = "Missing read_insights permission"
                            break
                        if not diag.get("fb_err"):
                            diag["fb_err"] = f"{metric_name}: {(err_obj.get('message') or ins.text)[:55]}"
                except Exception:
                    continue
            if views > 0 or diag.get("_fb_insights_blocked"):
                break

    return {
        "views": views,
        "likes": likes,
        "comments": comments,
        "published_at": published_at,
    }


def _call_strategy_llm(prompt: str) -> dict | None:
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()

    if gemini_key:
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=gemini_key)
            for model_name in ("gemini-3.5-flash-lite", "gemini-2.5-flash-lite", "gemini-2.5-flash"):
                try:
                    resp = client.models.generate_content(
                        model=model_name,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            temperature=0.25,
                        ),
                    )
                    return json.loads(resp.text)
                except Exception as e:
                    print(f"[Strategy] Gemini/{model_name} warning: {str(e)[:180]}")
        except Exception as e:
            print(f"[Strategy] Gemini init warning: {e}")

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


def _default_strategy(matured: list[dict], maturing: list[dict]) -> dict:
    ranked = sorted(matured, key=lambda x: (x["total_views"], x["total_likes"]), reverse=True)
    best = ranked[0] if ranked else None
    return {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "matured_count": len(matured),
        "maturing_count": len(maturing),
        "best_video": {
            "day": best["day"] if best else None,
            "lang": best["lang"] if best else "en",
            "topic": best["topic"] if best else "N/A",
            "title": best["title"] if best else "Waiting for first 7-day video",
            "week1_views": best["total_views"] if best else 0,
            "week1_likes": best["total_likes"] if best else 0,
            "why_it_won": "Highest 7-day combined views and engagement across platforms." if best else "Collecting 7-day baseline data.",
        },
        "target_audience": {
            "primary_demographic": "Curious tech, science, pop-culture, and everyday-history enthusiasts aged 18–34",
            "core_interests": ["hidden history of everyday inventions", "regional cinema & cultural science", "applied physics & engineering"],
            "curiosity_triggers": ["counterintuitive origin facts", "accidental discoveries", "native-language cultural pride"],
            "platform_fit": "High completion on punchy 45–55s vertical stories in both English and peak regional languages",
        },
        "script_upgrades": {
            "target_word_count": 120,
            "beat_count": 8,
            "hook_formula": "Open with a bold contradiction or surprising year/fact in under 12 words before naming the subject.",
            "storytelling_structure": "Hook -> Turning Point -> Real Science/Behind-the-Scenes Mechanism -> Modern Impact -> Loop Ending",
            "prompt_guidance": "Write 115–130 words across 8 crisp beats. Open with a pattern-interrupt hook and end with a seamless loop.",
        },
        "video_quality_upgrades": {
            "tts_voice": "en-US-AndrewNeural",
            "tts_rate": "+3%",
            "music_volume": 0.14,
            "words_per_caption": 2,
            "caption_font_size": 66,
            "zoom_speed": 0.0016,
            "prefer_stock_video_ratio": 0.75,
        },
        "matured_videos": ranked,
        "maturing_videos": maturing,
    }


def generate_upgraded_strategy(matured: list[dict], maturing: list[dict], provisional: bool = False) -> dict:
    pool = matured if matured else maturing
    base = _default_strategy(matured, maturing)
    if not pool:
        return base

    compact_cohort = [
        {
            "day": m["day"],
            "lang": m["lang"],
            "topic": m["topic"],
            "title": m["title"],
            "age_days": m.get("age_days", 0),
            "word_count": m.get("word_count", 115),
            "hook": m.get("hook", ""),
            "views": m.get("total_views", 0),
            "likes": m.get("total_likes", 0),
            "youtube": m.get("youtube"),
            "instagram": m.get("instagram"),
            "facebook": m.get("facebook"),
        }
        for m in sorted(pool, key=lambda x: (x.get("total_views", 0), x.get("total_likes", 0)), reverse=True)
    ]

    window_label = "provisional pre-7-day" if provisional else "7-day-matured"
    prompt = f"""You are a Multilingual Short-Form Video Growth Strategist analyzing {window_label} videos across English and Regional languages on YouTube Shorts, Instagram Reels, and Facebook Reels.

COHORT DATA:
{json.dumps(compact_cohort, indent=2, ensure_ascii=False)}

TASK:
1. Identify the #1 Best Video from this cohort (including its language code) and explain why it outperformed.
2. Define the Target Audience across English and regional segments.
3. Upgrade the content formula (word count, beat count, hook formula, storytelling structure).
4. Tune rendering parameters within safe bounds:
   - "tts_voice": "en-US-AndrewNeural" or "en-US-BrianNeural"
   - "tts_rate": between "+0%" and "+6%"
   - "music_volume": float between 0.11 and 0.18
   - "words_per_caption": integer 2 or 3
   - "caption_font_size": integer between 62 and 72
   - "zoom_speed": float between 0.0012 and 0.0020
   - "prefer_stock_video_ratio": float between 0.50 and 0.85

Return ONLY valid JSON:
{{
  "best_video": {{
    "day": 1,
    "lang": "en",
    "topic": "...",
    "title": "...",
    "week1_views": 0,
    "week1_likes": 0,
    "why_it_won": "..."
  }},
  "target_audience": {{
    "primary_demographic": "...",
    "core_interests": ["...", "..."],
    "curiosity_triggers": ["...", "..."],
    "platform_fit": "..."
  }},
  "script_upgrades": {{
    "target_word_count": 120,
    "beat_count": 8,
    "hook_formula": "...",
    "storytelling_structure": "...",
    "prompt_guidance": "..."
  }},
  "video_quality_upgrades": {{
    "tts_voice": "en-US-AndrewNeural",
    "tts_rate": "+3%",
    "music_volume": 0.14,
    "words_per_caption": 2,
    "caption_font_size": 66,
    "zoom_speed": 0.0016,
    "prefer_stock_video_ratio": 0.75
  }}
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
        wc = int(base["script_upgrades"].get("target_word_count", 120) or 120)
        base["script_upgrades"]["target_word_count"] = max(95, min(145, wc))
        bc = int(base["script_upgrades"].get("beat_count", 8) or 8)
        base["script_upgrades"]["beat_count"] = max(6, min(9, bc))
    if isinstance(llm_out.get("video_quality_upgrades"), dict):
        vq = llm_out["video_quality_upgrades"]
        if vq.get("tts_voice") in {"en-US-AndrewNeural", "en-US-BrianNeural", "en-GB-RyanNeural"}:
            base["video_quality_upgrades"]["tts_voice"] = vq["tts_voice"]
        if isinstance(vq.get("tts_rate"), str) and re.match(r"^[+-]\d+%$", vq["tts_rate"]):
            base["video_quality_upgrades"]["tts_rate"] = vq["tts_rate"]
        if isinstance(vq.get("music_volume"), (int, float)):
            base["video_quality_upgrades"]["music_volume"] = max(0.10, min(0.20, float(vq["music_volume"])))
        if isinstance(vq.get("words_per_caption"), int):
            base["video_quality_upgrades"]["words_per_caption"] = max(2, min(3, int(vq["words_per_caption"])))
        if isinstance(vq.get("caption_font_size"), int):
            base["video_quality_upgrades"]["caption_font_size"] = max(60, min(74, int(vq["caption_font_size"])))
        if isinstance(vq.get("zoom_speed"), (int, float)):
            base["video_quality_upgrades"]["zoom_speed"] = max(0.0010, min(0.0022, float(vq["zoom_speed"])))
        if isinstance(vq.get("prefer_stock_video_ratio"), (int, float)):
            base["video_quality_upgrades"]["prefer_stock_video_ratio"] = max(0.4, min(0.9, float(vq["prefer_stock_video_ratio"])))

    return base


def format_telegram_upgrade_report(strategy: dict, newly_matured_labels: list[str], diag: dict) -> str:
    matured = strategy.get("matured_videos") or []
    maturing = strategy.get("maturing_videos") or []
    best = strategy.get("best_video") or {}
    aud = strategy.get("target_audience") or {}
    su = strategy.get("script_upgrades") or {}

    header_note = (
        f"🆕 Newly reached 1-week mark: {', '.join(newly_matured_labels)}"
        if newly_matured_labels
        else "📋 1-Week Multilingual Cohort Status"
    )

    lines = [
        "📈 1-Week Performance & Content Upgrade Report",
        header_note,
        f"Matured (≥7d): {len(matured)} videos | Maturing (<7d): {len(maturing)} videos",
        "",
    ]

    if best.get("day"):
        tag_label = "Best 1-Week Video" if matured else "Current Leader (Pre-7d)"
        lines.extend([
            f"🏆 {tag_label}: Day {best['day']} [{str(best.get('lang', 'en')).upper()}] — {best.get('title', best.get('topic', ''))}",
            f"   Stats: {best.get('week1_views', 0):,} views | {best.get('week1_likes', 0):,} likes",
            f"   Why it won: {best.get('why_it_won', '')[:170]}",
            "",
        ])

    if matured:
        lines.append("📊 1-Week Leaderboard (YT / IG / FB):")
        for m in matured[:8]:
            yt = m.get("youtube") or {}
            ig = m.get("instagram") or {}
            fb = m.get("facebook") or {}
            lines.append(
                f"• Day {m['day']} [{m['lang'].upper()}] ({m['topic'][:18]}): "
                f"YT {yt.get('views', 0)}v/{yt.get('likes', 0)}♥ | "
                f"IG {ig.get('views', 0)}v/{ig.get('likes', 0)}♥ | "
                f"FB {fb.get('views', 0)}v/{fb.get('likes', 0)}♥"
            )
        lines.append("")

    if maturing:
        lines.append("⏳ Maturing (<7 days old):")
        for x in maturing[:10]:
            yt = x.get("youtube") or {}
            ig = x.get("instagram") or {}
            fb = x.get("facebook") or {}
            rem = max(0.1, round(MATURATION_DAYS - x["age_days"], 1))
            lines.append(
                f"• Day {x['day']} [{x['lang'].upper()}] ({rem}d left): "
                f"YT {yt.get('views', 0)}v | IG {ig.get('views', 0)}v | FB {fb.get('views', 0)}v"
            )
        lines.append("")

    diag_parts = [f"YT: {diag.get('yt', '?')}", f"IG: {diag.get('ig', '?')}", f"FB: {diag.get('fb', '?')}"]
    if diag.get("ig_err"):
        diag_parts.append(f"IG_note: {diag['ig_err']}")
    if diag.get("fb_err"):
        diag_parts.append(f"FB_note: {diag['fb_err']}")

    lines.extend([
        f"🎯 Target Audience: {aud.get('primary_demographic', '')[:160]}",
        f"⚙️ Upgraded Formula: ~{su.get('target_word_count', 120)} words, {su.get('beat_count', 8)} beats | {su.get('hook_formula', '')[:110]}",
        f"🔌 API Diagnostics: {' | '.join(diag_parts)}",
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


def run_week1_cycle(mode: str = "auto") -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    diag: dict[str, str] = {}

    meta_token = os.environ.get("META_ACCESS_TOKEN", "").strip()
    fb_page_id = os.environ.get("META_PAGE_ID", "").strip()
    page_token = _resolve_fb_page_token(meta_token, fb_page_id)
    yt_token = _refresh_yt_token(diag)

    yt_posts, ig_posts, fb_posts = _discover_recent_platform_posts(yt_token, meta_token, page_token, diag)
    ig_by_id = {str(x.get("id")): x for x in ig_posts if x.get("id")}
    fb_by_id = {str(x.get("id")): x for x in fb_posts if x.get("id")}

    all_files = sorted(OUT_DIR.glob("day*.json"))
    variant_days = {
        int(m.group(1))
        for p in all_files
        if (m := re.search(r"day(\d+)_[a-z]+\.json$", p.name))
    }

    loaded_items = []
    for p in all_files:
        m_var = re.search(r"day(\d+)_([a-z]+)\.json$", p.name)
        m_leg = re.search(r"day(\d+)\.json$", p.name)
        if m_var:
            day_num, lang_code = int(m_var.group(1)), m_var.group(2)
        elif m_leg:
            day_num = int(m_leg.group(1))
            if day_num in variant_days:
                continue
            lang_code = "en"
        else:
            continue

        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue

        ids = _deep_extract_ids(d)
        loaded_items.append((p, day_num, lang_code, ids, d))

    loaded_items.sort(key=lambda item: (item[1], 0 if item[2] == "en" else 1))

    yt_matches = _match_posts_to_days(loaded_items, yt_posts, "yt", ("title", "description"), "published_at")
    ig_matches = _match_posts_to_days(loaded_items, ig_posts, "ig", ("caption",), "timestamp")
    fb_matches = _match_posts_to_days(loaded_items, fb_posts, "fb", ("title", "description"), "created_time")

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

        if dirty:
            p.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
        if ids["yt"]:
            yt_ids.append(ids["yt"])

    yt_map = fetch_youtube_stats(yt_ids, yt_token, diag)

    # Pre-calculate ages and repair any out-of-order day timestamps (e.g., Day 2 < Day 3)
    raw_ages = [_video_age_days(d, now_utc) for _, _, _, _, d in loaded_items]
    for idx in range(1, len(loaded_items) - 1):
        prev_age = raw_ages[idx - 1]
        next_age = raw_ages[idx + 1]
        if prev_age > next_age and not (prev_age >= raw_ages[idx] >= next_age):
            raw_ages[idx] = round((prev_age + next_age) / 2.0, 2)

    matured_records = []
    maturing_records = []
    newly_matured_labels = []

    for idx, (p, day_num, lang_code, ids, d) in enumerate(loaded_items):
        yt_id, ig_id, fb_id = ids["yt"], ids["ig"], ids["fb"]
        if not (yt_id or ig_id or fb_id or d.get("_published")):
            continue

        live_yt = yt_map.get(yt_id) if yt_id else None
        live_ig = fetch_ig_stats(ig_id, meta_token, diag, ig_by_id.get(ig_id) or ig_matches.get(idx)) if ig_id else None
        live_fb = fetch_fb_stats(fb_id, page_token, meta_token, diag, fb_by_id.get(fb_id) or fb_matches.get(idx)) if fb_id else None

        if not d.get("_published_at"):
            api_ts = (
                (live_yt or {}).get("published_at")
                or (live_ig or {}).get("published_at")
                or (live_fb or {}).get("published_at")
            )
            if api_ts:
                d["_published_at"] = api_ts
                p.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")

        age_days = round(raw_ages[idx], 2)
        yt_s = live_yt or {}
        ig_s = live_ig or {}
        fb_s = live_fb or {}
        total_views = int(yt_s.get("views", 0)) + int(ig_s.get("views", 0)) + int(fb_s.get("views", 0))
        total_likes = int(yt_s.get("likes", 0)) + int(ig_s.get("likes", 0)) + int(fb_s.get("likes", 0))
        eng_pct = round((total_likes / total_views) * 100, 2) if total_views > 0 else 0.0
        words = sum(len(b.get("narration", "").split()) for b in d.get("beats", []))

        if age_days >= MATURATION_DAYS:
            if not d.get("_week1_locked"):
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

            matured_records.append({
                "day": day_num,
                "lang": lang_code,
                "age_days": age_days,
                "topic": d.get("topic", ""),
                "title": d.get("yt_title") or d.get("title", ""),
                "word_count": words,
                "hook": (d.get("beats") or [{}])[0].get("narration", "")[:140],
                "total_views": total_views,
                "total_likes": total_likes,
                "engagement_pct": eng_pct,
                "youtube": yt_s,
                "instagram": ig_s,
                "facebook": fb_s,
            })
        else:
            maturing_records.append({
                "day": day_num,
                "lang": lang_code,
                "age_days": age_days,
                "topic": d.get("topic", ""),
                "title": d.get("yt_title") or d.get("title", ""),
                "word_count": words,
                "hook": (d.get("beats") or [{}])[0].get("narration", "")[:140],
                "total_views": total_views,
                "total_likes": total_likes,
                "engagement_pct": eng_pct,
                "youtube": yt_s,
                "instagram": ig_s,
                "facebook": fb_s,
            })

    existing_strategy = None
    if STRATEGY_PATH.exists():
        try:
            existing_strategy = json.load(open(STRATEGY_PATH, encoding="utf-8"))
        except Exception:
            existing_strategy = None

    should_recompute = mode == "force" or bool(newly_matured_labels) or existing_strategy is None
    if should_recompute:
        strategy = generate_upgraded_strategy(
            matured_records, maturing_records, provisional=(len(matured_records) == 0)
        )
    else:
        strategy = existing_strategy
        strategy["updated_at"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        strategy["matured_count"] = len(matured_records)
        strategy["maturing_count"] = len(maturing_records)
        strategy["matured_videos"] = sorted(
            matured_records, key=lambda x: (x["total_views"], x["total_likes"]), reverse=True
        )
        strategy["maturing_videos"] = maturing_records

    STRATEGY_PATH.write_text(json.dumps(strategy, indent=2, ensure_ascii=False), encoding="utf-8")

    if mode in {"force", "status"} or newly_matured_labels:
        _send_telegram(format_telegram_upgrade_report(strategy, newly_matured_labels, diag))

    return strategy


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["auto", "status", "force"], default="auto")
    args = parser.parse_args()
    run_week1_cycle(mode=args.mode)


if __name__ == "__main__":
    main()

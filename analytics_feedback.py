import argparse
import json
import os
import re
import time
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
ANALYTICS_PATH = OUT_DIR / "analytics.json"
SUMMARY_PATH = OUT_DIR / "performance_summary.json"
GRAPH_VERSION = "v21.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"


def _extract_yt_id(day_data: dict) -> str:
    if day_data.get("yt_video_id"):
        return str(day_data["yt_video_id"]).strip()
    url = str(day_data.get("yt_url") or "")
    m = re.search(r"shorts/([A-Za-z0-9_-]{6,})|[?&]v=([A-Za-z0-9_-]{6,})", url)
    return (m.group(1) or m.group(2)) if m else ""


def _refresh_yt_token() -> str:
    cid = os.environ.get("YT_CLIENT_ID", "").strip()
    csec = os.environ.get("YT_CLIENT_SECRET", "").strip()
    rtok = os.environ.get("YT_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rtok):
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
    except Exception as e:
        print(f"[Analytics] YT token refresh warning: {e}")
    return ""


def fetch_youtube_stats(video_ids: list[str], yt_token: str) -> dict[str, dict]:
    results = {}
    if not video_ids or not yt_token:
        return results
    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i:i + 50]
        try:
            r = requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={"part": "statistics", "id": ",".join(chunk)},
                headers={"Authorization": f"Bearer {yt_token}"},
                timeout=20,
            )
            if r.ok:
                for item in r.json().get("items", []):
                    vid = item.get("id", "")
                    stats = item.get("statistics", {})
                    results[vid] = {
                        "views": int(stats.get("viewCount", 0) or 0),
                        "likes": int(stats.get("likeCount", 0) or 0),
                        "comments": int(stats.get("commentCount", 0) or 0),
                    }
        except Exception as e:
            print(f"[Analytics] YT stats error: {e}")
    return results


def fetch_ig_stats(media_id: str, meta_token: str) -> dict | None:
    if not media_id or not meta_token:
        return None
    views = 0
    likes = 0
    comments = 0
    try:
        r = requests.get(
            f"{GRAPH_BASE}/{media_id}",
            params={"fields": "like_count,comments_count", "access_token": meta_token},
            timeout=20,
        )
        if r.ok:
            body = r.json()
            likes = int(body.get("like_count", 0) or 0)
            comments = int(body.get("comments_count", 0) or 0)
    except Exception as e:
        print(f"[Analytics] IG media warning ({media_id}): {e}")

    for metric_query in ("views,reach,saved,shares", "views"):
        try:
            ins = requests.get(
                f"{GRAPH_BASE}/{media_id}/insights",
                params={"metric": metric_query, "access_token": meta_token},
                timeout=20,
            )
            if ins.ok:
                for m_item in ins.json().get("data", []):
                    if m_item.get("name") == "views":
                        vals = m_item.get("values") or []
                        if vals:
                            views = int(vals[0].get("value", 0) or 0)
                break
        except Exception as e:
            print(f"[Analytics] IG insights warning ({media_id}): {e}")

    return {"views": views, "likes": likes, "comments": comments}


def fetch_fb_stats(reel_id: str, meta_token: str) -> dict | None:
    if not reel_id or not meta_token:
        return None
    views = 0
    likes = 0
    comments = 0
    try:
        r = requests.get(
            f"{GRAPH_BASE}/{reel_id}",
            params={"fields": "likes.summary(true),comments.summary(true)", "access_token": meta_token},
            timeout=20,
        )
        if r.ok:
            body = r.json()
            likes = int(((body.get("likes") or {}).get("summary") or {}).get("total_count", 0) or 0)
            comments = int(((body.get("comments") or {}).get("summary") or {}).get("total_count", 0) or 0)
    except Exception as e:
        print(f"[Analytics] FB engagement warning ({reel_id}): {e}")

    for metric_name in ("total_video_views", "blue_reels_play_count", "fb_reels_total_plays"):
        try:
            ins = requests.get(
                f"{GRAPH_BASE}/{reel_id}/video_insights",
                params={"metric": metric_name, "access_token": meta_token},
                timeout=20,
            )
            if ins.ok:
                for m_item in ins.json().get("data", []):
                    if m_item.get("name") == metric_name:
                        vals = m_item.get("values") or []
                        if vals and int(vals[0].get("value", 0) or 0) > 0:
                            views = int(vals[0].get("value", 0) or 0)
                if views > 0:
                    break
        except Exception as e:
            print(f"[Analytics] FB views warning ({reel_id}/{metric_name}): {e}")

    return {"views": views, "likes": likes, "comments": comments}


def build_performance_summary(records: list[dict]) -> dict:
    enriched = []
    for rec in records:
        yt = rec.get("youtube") or {}
        ig = rec.get("instagram") or {}
        fb = rec.get("facebook") or {}
        total_views = int(yt.get("views", 0)) + int(ig.get("views", 0)) + int(fb.get("views", 0))
        total_likes = int(yt.get("likes", 0)) + int(ig.get("likes", 0)) + int(fb.get("likes", 0))
        total_comments = int(yt.get("comments", 0)) + int(ig.get("comments", 0)) + int(fb.get("comments", 0))
        eng_rate = round((total_likes / total_views) * 100, 2) if total_views > 0 else 0.0
        words = sum(len(b.get("narration", "").split()) for b in rec.get("beats", []))
        enriched.append({
            "day": rec["day"],
            "topic": rec.get("topic", ""),
            "title": rec.get("title", ""),
            "total_views": total_views,
            "total_likes": total_likes,
            "total_comments": total_comments,
            "engagement_pct": eng_rate,
            "word_count": words,
            "hook": (rec.get("beats") or [{}])[0].get("narration", "")[:140],
            "top_tags": (rec.get("yt_tags") or [])[:6],
            "platforms": {"youtube": yt, "instagram": ig, "facebook": fb},
        })

    ranked = sorted(enriched, key=lambda x: (x["total_views"], x["total_likes"]), reverse=True)
    top_performers = ranked[:3]
    valid_words = [x["word_count"] for x in enriched if x["word_count"] > 0]
    avg_words = round(sum(valid_words) / len(valid_words)) if valid_words else 115

    preferred_words = (
        top_performers[0]["word_count"]
        if top_performers and top_performers[0]["word_count"] >= 70
        else max(105, min(135, avg_words))
    )

    winning_hooks = [x["hook"] for x in top_performers if x["hook"]]
    winning_tags = []
    for x in top_performers:
        for t in x.get("top_tags") or []:
            if t not in winning_tags:
                winning_tags.append(t)

    if top_performers:
        best = top_performers[0]
        guidance = (
            f"Top-performing video so far is Day {best['day']} ('{best['topic']}') with {best['total_views']} views and {best['total_likes']} likes. "
            f"Target around {preferred_words} words (7–8 beats) with a sharp, curiosity-driven opening hook similar to: \"{winning_hooks[0] if winning_hooks else 'surprising origin story'}\". "
            + (f"Prioritize high-performing tag themes like: {', '.join(winning_tags[:8])}." if winning_tags else "")
        )
    else:
        guidance = "No engagement metrics collected yet; keep scripts around 110–130 words (7–8 beats) with a strong curiosity hook in Beat 1."

    return {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "videos_tracked": len(enriched),
        "total_views_all": sum(x["total_views"] for x in enriched),
        "total_likes_all": sum(x["total_likes"] for x in enriched),
        "recommended_word_count": preferred_words,
        "top_performers": top_performers,
        "winning_tags": winning_tags[:12],
        "prompt_guidance": guidance.strip(),
        "all_videos": ranked,
    }


def format_telegram_stats(summary: dict, records: list[dict]) -> str:
    if not records:
        return "📊 Video Stats Report\nNo published videos found yet."

    yt_v = sum((r.get("youtube") or {}).get("views", 0) for r in records)
    yt_l = sum((r.get("youtube") or {}).get("likes", 0) for r in records)
    ig_v = sum((r.get("instagram") or {}).get("views", 0) for r in records)
    ig_l = sum((r.get("instagram") or {}).get("likes", 0) for r in records)
    fb_v = sum((r.get("facebook") or {}).get("views", 0) for r in records)
    fb_l = sum((r.get("facebook") or {}).get("likes", 0) for r in records)

    lines = [
        f"📊 Daily Video Stats ({len(records)} videos)",
        f"Total: {summary['total_views_all']:,} views | {summary['total_likes_all']:,} likes",
        f"• YouTube: {yt_v:,} views, {yt_l:,} likes",
        f"• Instagram: {ig_v:,} views, {ig_l:,} likes",
        f"• Facebook: {fb_v:,} views, {fb_l:,} likes",
        "",
        "Recent Videos:",
    ]

    for rec in sorted(records, key=lambda x: x["day"], reverse=True)[:7]:
        yt = rec.get("youtube") or {}
        ig = rec.get("instagram") or {}
        fb = rec.get("facebook") or {}
        topic = (rec.get("topic") or rec.get("title") or f"Day {rec['day']}")[:28]
        yt_txt = f"YT {yt.get('views', 0)}v/{yt.get('likes', 0)}♥" if rec.get("youtube") is not None else "YT —"
        ig_txt = f"IG {ig.get('views', 0)}v/{ig.get('likes', 0)}♥" if rec.get("instagram") is not None else "IG —"
        fb_txt = f"FB {fb.get('views', 0)}v/{fb.get('likes', 0)}♥" if rec.get("facebook") is not None else "FB —"
        lines.append(f"Day {rec['day']} ({topic}): {yt_txt} | {ig_txt} | {fb_txt}")

    return "\n".join(lines)[:3900]


def _send_telegram(text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[Analytics] Skipping Telegram send (missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID).")
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"},
            timeout=20,
        )
        if r.ok:
            print("[Analytics] Sent stats report to Telegram.")
        else:
            print(f"[Analytics] Telegram send HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        print(f"[Analytics] Telegram send warning: {e}")


def run_analytics(notify_tg: bool = True) -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    meta_token = os.environ.get("META_ACCESS_TOKEN", "").strip()
    yt_token = _refresh_yt_token()

    day_items = []
    yt_ids = []
    for p in sorted(OUT_DIR.glob("day*.json")):
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        if "day" not in d:
            continue
        yt_id = _extract_yt_id(d)
        if yt_id:
            yt_ids.append(yt_id)
        day_items.append((int(d["day"]), yt_id, d))

    yt_map = fetch_youtube_stats(yt_ids, yt_token)
    records = []
    for day_num, yt_id, d in day_items:
        ig_id = str(d.get("ig_media_id") or "").strip()
        fb_id = str(d.get("fb_reel_id") or "").strip()
        if not (yt_id or ig_id or fb_id or d.get("_published")):
            continue

        records.append({
            "day": day_num,
            "topic": d.get("topic", ""),
            "title": d.get("yt_title") or d.get("title", ""),
            "beats": d.get("beats", []),
            "yt_tags": d.get("yt_tags", []),
            "youtube": yt_map.get(yt_id) if yt_id else None,
            "instagram": fetch_ig_stats(ig_id, meta_token) if ig_id else None,
            "facebook": fetch_fb_stats(fb_id, meta_token) if fb_id else None,
        })

    history = []
    if ANALYTICS_PATH.exists():
        try:
            history = json.load(open(ANALYTICS_PATH, encoding="utf-8"))
        except Exception:
            history = []

    history.append({
        "collected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "metrics": records,
    })
    ANALYTICS_PATH.write_text(json.dumps(history[-60:], indent=2, ensure_ascii=False), encoding="utf-8")

    summary = build_performance_summary(records)
    SUMMARY_PATH.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[Analytics] Collected metrics for {len(records)} videos -> {SUMMARY_PATH}")
    print(f"[Analytics] Guidance: {summary['prompt_guidance']}")

    if notify_tg:
        _send_telegram(format_telegram_stats(summary, records))

    return summary


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-tg", action="store_true", help="Do not send Telegram message")
    args = parser.parse_args()
    run_analytics(notify_tg=not args.no_tg)


if __name__ == "__main__":
    main()

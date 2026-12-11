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


def _parse_iso_utc(ts: str) -> datetime.datetime | None:
    if not ts:
        return None
    try:
        clean = ts.strip().replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def _video_age_days(day_data: dict, file_path: Path, now_utc: datetime.datetime) -> float:
    pub_dt = _parse_iso_utc(str(day_data.get("_published_at") or ""))
    if pub_dt is None:
        gen_date = str(day_data.get("_generated_date") or "").strip()
        if gen_date:
            pub_dt = _parse_iso_utc(f"{gen_date}T03:30:00+00:00")
    if pub_dt is None and file_path.exists():
        pub_dt = datetime.datetime.fromtimestamp(file_path.stat().st_mtime, tz=datetime.timezone.utc)
    if pub_dt is None:
        return 0.0
    return max(0.0, (now_utc - pub_dt).total_seconds() / 86400.0)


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
    saves = 0
    shares = 0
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
                    name = m_item.get("name")
                    vals = m_item.get("values") or []
                    val = int(vals[0].get("value", 0) or 0) if vals else 0
                    if name == "views":
                        views = val
                    elif name == "saved":
                        saves = val
                    elif name == "shares":
                        shares = val
                break
        except Exception as e:
            print(f"[Analytics] IG insights warning ({media_id}): {e}")

    return {"views": views, "likes": likes, "comments": comments, "saves": saves, "shares": shares}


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
                    print(f"[Strategy] Analyzed 1-week cohort via Gemini ({model_name})")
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
                    print(f"[Strategy] Analyzed 1-week cohort via Groq ({model_name})")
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
            "topic": best["topic"] if best else "N/A",
            "title": best["title"] if best else "Waiting for first 7-day video",
            "week1_views": best["total_views"] if best else 0,
            "week1_likes": best["total_likes"] if best else 0,
            "why_it_won": "Highest 7-day combined views and engagement across platforms." if best else "Collecting 7-day baseline data.",
        },
        "target_audience": {
            "primary_demographic": "Curious tech, science, and everyday-history enthusiasts aged 18–34 on mobile feeds",
            "core_interests": ["hidden history of everyday inventions", "applied physics & engineering", "surprising origin stories"],
            "curiosity_triggers": ["counterintuitive origin facts", "accidental discoveries", "how everyday objects actually work"],
            "platform_fit": "High completion on punchy 45–55s vertical stories with bold visual contrast in the first 3 seconds",
        },
        "script_upgrades": {
            "target_word_count": 120,
            "beat_count": 8,
            "hook_formula": "Open with a bold contradiction or surprising year/fact in under 12 words before naming the invention.",
            "storytelling_structure": "Hook -> Accidental/Origin Turning Point -> Real Science Mechanism -> Surprising Modern Impact -> Loop Ending",
            "prompt_guidance": "Write 115–130 words across 8 crisp beats. Open with a pattern-interrupt hook, explain the exact science mechanism clearly, and end with a memorable loop back to the opening.",
        },
        "tag_upgrades": {
            "yt_tags": [
                "science shorts", "how things work", "everyday inventions", "did you know science",
                "hidden history", "engineering explained", "science facts", "invention story",
                "technology history", "curious minds", "stem facts", "daily science"
            ],
            "yt_hashtags": ["#shorts", "#science", "#history", "#facts", "#didyouknow", "#engineering", "#technology", "#howthingswork"],
            "ig_hashtags": [
                "#sciencefacts", "#didyouknow", "#engineering", "#technology", "#historyfacts",
                "#howthingswork", "#inventions", "#curiosity", "#stem", "#mindblown",
                "#learnontiktok", "#reelsscience", "#everydayscience", "#techhistory"
            ],
            "fb_hashtags": [
                "#ScienceFacts", "#DidYouKnow", "#HowThingsWork", "#Inventions",
                "#HistoryFacts", "#Engineering", "#Technology", "#DailyScience"
            ],
        },
        "video_quality_upgrades": {
            "tts_voice": "en-US-AndrewNeural",
            "tts_rate": "+3%",
            "music_volume": 0.14,
            "words_per_caption": 2,
            "caption_font_size": 68,
            "zoom_speed": 0.0016,
            "prefer_stock_video_ratio": 0.75,
        },
        "matured_videos": ranked,
        "maturing_videos": maturing,
    }


def generate_upgraded_strategy(matured: list[dict], maturing: list[dict]) -> dict:
    base = _default_strategy(matured, maturing)
    if not matured:
        return base

    compact_cohort = [
        {
            "day": m["day"],
            "topic": m["topic"],
            "title": m["title"],
            "word_count": m["word_count"],
            "beat_count": m["beat_count"],
            "hook": m["hook"],
            "tags_used": m["yt_tags"][:10],
            "week1_views": m["total_views"],
            "week1_likes": m["total_likes"],
            "week1_comments": m["total_comments"],
            "engagement_pct": m["engagement_pct"],
            "youtube": m["youtube"],
            "instagram": m["instagram"],
            "facebook": m["facebook"],
        }
        for m in base["matured_videos"]
    ]

    prompt = f"""You are a Short-Form Video Growth Strategist & Production Engineer for a Daily Science & Invention channel on YouTube Shorts, Instagram Reels, and Facebook Reels.

Analyze ONLY these 7-day-matured videos (each measured at 1 full week post-publish):
{json.dumps(compact_cohort, indent=2, ensure_ascii=False)}

TASK:
1. Identify the #1 Best Video from the 7-day cohort and explain specifically why its hook, topic, pacing, and platform resonance outperformed the rest.
2. Define the exact Target Audience based on which topics/hooks earned the highest 1-week views, likes, and engagement rate.
3. Upgrade the content formula (word count, beat count, hook formula, storytelling structure) to maximize retention and shares.
4. Upgrade the SEO tags & hashtags for YouTube Shorts, Instagram Reels, and Facebook Reels (removing weak tags and doubling down on high-discovery clusters).
5. Tune the video rendering quality parameters within safe bounds:
   - "tts_voice": "en-US-AndrewNeural" or "en-US-BrianNeural"
   - "tts_rate": between "+0%" and "+6%"
   - "music_volume": float between 0.11 and 0.18
   - "words_per_caption": integer 2 or 3 (2 = faster kinetic captions)
   - "caption_font_size": integer between 64 and 74
   - "zoom_speed": float between 0.0012 and 0.0020
   - "prefer_stock_video_ratio": float between 0.50 and 0.85

Return ONLY valid JSON matching this exact schema:
{{
  "best_video": {{
    "day": 1,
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
  "tag_upgrades": {{
    "yt_tags": ["tag1", "tag2"],
    "yt_hashtags": ["#shorts", "#science"],
    "ig_hashtags": ["#sciencefacts", "#didyouknow"],
    "fb_hashtags": ["#ScienceFacts", "#DidYouKnow"]
  }},
  "video_quality_upgrades": {{
    "tts_voice": "en-US-AndrewNeural",
    "tts_rate": "+3%",
    "music_volume": 0.14,
    "words_per_caption": 2,
    "caption_font_size": 68,
    "zoom_speed": 0.0016,
    "prefer_stock_video_ratio": 0.75
  }}
}}"""

    llm_out = _call_strategy_llm(prompt)
    if not llm_out:
        return base

    # Merge validated LLM upgrades onto base defaults
    if isinstance(llm_out.get("best_video"), dict):
        base["best_video"].update(llm_out["best_video"])
    if isinstance(llm_out.get("target_audience"), dict):
        base["target_audience"].update(llm_out["target_audience"])
    if isinstance(llm_out.get("script_upgrades"), dict):
        su = llm_out["script_upgrades"]
        base["script_upgrades"].update(su)
        wc = int(base["script_upgrades"].get("target_word_count", 120) or 120)
        base["script_upgrades"]["target_word_count"] = max(95, min(145, wc))
        bc = int(base["script_upgrades"].get("beat_count", 8) or 8)
        base["script_upgrades"]["beat_count"] = max(6, min(9, bc))
    if isinstance(llm_out.get("tag_upgrades"), dict):
        for k in ("yt_tags", "yt_hashtags", "ig_hashtags", "fb_hashtags"):
            if isinstance(llm_out["tag_upgrades"].get(k), list) and llm_out["tag_upgrades"][k]:
                base["tag_upgrades"][k] = llm_out["tag_upgrades"][k][:16]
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
            base["video_quality_upgrades"]["caption_font_size"] = max(60, min(76, int(vq["caption_font_size"])))
        if isinstance(vq.get("zoom_speed"), (int, float)):
            base["video_quality_upgrades"]["zoom_speed"] = max(0.0010, min(0.0022, float(vq["zoom_speed"])))
        if isinstance(vq.get("prefer_stock_video_ratio"), (int, float)):
            base["video_quality_upgrades"]["prefer_stock_video_ratio"] = max(0.4, min(0.9, float(vq["prefer_stock_video_ratio"])))

    return base


def format_telegram_upgrade_report(strategy: dict, newly_matured_days: list[int]) -> str:
    matured = strategy.get("matured_videos") or []
    maturing = strategy.get("maturing_videos") or []
    best = strategy.get("best_video") or {}
    aud = strategy.get("target_audience") or {}
    su = strategy.get("script_upgrades") or {}
    vq = strategy.get("video_quality_upgrades") or {}

    header_note = (
        f"🆕 Newly reached 1-week mark: {', '.join(f'Day {d}' for d in newly_matured_days)}"
        if newly_matured_days
        else "📋 1-Week Cohort Status Check"
    )

    lines = [
        "📈 1-Week Performance & Content Upgrade Report",
        header_note,
        f"Matured (≥7d): {len(matured)} videos | Maturing (<7d): {len(maturing)} videos",
        "",
    ]

    if best.get("day"):
        lines.extend([
            f"🏆 Best 1-Week Video: Day {best['day']} — {best.get('title', best.get('topic', ''))}",
            f"   Stats: {best.get('week1_views', 0):,} views | {best.get('week1_likes', 0):,} likes",
            f"   Why it won: {best.get('why_it_won', '')[:180]}",
            "",
        ])

    if matured:
        lines.append("📊 1-Week Leaderboard (YT / IG / FB):")
        for m in matured[:6]:
            yt = m.get("youtube") or {}
            ig = m.get("instagram") or {}
            fb = m.get("facebook") or {}
            lines.append(
                f"• Day {m['day']} ({m['topic'][:20]}): "
                f"YT {yt.get('views', 0)}v/{yt.get('likes', 0)}♥ | "
                f"IG {ig.get('views', 0)}v/{ig.get('likes', 0)}♥ | "
                f"FB {fb.get('views', 0)}v/{fb.get('likes', 0)}♥"
            )
        lines.append("")

    if maturing:
        waiting_str = ", ".join(
            f"Day {x['day']} ({max(0.1, round(MATURATION_DAYS - x['age_days'], 1))}d left)"
            for x in maturing[:6]
        )
        lines.append(f"⏳ Waiting for 7-day window: {waiting_str}")
        lines.append("")

    lines.extend([
        f"🎯 Target Audience: {aud.get('primary_demographic', '')[:180]}",
        f"   Triggers: {', '.join((aud.get('curiosity_triggers') or [])[:3])}",
        "",
        "⚙️ Applied Upgrades for Next Video:",
        f"• Script: ~{su.get('target_word_count', 120)} words, {su.get('beat_count', 8)} beats",
        f"• Hook: {su.get('hook_formula', '')[:140]}",
        f"• Quality: {vq.get('tts_voice')} ({vq.get('tts_rate')}), {vq.get('words_per_caption')}-word captions ({vq.get('caption_font_size')}px), {int(vq.get('prefer_stock_video_ratio', 0.75)*100)}% motion B-roll",
    ])

    return "\n".join(lines)[:3950]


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
            print("[Analytics] Sent 1-week upgrade report to Telegram.")
        else:
            print(f"[Analytics] Telegram send HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        print(f"[Analytics] Telegram send warning: {e}")


def run_week1_cycle(mode: str = "auto") -> dict:
    """
    mode='auto'   -> Lock any newly matured >=7d videos; ONLY run LLM upgrade & TG report if new 7d videos matured.
    mode='status' -> Lock any newly matured >=7d videos and send TG status report without re-running LLM unless needed.
    mode='force'  -> Lock any newly matured >=7d videos, force full LLM cohort upgrade, and send TG upgrade report.
    """
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    meta_token = os.environ.get("META_ACCESS_TOKEN", "").strip()
    yt_token = _refresh_yt_token()

    loaded_days = []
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
        loaded_days.append((p, int(d["day"]), yt_id, d))

    yt_map = fetch_youtube_stats(yt_ids, yt_token)

    matured_records = []
    maturing_records = []
    newly_matured_days = []

    for p, day_num, yt_id, d in loaded_days:
        ig_id = str(d.get("ig_media_id") or "").strip()
        fb_id = str(d.get("fb_reel_id") or "").strip()
        if not (yt_id or ig_id or fb_id or d.get("_published")):
            continue

        age_days = round(_video_age_days(d, p, now_utc), 2)
        live_yt = yt_map.get(yt_id) if yt_id else None
        live_ig = fetch_ig_stats(ig_id, meta_token) if ig_id else None
        live_fb = fetch_fb_stats(fb_id, meta_token) if fb_id else None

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
                newly_matured_days.append(day_num)
                print(f"[Week1] Locked 1-week benchmark for Day {day_num} (age={age_days}d)")

            w1 = d.get("week1_stats") or {}
            yt_s = w1.get("youtube") or live_yt or {}
            ig_s = w1.get("instagram") or live_ig or {}
            fb_s = w1.get("facebook") or live_fb or {}

            total_views = int(yt_s.get("views", 0)) + int(ig_s.get("views", 0)) + int(fb_s.get("views", 0))
            total_likes = int(yt_s.get("likes", 0)) + int(ig_s.get("likes", 0)) + int(fb_s.get("likes", 0))
            total_comments = int(yt_s.get("comments", 0)) + int(ig_s.get("comments", 0)) + int(fb_s.get("comments", 0))
            eng_pct = round((total_likes / total_views) * 100, 2) if total_views > 0 else 0.0
            words = sum(len(b.get("narration", "").split()) for b in d.get("beats", []))

            matured_records.append({
                "day": day_num,
                "age_days": age_days,
                "topic": d.get("topic", ""),
                "title": d.get("yt_title") or d.get("title", ""),
                "word_count": words,
                "beat_count": len(d.get("beats", [])),
                "hook": (d.get("beats") or [{}])[0].get("narration", "")[:140],
                "yt_tags": d.get("yt_tags", []),
                "total_views": total_views,
                "total_likes": total_likes,
                "total_comments": total_comments,
                "engagement_pct": eng_pct,
                "youtube": yt_s,
                "instagram": ig_s,
                "facebook": fb_s,
            })
        else:
            maturing_records.append({
                "day": day_num,
                "age_days": age_days,
                "topic": d.get("topic", ""),
                "title": d.get("yt_title") or d.get("title", ""),
                "youtube": live_yt,
                "instagram": live_ig,
                "facebook": live_fb,
            })

    # Save ledger snapshot
    history = []
    if ANALYTICS_PATH.exists():
        try:
            history = json.load(open(ANALYTICS_PATH, encoding="utf-8"))
        except Exception:
            history = []
    history.append({
        "collected_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "matured_count": len(matured_records),
        "maturing_count": len(maturing_records),
        "matured": matured_records,
        "maturing": maturing_records,
    })
    ANALYTICS_PATH.write_text(json.dumps(history[-60:], indent=2, ensure_ascii=False), encoding="utf-8")

    existing_strategy = None
    if STRATEGY_PATH.exists():
        try:
            existing_strategy = json.load(open(STRATEGY_PATH, encoding="utf-8"))
        except Exception:
            existing_strategy = None

    should_recompute_llm = (
        mode == "force"
        or bool(newly_matured_days)
        or existing_strategy is None
    )

    if should_recompute_llm:
        strategy = generate_upgraded_strategy(matured_records, maturing_records)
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
    print(
        f"[Week1] Matured={len(matured_records)} (new={newly_matured_days}), "
        f"Maturing={len(maturing_records)}, Upgraded={should_recompute_llm}"
    )

    if mode in {"force", "status"} or newly_matured_days:
        _send_telegram(format_telegram_upgrade_report(strategy, newly_matured_days))
    else:
        print("[Week1] No videos reached the 7-day mark today; skipping daily Telegram spam.")

    return strategy


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["auto", "status", "force"], default="auto")
    args = parser.parse_args()
    run_week1_cycle(mode=args.mode)


if __name__ == "__main__":
    main()

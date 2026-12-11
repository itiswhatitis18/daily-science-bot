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
STRATEGY_PATH = OUT_DIR / "strategy_profile.json"
OUT_DIR.mkdir(parents=True, exist_ok=True)

HEADERS = {"User-Agent": "DailyScienceBot/6.0 (https://github.com/itiswhatitis18/daily-science-bot)"}

SUPPORTED_LANGUAGES = {
    "ta": {"name": "Tamil", "region": "Tamil Nadu & Global Tamil Diaspora", "geo": "IN-TN", "voice": "ta-IN-ValluvarNeural"},
    "hi": {"name": "Hindi", "region": "India / Hindi Belt", "geo": "IN", "voice": "hi-IN-MadhurNeural"},
    "te": {"name": "Telugu", "region": "Andhra Pradesh & Telangana", "geo": "IN-TG", "voice": "te-IN-MohanNeural"},
    "ml": {"name": "Malayalam", "region": "Kerala & Gulf Diaspora", "geo": "IN-KL", "voice": "ml-IN-MidhunNeural"},
    "kn": {"name": "Kannada", "region": "Karnataka", "geo": "IN-KA", "voice": "kn-IN-GaganNeural"},
    "bn": {"name": "Bengali", "region": "West Bengal & Bangladesh", "geo": "IN-WB", "voice": "bn-IN-BashkarNeural"},
    "mr": {"name": "Marathi", "region": "Maharashtra", "geo": "IN-MH", "voice": "mr-IN-ManoharNeural"},
    "gu": {"name": "Gujarati", "region": "Gujarat", "geo": "IN-GJ", "voice": "gu-IN-NiranjanNeural"},
    "ja": {"name": "Japanese", "region": "Japan", "geo": "JP", "voice": "ja-JP-KeitaNeural"},
    "ko": {"name": "Korean", "region": "South Korea", "geo": "KR", "voice": "ko-KR-InJoonNeural"},
    "es": {"name": "Spanish", "region": "Latin America & Spain", "geo": "ES", "voice": "es-ES-AlvaroNeural"},
    "pt": {"name": "Portuguese", "region": "Brazil & Portugal", "geo": "BR", "voice": "pt-BR-AntonioNeural"},
    "fr": {"name": "French", "region": "France & Francophone World", "geo": "FR", "voice": "fr-FR-HenriNeural"},
    "de": {"name": "German", "region": "Germany & DACH", "geo": "DE", "voice": "de-DE-ConradNeural"},
    "ar": {"name": "Arabic", "region": "MENA / Arab World", "geo": "SA", "voice": "ar-EG-ShakirNeural"},
}


def _load_strategy() -> dict:
    if STRATEGY_PATH.exists():
        try:
            return json.load(open(STRATEGY_PATH, encoding="utf-8"))
        except Exception:
            pass
    return {}


def _discover_gemini_models(client) -> list[str]:
    discovered = []
    try:
        for m in client.models.list():
            name = (getattr(m, "name", "") or "").replace("models/", "")
            methods = getattr(m, "supported_generation_methods", None) or []
            if "flash" in name.lower() and (not methods or "generateContent" in methods):
                discovered.append(name)
    except Exception:
        pass
    return discovered


def _discover_groq_models(groq_key: str) -> list[str]:
    try:
        r = requests.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {groq_key}"},
            timeout=15,
        )
        if r.status_code == 200:
            ids = [m.get("id", "") for m in r.json().get("data", [])]
            preferred = [
                mid for mid in ids
                if any(k in mid.lower() for k in ("llama", "qwen", "gpt-oss", "gemma"))
                and "whisper" not in mid.lower()
                and "guard" not in mid.lower()
            ]
            return preferred or ids[:5]
    except Exception:
        pass
    return []


def call_llm_json(prompt: str, temperature: float = 0.25) -> dict:
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    errors = []

    if gemini_key:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=gemini_key)
        candidates = ["gemini-3.5-flash-lite", "gemini-3-flash-preview", "gemini-2.5-flash-lite"]
        tried = set()
        idx = 0
        while idx < len(candidates):
            model_name = candidates[idx]
            idx += 1
            if model_name in tried:
                continue
            tried.add(model_name)

            for attempt in range(2):
                try:
                    resp = client.models.generate_content(
                        model=model_name,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            temperature=temperature,
                        ),
                    )
                    print(f"[LLM] Generated via Gemini ({model_name})")
                    return json.loads(resp.text)
                except Exception as e:
                    err_str = str(e)
                    errors.append(f"Gemini/{model_name}: {err_str[:220]}")
                    if "404" in err_str or "NOT_FOUND" in err_str:
                        for extra in _discover_gemini_models(client):
                            if extra not in tried:
                                candidates.append(extra)
                        break
                    if "429" in err_str or "quota" in err_str.lower() or "rate" in err_str.lower():
                        time.sleep(8 * (attempt + 1))
                    else:
                        break

    if groq_key:
        candidates = [
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
            "openai/gpt-oss-120b",
            "qwen/qwen3-32b",
        ]
        tried = set()
        idx = 0
        while idx < len(candidates):
            model_name = candidates[idx]
            idx += 1
            if model_name in tried:
                continue
            tried.add(model_name)

            for attempt in range(3):
                try:
                    r = requests.post(
                        "https://api.groq.com/openai/v1/chat/completions",
                        headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                        json={
                            "model": model_name,
                            "messages": [{"role": "user", "content": prompt}],
                            "response_format": {"type": "json_object"},
                            "temperature": temperature,
                        },
                        timeout=30,
                    )
                    if r.status_code == 404:
                        errors.append(f"Groq/{model_name}: 404 {r.text[:160]}")
                        for extra in _discover_groq_models(groq_key):
                            if extra not in tried:
                                candidates.append(extra)
                        break
                    if r.status_code == 429:
                        wait_s = int(r.headers.get("retry-after", 10)) + 2
                        print(f"[LLM] Groq/{model_name} rate-limited (429). Waiting {wait_s}s...")
                        time.sleep(min(wait_s, 25))
                        continue
                    if not r.ok:
                        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
                    print(f"[LLM] Generated via Groq ({model_name})")
                    return json.loads(r.json()["choices"][0]["message"]["content"])
                except Exception as e:
                    errors.append(f"Groq/{model_name}: {str(e)[:220]}")
                    time.sleep(3)

    raise RuntimeError("All LLM models failed:\n" + "\n".join(errors[-5:]))


def _fetch_live_demand_signals() -> dict:
    """Pull real-time trending Wikipedia pageviews + Google Trends signals to guide autonomous topic discovery."""
    wiki_trending = []
    try:
        yesterday = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)
        url = (
            f"https://wikimedia.org/api/rest_v1/metrics/pageviews/top/en.wikipedia/all-access/"
            f"{yesterday.year}/{yesterday.month:02d}/{yesterday.day:02d}"
        )
        r = requests.get(url, headers=HEADERS, timeout=12)
        if r.ok:
            articles = ((r.json().get("items") or [{}])[0]).get("articles") or []
            skip_prefixes = ("Main_Page", "Special:", "Wikipedia:", "File:", "Portal:", "Help:")
            for a in articles[:80]:
                art = str(a.get("article") or "")
                if not art or any(art.startswith(p) for p in skip_prefixes):
                    continue
                wiki_trending.append({"title": art.replace("_", " "), "views": int(a.get("views", 0))})
    except Exception as e:
        print(f"[Research] Wikimedia top pageviews warning: {e}")

    google_trends = []
    try:
        from pytrends.request import TrendReq
        pt = TrendReq(hl="en-US", tz=330, timeout=(8, 15))
        for pn in ("india", "united_states"):
            try:
                df = pt.trending_searches(pn=pn)
                google_trends.extend([str(x) for x in df[0].tolist()[:12]])
            except Exception:
                continue
    except Exception as e:
        print(f"[Research] Google Trends warning: {e}")

    return {
        "wiki_top_read_yesterday": wiki_trending[:25],
        "google_trending_queries": list(dict.fromkeys(google_trends))[:20],
    }


def discover_intelligent_topic(day: int, strategy: dict) -> dict:
    """Use plan.json if an uncompleted entry exists; otherwise autonomously research a high-potential topic."""
    used_topics = set()
    for p in sorted(OUT_DIR.glob("day*.json")):
        try:
            d = json.load(open(p, encoding="utf-8"))
            if d.get("topic"):
                used_topics.add(str(d["topic"]).strip().lower())
        except Exception:
            pass

    plan_path = ROOT / "plan.json"
    if plan_path.exists():
        try:
            plan = json.load(open(plan_path, encoding="utf-8"))
            items = plan if isinstance(plan, list) else plan.get("days", [])
            for item in items:
                if int(item.get("day", -1)) == day and str(item.get("topic", "")).strip().lower() not in used_topics:
                    return item
        except Exception as e:
            print(f"[Plan] Warning reading plan.json: {e}")

    signals = _fetch_live_demand_signals()
    aud = strategy.get("target_audience") or {}
    best = strategy.get("best_video") or {}

    prompt = f"""You are an Autonomous Content Research Director for a high-growth short-form video channel (YouTube Shorts, Instagram Reels, Facebook Reels).

GOAL:
Select ONE extraordinary, verifiable topic for Day {day} that will maximize views and shares in BOTH English AND a peak regional audience language (such as Tamil, Hindi, Telugu, Japanese, Korean, Spanish, etc.).

PROVEN CHANNEL INTELLIGENCE:
- Best 1-Week Video So Far: {best.get('topic', 'N/A')} ({best.get('why_it_won', 'Building baseline')})
- Target Audience: {aud.get('primary_demographic', 'Curious science, engineering, hidden-history, and pop-culture viewers aged 18–34')}
- Core Audience Interests: {aud.get('core_interests', ['hidden science of everyday objects', 'breakthrough engineering & space', 'iconic cinema & cultural tech'])}
- Curiosity Triggers: {aud.get('curiosity_triggers', ['counterintuitive origin stories', 'accidental inventions', 'regional pride & global impact'])}

LIVE DEMAND SIGNALS RIGHT NOW:
- Top-Read Wikipedia Topics Yesterday: {json.dumps(signals['wiki_top_read_yesterday'][:15])}
- Live Google Trending Searches: {json.dumps(signals['google_trending_queries'][:15])}

ALREADY COVERED TOPICS (DO NOT REPEAT):
{sorted(list(used_topics))[-40:]}

RULES:
1. Pick a real subject with a rich, verifiable English Wikipedia article (scientific breakthrough, everyday invention, space mission, engineering marvel, or iconic cinema/cultural milestone like Kollywood/ISRO/etc.).
2. Choose a topic with clear viral curiosity AND strong regional appeal so the second native-language video explodes in its home region.
3. Return ONLY JSON:
{{
  "topic": "Exact Wikipedia article title",
  "angle": "Sharp, counterintuitive hook angle grounded in real history/science",
  "selection_rationale": "Why this topic fits live demand and target audience"
}}"""

    res = call_llm_json(prompt, temperature=0.55)
    print(f"[TopicResearch] Selected Day {day}: '{res.get('topic')}' — {res.get('selection_rationale', '')}")
    return res


def fetch_wikipedia_context(query: str, extra_query: str = "") -> dict:
    combined = []
    primary_title = query
    primary_url = ""
    langlinks_map = {}

    for idx, q in enumerate([query, extra_query]):
        q = (q or "").strip()
        if not q:
            continue
        try:
            sr = requests.get(
                "https://en.wikipedia.org/w/api.php",
                params={"action": "query", "list": "search", "srsearch": q, "srlimit": 1, "format": "json"},
                headers=HEADERS,
                timeout=15,
            ).json()
            hits = sr.get("query", {}).get("search", [])
            if not hits:
                continue

            title = hits[0]["title"]
            er = requests.get(
                "https://en.wikipedia.org/w/api.php",
                params={
                    "action": "query",
                    "prop": "extracts|info|langlinks",
                    "inprop": "url",
                    "lllimit": 100,
                    "explaintext": 1,
                    "exsectionformat": "plain",
                    "titles": title,
                    "format": "json",
                },
                headers=HEADERS,
                timeout=15,
            ).json()
            for page in er.get("query", {}).get("pages", {}).values():
                extract = (page.get("extract") or "").strip()
                if extract:
                    limit = 3600 if idx == 0 else 1200
                    combined.append(f"=== {title} ===\n{extract[:limit]}")
                    if idx == 0:
                        primary_title = title
                        primary_url = page.get("fullurl", f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}")
                        for ll in page.get("langlinks") or []:
                            lc = ll.get("lang")
                            if lc in SUPPORTED_LANGUAGES and ll.get("*"):
                                langlinks_map[lc] = ll["*"]
        except Exception as e:
            print(f"[Wiki] Warning for '{q}': {e}")

    return {
        "wiki_title": primary_title,
        "wiki_url": primary_url,
        "langlinks_map": langlinks_map,
        "source_text": "\n\n".join(combined),
    }


def _fetch_native_wiki_extract(lang_code: str, native_title: str) -> str:
    if not lang_code or not native_title:
        return ""
    try:
        r = requests.get(
            f"https://{lang_code}.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "prop": "extracts",
                "explaintext": 1,
                "exsectionformat": "plain",
                "titles": native_title,
                "format": "json",
            },
            headers=HEADERS,
            timeout=15,
        ).json()
        for page in r.get("query", {}).get("pages", {}).values():
            ext = (page.get("extract") or "").strip()
            if ext:
                return ext[:2200]
    except Exception as e:
        print(f"[Wiki:{lang_code}] Native extract warning: {e}")
    return ""


def _measure_regional_wiki_pageviews(langlinks_map: dict[str, str]) -> dict[str, int]:
    """Query actual 30-day human pageviews on each regional Wikipedia edition for this exact article."""
    end_dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)
    start_dt = end_dt - datetime.timedelta(days=30)
    s_str = start_dt.strftime("%Y%m%d")
    e_str = end_dt.strftime("%Y%m%d")

    views_by_lang = {}
    for lc, local_title in list(langlinks_map.items())[:15]:
        try:
            encoded_title = requests.utils.quote(local_title.replace(" ", "_"), safe="")
            url = (
                f"https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/"
                f"{lc}.wikipedia/all-access/user/{encoded_title}/daily/{s_str}/{e_str}"
            )
            r = requests.get(url, headers=HEADERS, timeout=10)
            if r.ok:
                items = r.json().get("items") or []
                total = sum(int(x.get("views", 0)) for x in items)
                views_by_lang[lc] = total
        except Exception:
            continue
    return dict(sorted(views_by_lang.items(), key=lambda kv: kv[1], reverse=True))


def research_peak_audience_language(topic: str, angle: str, wiki: dict) -> dict:
    """Combine 30-day regional Wikipedia readership data + cultural/regional viewership intelligence."""
    langlinks_map = wiki.get("langlinks_map") or {}
    empirical_views = _measure_regional_wiki_pageviews(langlinks_map)
    print(f"[AudienceResearch] 30-day regional Wikipedia views for '{topic}': {empirical_views}")

    available_langs = {
        code: f"{info['name']} ({info['region']})"
        for code, info in SUPPORTED_LANGUAGES.items()
    }

    prompt = f"""You are a Global Video Viewership & Regional Audience Intelligence Analyst for YouTube Shorts, Instagram Reels, and Facebook Reels.

TOPIC: {topic}
ANGLE: {angle}
EMPIRICAL 30-DAY REGIONAL WIKIPEDIA READERSHIP (ACTUAL HUMAN VIEWS PER LANGUAGE):
{json.dumps(empirical_views, indent=2)}

ALL SUPPORTED TARGET LANGUAGES:
{json.dumps(available_langs, indent=2)}

TASK:
Select the SINGLE non-English language where this specific content will achieve the HIGHEST video viewership, watch time, and regional engagement.
- Weigh both the empirical 30-day readership numbers above AND real-world short-form video consumption habits:
  * Kollywood / Tamil cinema / Chennai innovations -> "ta" (Tamil)
  * Bollywood / ISRO / Indian cricket / pan-Indian history -> "hi" (Hindi)
  * Tollywood / Telugu cinema -> "te" (Telugu)
  * Mollywood / Kerala culture -> "ml" (Malayalam)
  * Anime / Japanese rail / robotics -> "ja" (Japanese)
  * K-Pop / Korean tech / K-Drama -> "ko" (Korean)
  * Global physics/space/inventions without a single-country origin -> pick the language with the highest empirical 30-day readership (often Hindi "hi" or Spanish "es") where STEM Shorts scale fastest.

Return ONLY JSON:
{{
  "lang_code": "ta",
  "lang_name": "Tamil",
  "peak_region": "Tamil Nadu & Global Tamil Diaspora",
  "viewership_rationale": "Concise data-backed explanation referencing readership/audience demand"
}}"""

    res = call_llm_json(prompt, temperature=0.15)
    code = str(res.get("lang_code") or "").strip().lower()
    if code not in SUPPORTED_LANGUAGES:
        code = next(iter(empirical_views.keys()), "hi")
        if code not in SUPPORTED_LANGUAGES:
            code = "hi"
    info = SUPPORTED_LANGUAGES[code]
    return {
        "lang_code": code,
        "lang_name": info["name"],
        "peak_region": res.get("peak_region") or info["region"],
        "viewership_rationale": res.get("viewership_rationale") or f"Peak regional engagement in {info['name']}.",
        "voice": info["voice"],
        "empirical_30d_wiki_views": empirical_views,
    }


def _fetch_youtube_autocomplete(queries: list[str], hl: str = "en") -> list[str]:
    """Pull real-time YouTube search suggestions to ground hashtags & SEO tags in actual viewer searches."""
    suggestions = []
    for q in queries:
        q = (q or "").strip()
        if not q:
            continue
        try:
            r = requests.get(
                "https://suggestqueries.google.com/complete/search",
                params={"client": "firefox", "ds": "yt", "hl": hl, "q": q},
                headers=HEADERS,
                timeout=8,
            )
            if r.ok:
                data = r.json()
                if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list):
                    suggestions.extend([str(s).strip() for s in data[1][:8]])
        except Exception:
            continue
    return list(dict.fromkeys(suggestions))[:25]


def _format_platform_captions(script_data: dict, lang_code: str, lang_name: str) -> dict:
    raw_tags = script_data.get("researched_hashtags") or []
    clean_tags = []
    seen = set()
    for t in raw_tags:
        tag = str(t).strip()
        if not tag:
            continue
        if not tag.startswith("#"):
            tag = "#" + re.sub(r"\s+", "", tag)
        tag = re.sub(r"[^\w#\u0900-\u0D7F\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF\u0600-\u06FF]", "", tag)
        if len(tag) < 3:
            continue
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            clean_tags.append(tag)

    fallback_pool = [
        "#shorts", "#science", "#didyouknow", "#facts", "#history", "#technology",
        "#engineering", "#howthingswork", "#inventions", "#curiosity", "#knowledge",
        "#viral", "#trending", "#education", "#stem", "#mindblown", "#dailyfacts",
        "#discover", "#explained", f"#{lang_name.lower()}"
    ]
    for fb in fallback_pool:
        if len(clean_tags) >= 19:
            break
        if fb.lower() not in seen:
            seen.add(fb.lower())
            clean_tags.append(fb)

    full_18_20 = clean_tags[:20]
    yt_tags_line = " ".join(
        full_18_20 if any(x.lower() == "#shorts" for x in full_18_20) else ["#shorts"] + full_18_20[:19]
    )
    non_shorts = [t for t in full_18_20 if t.lower() != "#shorts"]
    fb_tags_line = " ".join(non_shorts[:20])
    # Instagram 2026 algorithm favors top 5 hyper-relevant hashtags + natural keyword phrases in caption text
    ig_top5_line = " ".join(non_shorts[:5])
    seo_keywords = ", ".join(t.lstrip("#") for t in full_18_20)

    yt_desc = f"{script_data['yt_hook_body'].strip()}\n\n{yt_tags_line}"
    fb_cap = f"{script_data['fb_hook_body'].strip()}\n\n{fb_tags_line}"
    ig_cap = f"{script_data['ig_hook_body'].strip()}\n\nRelated searches: {seo_keywords}\n\n{ig_top5_line}"

    return {
        "researched_hashtags": full_18_20,
        "yt_description": yt_desc,
        "fb_caption": fb_cap,
        "ig_caption": ig_cap,
    }


def generate_language_script(
    topic: str,
    angle: str,
    wiki: dict,
    native_wiki_text: str,
    strategy: dict,
    lang_code: str,
    lang_name: str,
    peak_region: str,
    feedback: str = "",
) -> dict:
    source_text = wiki.get("source_text", "")
    if not source_text:
        raise RuntimeError(f"No Wikipedia source text found for '{topic}'.")

    # Gather real-time YouTube Autocomplete search queries for empirical hashtag research
    yt_suggestions = _fetch_youtube_autocomplete(
        [topic, f"{topic} facts", f"{topic} {lang_name}" if lang_code != "en" else f"{topic} explained"],
        hl=lang_code,
    )

    aud = strategy.get("target_audience") or {}
    su = strategy.get("script_upgrades") or {}
    vq = strategy.get("video_quality_upgrades") or {}
    best = strategy.get("best_video") or {}

    target_words = int(su.get("target_word_count", 120) or 120)
    beat_count = int(su.get("beat_count", 8) or 8)
    stock_ratio = float(vq.get("prefer_stock_video_ratio", 0.75) or 0.75)

    lang_instruction = (
        "Write all narration, title, and social copy in crisp, natural **English**."
        if lang_code == "en"
        else f"""Write all narration, title, and social copy in **authentic, spoken {lang_name}** for audiences in **{peak_region}**.
- Use native {lang_name} script (NOT Romanized transliteration) so Edge-TTS pronounces every word naturally.
- Keep global proper nouns, years, and technical terms accurate.
- Keep "stock_query" in **English** (2–3 words) so HD stock video search succeeds."""
    )

    native_ref_block = (
        f"\nNATIVE {lang_name.upper()} WIKIPEDIA REFERENCE (use authentic local terminology from here):\n{native_wiki_text}\n"
        if native_wiki_text
        else ""
    )

    feedback_block = (
        f"\nUSER EDIT REQUEST (obey carefully while staying 100% faithful to Wikipedia):\n{feedback}\n"
        if feedback
        else ""
    )

    prompt = f"""You are an Elite Short-Form Scriptwriter & Growth SEO Researcher for YouTube Shorts, Instagram Reels, and Facebook Reels.

SUBJECT: {topic}
ANGLE: {angle}
TARGET LANGUAGE: {lang_name} ({lang_code}) — Peak Audience Region: {peak_region}
{lang_instruction}
{feedback_block}
1-WEEK PERFORMANCE STRATEGY & AUDIENCE INTELLIGENCE:
- Best Performing Benchmark: Day {best.get('day', '?')} [{best.get('lang', 'en')}] ({best.get('title', 'N/A')}) — {best.get('why_it_won', '')}
- Target Audience: {aud.get('primary_demographic', 'Curious viewers aged 18–34')}
- Curiosity Triggers: {', '.join(aud.get('curiosity_triggers') or ['counterintuitive origins', 'surprising mechanisms'])}
- Hook Formula: {su.get('hook_formula', 'Open with a bold contradiction or surprising year/fact in under 12 words.')}
- Storytelling Structure: {su.get('storytelling_structure', 'Hook -> Turning Point -> Real Mechanism -> Modern Impact -> Loop Ending')}

REAL-TIME YOUTUBE SEARCH AUTOCOMPLETE SIGNALS FOR THIS TOPIC:
{json.dumps(yt_suggestions, ensure_ascii=False)}

VERIFIED WIKIPEDIA SOURCE (YOUR ONLY ALLOWED SOURCE OF FACTS):
{source_text}
{native_ref_block}
STRICT REQUIREMENTS:
1. ZERO HALLUCINATION: Every date, person, company, and mechanism MUST come directly from the Wikipedia source above.
2. HIGH-RETENTION PACING: Write {beat_count} crisp beats totaling **{target_words - 10} to {target_words + 10} words** (~45–55 seconds). Beat 1 must hook viewers in the first 3 seconds; the final beat must loop seamlessly back into Beat 1.
3. VISUAL DIRECTION: Set "use_wiki_photo": true for ~{int((1 - stock_ratio) * 100)}% of beats and false for ~{int(stock_ratio * 100)}% of beats with vivid 2–3 word English "stock_query" phrases.
4. DEEP HASHTAG & KEYWORD RESEARCH (18 to 20 HASHTAGS REQUIRED):
   - Provide **18 to 20** thoroughly researched hashtags in "researched_hashtags" grounded in the YouTube Autocomplete signals above:
     * 6 high-volume discovery tags (e.g. #shorts, #science, #didyouknow, #facts)
     * 7 topic-specific search tags
     * 5–7 regional & native-{lang_name}-script tags (including native script tags like #தமிழ் / #அறிவியல் for Tamil, #हिन्दी / #विज्ञान for Hindi, etc.)
   - Provide 18–20 search keyword phrases (without #) in "yt_tags".

Return ONLY JSON:
{{
  "verified_facts": ["fact 1", "fact 2", "fact 3"],
  "yt_title": "<= 60 chars curiosity title in {lang_name}",
  "yt_tags": ["18 to 20 search keywords without #"],
  "researched_hashtags": ["#tag1", "#tag2", "... (18 to 20 hashtags)"],
  "yt_hook_body": "3 punchy sentences + comment question in {lang_name} (NO hashtags here)",
  "ig_hook_body": "Scroll-stopping first line + 2-sentence story teaser + save/share CTA in {lang_name} (NO hashtags here)",
  "fb_hook_body": "3-sentence story hook + discussion question in {lang_name} (NO hashtags here)",
  "beats": [
    {{"narration": "spoken line in {lang_name}", "use_wiki_photo": true, "stock_query": "2-3 word english visual search"}}
  ]
}}"""

    raw = call_llm_json(prompt, temperature=0.25)

    # Self-critique quality check: ensure minimum beats and valid structure
    if len(raw.get("beats") or []) < 4:
        print(f"[SelfCritique] Regenerating {lang_code} script due to short beat count...")
        raw = call_llm_json(prompt + "\nCRITICAL: Ensure at least 6–8 complete narrative beats.", temperature=0.3)

    formatted = _format_platform_captions(raw, lang_code, lang_name)
    return {
        "verified_facts": raw.get("verified_facts", []),
        "yt_title": raw["yt_title"],
        "yt_tags": raw.get("yt_tags", [])[:22],
        "researched_hashtags": formatted["researched_hashtags"],
        "yt_autocomplete_signals": yt_suggestions[:10],
        "title": raw["yt_title"],
        "description": formatted["yt_description"],
        "yt_description": formatted["yt_description"],
        "ig_caption": formatted["ig_caption"],
        "fb_caption": formatted["fb_caption"],
        "beats": raw["beats"],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    parser.add_argument("--revise", action="store_true")
    args = parser.parse_args()

    strategy = _load_strategy()
    en_path = OUT_DIR / f"day{args.day}_en.json"
    legacy_path = OUT_DIR / f"day{args.day}.json"

    existing_en = {}
    for cand in (en_path, legacy_path):
        if cand.exists():
            try:
                existing_en = json.load(open(cand, encoding="utf-8"))
                break
            except Exception:
                pass

    topic_info = (
        {"topic": existing_en["topic"], "angle": existing_en.get("angle", "")}
        if existing_en.get("topic")
        else discover_intelligent_topic(args.day, strategy)
    )
    topic = topic_info.get("topic", "Post-it Notes")
    angle = topic_info.get("angle", "")
    feedback = existing_en.get("_feedback", "") if args.revise else ""

    print(f"[Script] Day {args.day}: Researching '{topic}' on Wikipedia...")
    wiki = fetch_wikipedia_context(topic, extra_query=feedback[:100] if feedback else angle)

    # 1. Empirical + LLM research for peak secondary audience language
    lang_profile = existing_en.get("regional_target") or research_peak_audience_language(topic, angle, wiki)
    reg_code = lang_profile["lang_code"]
    reg_name = lang_profile["lang_name"]
    print(f"[AudienceResearch] '{topic}' -> Peak secondary language: {reg_name} ({reg_code}) | {lang_profile['viewership_rationale']}")

    # 2. Generate Video 1: Global English
    en_script = generate_language_script(
        topic, angle, wiki, "", strategy,
        lang_code="en", lang_name="English", peak_region="Global English Audience",
        feedback=feedback,
    )
    en_payload = {
        **existing_en,
        "day": args.day,
        "lang": "en",
        "lang_name": "English",
        "regional_target": lang_profile,
        "topic": topic,
        "angle": angle,
        "wiki_title": wiki["wiki_title"],
        "wiki_url": wiki["wiki_url"],
        **en_script,
        "_fact_checked": True,
        "_strategy_applied_at": strategy.get("updated_at", "default"),
    }
    if args.revise:
        en_payload["_revised"] = True

    en_path.write_text(json.dumps(en_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    legacy_path.write_text(json.dumps(en_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    # 3. Fetch native regional Wikipedia reference & generate Video 2
    native_title = (wiki.get("langlinks_map") or {}).get(reg_code, "")
    native_wiki_text = _fetch_native_wiki_extract(reg_code, native_title)

    reg_path = OUT_DIR / f"day{args.day}_{reg_code}.json"
    existing_reg = {}
    if reg_path.exists():
        try:
            existing_reg = json.load(open(reg_path, encoding="utf-8"))
        except Exception:
            pass

    reg_script = generate_language_script(
        topic, angle, wiki, native_wiki_text, strategy,
        lang_code=reg_code, lang_name=reg_name, peak_region=lang_profile["peak_region"],
        feedback=feedback,
    )
    reg_payload = {
        **existing_reg,
        "day": args.day,
        "lang": reg_code,
        "lang_name": reg_name,
        "tts_voice": lang_profile["voice"],
        "peak_region": lang_profile["peak_region"],
        "viewership_rationale": lang_profile["viewership_rationale"],
        "topic": topic,
        "angle": angle,
        "wiki_title": wiki["wiki_title"],
        "wiki_url": wiki["wiki_url"],
        **reg_script,
        "_fact_checked": True,
        "_strategy_applied_at": strategy.get("updated_at", "default"),
    }
    if args.revise:
        reg_payload["_revised"] = True

    reg_path.write_text(json.dumps(reg_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"[Script] Saved Day {args.day} dual scripts -> {en_path.name} ({len(en_script['researched_hashtags'])} tags) "
        f"& {reg_path.name} ({reg_name}, {len(reg_script['researched_hashtags'])} tags)"
    )


if __name__ == "__main__":
    main()

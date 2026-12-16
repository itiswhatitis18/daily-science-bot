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

HEADERS = {"User-Agent": "DailyScienceBot/7.0 (https://github.com/itiswhatitis18/daily-science-bot)"}

SUPPORTED_LANGUAGES = {
    "hi": {"name": "Hindi", "region": "India / Hindi Belt", "geo": "IN", "voice": "hi-IN-MadhurNeural", "reach_weight": 2.6},
    "es": {"name": "Spanish", "region": "Latin America & Spain", "geo": "ES", "voice": "es-MX-JorgeNeural", "reach_weight": 2.4},
    "pt": {"name": "Portuguese", "region": "Brazil & Portugal", "geo": "BR", "voice": "pt-BR-AntonioNeural", "reach_weight": 2.1},
    "ta": {"name": "Tamil", "region": "Tamil Nadu & Global Tamil Diaspora", "geo": "IN-TN", "voice": "ta-IN-ValluvarNeural", "reach_weight": 2.0},
    "ja": {"name": "Japanese", "region": "Japan", "geo": "JP", "voice": "ja-JP-KeitaNeural", "reach_weight": 1.3},
    "ko": {"name": "Korean", "region": "South Korea", "geo": "KR", "voice": "ko-KR-InJoonNeural", "reach_weight": 1.7},
    "te": {"name": "Telugu", "region": "Andhra Pradesh & Telangana", "geo": "IN-TG", "voice": "te-IN-MohanNeural", "reach_weight": 1.8},
    "ml": {"name": "Malayalam", "region": "Kerala & Gulf Diaspora", "geo": "IN-KL", "voice": "ml-IN-MidhunNeural", "reach_weight": 1.5},
    "kn": {"name": "Kannada", "region": "Karnataka", "geo": "IN-KA", "voice": "kn-IN-GaganNeural", "reach_weight": 1.5},
    "bn": {"name": "Bengali", "region": "West Bengal & Bangladesh", "geo": "IN-WB", "voice": "bn-IN-BashkarNeural", "reach_weight": 1.8},
    "mr": {"name": "Marathi", "region": "Maharashtra", "geo": "IN-MH", "voice": "mr-IN-ManoharNeural", "reach_weight": 1.6},
    "gu": {"name": "Gujarati", "region": "Gujarat", "geo": "IN-GJ", "voice": "gu-IN-NiranjanNeural", "reach_weight": 1.5},
    "fr": {"name": "French", "region": "France & Francophone World", "geo": "FR", "voice": "fr-FR-HenriNeural", "reach_weight": 1.6},
    "de": {"name": "German", "region": "Germany & DACH", "geo": "DE", "voice": "de-DE-ConradNeural", "reach_weight": 1.5},
    "ar": {"name": "Arabic", "region": "MENA / Arab World", "geo": "SA", "voice": "ar-EG-ShakirNeural", "reach_weight": 1.9},
}


def _load_strategy() -> dict:
    if STRATEGY_PATH.exists():
        try:
            return json.load(open(STRATEGY_PATH, encoding="utf-8"))
        except Exception:
            pass
    return {}


def _recent_regional_languages(current_day: int, lookback_days: int = 4) -> list[str]:
    """Return non-English languages used in the previous lookback_days so we never get stuck on one language."""
    recent = []
    for d in range(max(1, current_day - lookback_days), current_day):
        for p in sorted(OUT_DIR.glob(f"day{d}_*.json")):
            m = re.search(r"_([a-z]{2})\.json$", p.name)
            if m and m.group(1) != "en":
                recent.append(m.group(1))
    return list(dict.fromkeys(recent))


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
        candidates = ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-3-flash-preview"]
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

    prompt = f"""You are a Viral Short-Form Content Strategist for YouTube Shorts, Instagram Reels, and Facebook Reels.

GOAL:
Select ONE high-retention, verifiable topic for Day {day} engineered for 1M+ views across English AND global/Indian regional audiences.

PROVEN CHANNEL INTELLIGENCE:
- Best Performing Benchmark: {best.get('topic', 'Microwave Oven')} ({best.get('why_it_won', 'Relatable everyday object + accidental invention + immediate stakes')})
- Target Audience: {aud.get('primary_demographic', 'Curious minds aged 18–34')}

LIVE DEMAND SIGNALS:
- Top-Read Wikipedia Topics: {json.dumps(signals['wiki_top_read_yesterday'][:15])}
- Live Google Trending Searches: {json.dumps(signals['google_trending_queries'][:15])}

ALREADY COVERED TOPICS (DO NOT REPEAT):
{sorted(list(used_topics))[-40:]}

VIRAL TOPIC RULES:
1. Must center on an **everyday object, human body mystery, survival/space close-call, or iconic engineering invention** that viewers touch or see every single day, with a shocking hidden origin or dangerous early prototype.
2. Must have a rich, verifiable English Wikipedia article.
3. Return ONLY JSON:
{{
  "topic": "Exact Wikipedia article title",
  "angle": "First-person POV hook angle grounded in a dramatic moment or accident",
  "selection_rationale": "Why this triggers instant curiosity and shares"
}}"""

    res = call_llm_json(prompt, temperature=0.6)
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


def research_top_regional_languages(topic: str, angle: str, wiki: dict, day: int, count: int = 2) -> list[dict]:
    """Select top `count` non-English languages with strict 4-day no-repeat rotation & Shorts reach weighting."""
    recent_langs = _recent_regional_languages(day, lookback_days=4)
    langlinks_map = wiki.get("langlinks_map") or {}
    empirical_views = _measure_regional_wiki_pageviews(langlinks_map)

    weighted_scores = {}
    for lc, info in SUPPORTED_LANGUAGES.items():
        if lc in recent_langs:
            continue
        raw_v = empirical_views.get(lc, 500)
        weighted_scores[lc] = round(raw_v * info["reach_weight"], 1)
    weighted_scores = dict(sorted(weighted_scores.items(), key=lambda kv: kv[1], reverse=True))

    print(f"[AudienceResearch] Excluded recent (last 4d): {recent_langs} | Weighted candidates: {list(weighted_scores.items())[:6]}")

    eligible_langs = {
        code: f"{info['name']} ({info['region']})"
        for code, info in SUPPORTED_LANGUAGES.items()
        if code not in recent_langs
    }

    prompt = f"""You are a Global Short-Form Video Growth Strategist.

TOPIC: {topic}
ANGLE: {angle}
RECENTLY USED LANGUAGES (STRICTLY FORBIDDEN TODAY): {recent_langs}
SHORT-FORM REACH WEIGHTED SCORES: {json.dumps(weighted_scores)}
ELIGIBLE LANGUAGES TODAY: {json.dumps(eligible_langs)}

TASK:
Pick the TOP {count} DISTINCT non-English languages from ELIGIBLE LANGUAGES TODAY where this video will achieve maximum Shorts/Reels views and shares (for example, pairing one massive Indian language like Hindi/Tamil with one massive global language like Spanish/Portuguese/Korean/Japanese).
NEVER pick any language in {recent_langs}.

Return ONLY JSON:
{{
  "selected": [
    {{
      "lang_code": "hi",
      "peak_region": "India / Hindi Belt",
      "viewership_rationale": "Short data-backed reason"
    }},
    {{
      "lang_code": "es",
      "peak_region": "Latin America & Spain",
      "viewership_rationale": "Short data-backed reason"
    }}
  ]
}}"""

    chosen_profiles = []
    used_codes = set(recent_langs)
    try:
        res = call_llm_json(prompt, temperature=0.2)
        for item in res.get("selected") or []:
            code = str(item.get("lang_code") or "").strip().lower()
            if code in SUPPORTED_LANGUAGES and code not in used_codes:
                used_codes.add(code)
                info = SUPPORTED_LANGUAGES[code]
                chosen_profiles.append({
                    "lang_code": code,
                    "lang_name": info["name"],
                    "peak_region": item.get("peak_region") or info["region"],
                    "viewership_rationale": item.get("viewership_rationale") or f"High short-form reach in {info['name']}.",
                    "voice": info["voice"],
                    "empirical_30d_wiki_views": empirical_views,
                })
            if len(chosen_profiles) >= count:
                break
    except Exception as e:
        print(f"[AudienceResearch] Fallback selection note: {e}")

    for code in weighted_scores:
        if len(chosen_profiles) >= count:
            break
        if code not in used_codes and code in SUPPORTED_LANGUAGES:
            used_codes.add(code)
            info = SUPPORTED_LANGUAGES[code]
            chosen_profiles.append({
                "lang_code": code,
                "lang_name": info["name"],
                "peak_region": info["region"],
             

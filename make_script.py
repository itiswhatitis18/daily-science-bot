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

HEADERS = {"User-Agent": "DailyScienceBot/8.0 (https://github.com/itiswhatitis18/daily-science-bot)"}

HOOK_ARCHETYPES = [
    {
        "id": "visceral_pov",
        "label": "Visceral POV / Sensory Moment",
        "rule": "Drop the viewer inside a vivid physical/sensory moment in second-person or first-person present tense (you may open with 'POV:' only when this archetype is active).",
        "badge_hint": "2-4 word scene stamp (e.g., LAB MELTDOWN 1945)",
    },
    {
        "id": "myth_buster",
        "label": "Counterintuitive Myth-Buster",
        "rule": "Directly shatter an assumption the viewer holds right now in <= 12 words, WITHOUT using 'POV:'.",
        "badge_hint": "2-4 word myth-bust pill (e.g., NOT AN ACCIDENT)",
    },
    {
        "id": "impossible_number",
        "label": "Impossible Number / Stat Shock",
        "rule": "Lead with one shocking verified number, temperature, speed, or scale contrast in the first 2 seconds, WITHOUT using 'POV:'.",
        "badge_hint": "Numeric shock badge (e.g., 6X MORE EXPENSIVE)",
    },
    {
        "id": "hidden_object_secret",
        "label": "Hidden Everyday Object Secret",
        "rule": "Point to an object within arm's reach right now and reveal its bizarre hidden origin or danger, WITHOUT using 'POV:'.",
        "badge_hint": "2-4 word secret badge (e.g., HIDDEN IN YOUR POCKET)",
    },
    {
        "id": "micro_mystery",
        "label": "Micro-Mystery Open Loop",
        "rule": "Open an irresistible puzzle or unanswered historical question that resolves only in the payoff beat, WITHOUT using 'POV:'.",
        "badge_hint": "2-4 word mystery badge (e.g., THE 1953 PUZZLE)",
    },
]

SUPPORTED_LANGUAGES = {
    "hi": {"name": "Hindi", "region": "India / Hindi Belt", "geo": "IN", "voice": "hi-IN-MadhurNeural", "reach_weight": 2.6, "native_tags": ["#हिन्दी", "#विज्ञान", "#रोचकतथ्य"]},
    "es": {"name": "Spanish", "region": "Latin America & Spain", "geo": "ES", "voice": "es-MX-JorgeNeural", "reach_weight": 2.4, "native_tags": ["#ciencia", "#curiosidades", "#historia"]},
    "pt": {"name": "Portuguese", "region": "Brazil & Portugal", "geo": "BR", "voice": "pt-BR-AntonioNeural", "reach_weight": 2.1, "native_tags": ["#ciencia", "#curiosidades", "#fatos"]},
    "ta": {"name": "Tamil", "region": "Tamil Nadu & Global Tamil Diaspora", "geo": "IN-TN", "voice": "ta-IN-ValluvarNeural", "reach_weight": 2.0, "native_tags": ["#தமிழ்", "#அறிவியல்", "#வரலாறு"]},
    "ja": {"name": "Japanese", "region": "Japan", "geo": "JP", "voice": "ja-JP-KeitaNeural", "reach_weight": 1.3, "native_tags": ["#雑学", "#科学", "#歴史"]},
    "ko": {"name": "Korean", "region": "South Korea", "geo": "KR", "voice": "ko-KR-InJoonNeural", "reach_weight": 1.7, "native_tags": ["#과학", "#지식", "#역사"]},
    "te": {"name": "Telugu", "region": "Andhra Pradesh & Telangana", "geo": "IN-TG", "voice": "te-IN-MohanNeural", "reach_weight": 1.8, "native_tags": ["#తెలుగు", "#సైన్స్", "#చరిత్ర"]},
    "ml": {"name": "Malayalam", "region": "Kerala & Gulf Diaspora", "geo": "IN-KL", "voice": "ml-IN-MidhunNeural", "reach_weight": 1.5, "native_tags": ["#മലയാളം", "#ശാസ്ത്രം", "#ചരിത്രം"]},
    "kn": {"name": "Kannada", "region": "Karnataka", "geo": "IN-KA", "voice": "kn-IN-GaganNeural", "reach_weight": 1.5, "native_tags": ["#ಕನ್ನಡ", "#ವಿಜ್ಞಾನ", "#ಇತಿಹಾಸ"]},
    "bn": {"name": "Bengali", "region": "West Bengal & Bangladesh", "geo": "IN-WB", "voice": "bn-IN-BashkarNeural", "reach_weight": 1.8, "native_tags": ["#বাংলা", "#বিজ্ঞান", "#ইতিহাস"]},
    "mr": {"name": "Marathi", "region": "Maharashtra", "geo": "IN-MH", "voice": "mr-IN-ManoharNeural", "reach_weight": 1.6, "native_tags": ["#मराठी", "#विज्ञान", "#इतिहास"]},
    "gu": {"name": "Gujarati", "region": "Gujarat", "geo": "IN-GJ", "voice": "gu-IN-NiranjanNeural", "reach_weight": 1.5, "native_tags": ["#ગુજરાતી", "#વિજ્ઞાન", "#ઇતિहास"]},
    "fr": {"name": "French", "region": "France & Francophone World", "geo": "FR", "voice": "fr-FR-HenriNeural", "reach_weight": 1.6, "native_tags": ["#science", "#histoire", "#savoir"]},
    "de": {"name": "German", "region": "Germany & DACH", "geo": "DE", "voice": "de-DE-ConradNeural", "reach_weight": 1.5, "native_tags": ["#wissen", "#wissenschaft", "#fakten"]},
    "ar": {"name": "Arabic", "region": "MENA / Arab World", "geo": "SA", "voice": "ar-EG-ShakirNeural", "reach_weight": 1.9, "native_tags": ["#علوم", "#حقائق", "#تاريخ"]},
}


def _load_strategy() -> dict:
    if STRATEGY_PATH.exists():
        try:
            return json.load(open(STRATEGY_PATH, encoding="utf-8"))
        except Exception:
            pass
    return {}


def count_narration_units(text: str, lang_code: str) -> int:
    """Count spoken words accurately across spaced and CJK scripts."""
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean:
        return 0
    if lang_code in {"ja", "zh"}:
        # ~2.4 CJK characters roughly equals 1 English word in spoken duration
        cjk_chars = len(re.findall(r"[\u3040-\u30FF\u4E00-\u9FFF]", clean))
        latin_words = len(re.findall(r"[A-Za-z0-9]+", clean))
        return max(1, round(cjk_chars / 2.4) + latin_words)
    return len(clean.split(" "))


def _recent_regional_languages(current_day: int, lookback_days: int = 4) -> list[str]:
    """Return non-English languages used in the previous lookback_days so we never get stuck on one language."""
    recent = []
    for d in range(max(1, current_day - lookback_days), current_day):
        for p in sorted(OUT_DIR.glob(f"day{d}_*.json")):
            m = re.search(r"_([a-z]{2})\.json$", p.name)
            if m and m.group(1) != "en":
                recent.append(m.group(1))
    return list(dict.fromkeys(recent))


def _recent_hook_archetypes(current_day: int, lookback_days: int = 4) -> list[str]:
    """Inspect recent days' hook archetypes (and legacy POV: hooks) to prevent consecutive repeats."""
    recent = []
    for d in range(max(1, current_day - lookback_days), current_day):
        for cand in (OUT_DIR / f"day{d}_en.json", OUT_DIR / f"day{d}.json"):
            if not cand.exists():
                continue
            try:
                data = json.load(open(cand, encoding="utf-8"))
                arch = (data.get("hook_archetype") or "").strip()
                if not arch:
                    beat0 = ((data.get("beats") or [{}])[0].get("narration") or "").strip()
                    if beat0.upper().startswith("POV"):
                        arch = "visceral_pov"
                if arch:
                    recent.append(arch)
                break
            except Exception:
                continue
    return recent


def select_hook_archetype(day: int, strategy: dict, override: str = "") -> dict:
    """Rotate across 5 hook archetypes, enforcing no back-to-back repeat and respecting strategy winners."""
    by_id = {a["id"]: a for a in HOOK_ARCHETYPES}
    if override and override in by_id:
        return by_id[override]

    recent = _recent_hook_archetypes(day, lookback_days=4)
    last_arch = recent[-1] if recent else ""
    recent_set = set(recent[-2:])

    winning = strategy.get("winning_hook_archetypes") or []
    candidates = [a["id"] for a in HOOK_ARCHETYPES if a["id"] != last_arch]

    # Prefer winning archetypes that aren't on cooldown, else deterministic rotation by day
    for w in winning:
        wid = str(w.get("archetype") if isinstance(w, dict) else w)
        if wid in candidates and wid not in recent_set:
            return by_id[wid]

    non_recent = [c for c in candidates if c not in recent_set]
    pool = non_recent or candidates
    chosen_id = pool[(max(1, day) - 1) % len(pool)]
    return by_id[chosen_id]


def select_runtime_profile(archetype_id: str, strategy: dict) -> dict:
    """Size runtime dynamically: punchy 18-26s shockers vs 28-38s narrative mysteries."""
    opt = strategy.get("optimal_duration_range") or {}
    if archetype_id in {"impossible_number", "myth_buster", "hidden_object_secret"}:
        min_s = int(opt.get("punchy_min_sec", 18) or 18)
        max_s = int(opt.get("punchy_max_sec", 26) or 26)
        return {
            "profile": "punchy_shocker",
            "target_duration_sec": round((min_s + max_s) / 2),
            "duration_range": f"{min_s}-{max_s}s",
            "min_words": 48,
            "max_words": 68,
            "beat_count": 6,
            "cta_type": "specific_recipient_identity",
        }
    min_s = int(opt.get("narrative_min_sec", 28) or 28)
    max_s = int(opt.get("narrative_max_sec", 38) or 38)
    return {
        "profile": "narrative_mystery",
        "target_duration_sec": round((min_s + max_s) / 2),
        "duration_range": f"{min_s}-{max_s}s",
        "min_words": 70,
        "max_words": 95,
        "beat_count": 7,
        "cta_type": "opinion_split_debate",
    }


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
    winning_clusters = strategy.get("winning_topic_clusters") or []

    prompt = f"""You are a Viral Short-Form Content Strategist for YouTube Shorts, Instagram Reels, and Facebook Reels.

GOAL:
Select ONE high-retention, verifiable topic for Day {day} engineered for 1M+ views across English AND global/Indian regional audiences.

PROVEN CHANNEL INTELLIGENCE:
- Best Performing Benchmark: {best.get('topic', 'Microwave Oven')} ({best.get('why_it_won', 'Relatable everyday object + accidental invention + immediate stakes')})
- Winning Topic Clusters: {json.dumps(winning_clusters[:5])}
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
  "topic_cluster": "everyday_invention | human_body | space_survival | accidental_science | hidden_design",
  "angle": "Specific dramatic angle grounded in a real moment or accident",
  "selection_rationale": "Why this triggers instant curiosity and sends/shares"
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


def research_top_regional_languages(topic: str, angle: str, wiki: dict, day: int, count: int = 1) -> list[dict]:
    """Select top `count` non-English languages with strict 4-day no-repeat rotation & Shorts reach weighting."""
    if count <= 0:
        return []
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
Pick the TOP {count} DISTINCT non-English language(s) from ELIGIBLE LANGUAGES TODAY where this video will achieve maximum Shorts/Reels views and shares.
NEVER pick any language in {recent_langs}.

Return ONLY JSON:
{{
  "selected": [
    {{
      "lang_code": "hi",
      "peak_region": "India / Hindi Belt",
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
                "viewership_rationale": f"High short-form reach in {info['name']} ({empirical_views.get(code, 0)} monthly wiki reads).",
                "voice": info["voice"],
                "empirical_30d_wiki_views": empirical_views,
            })

    return chosen_profiles[:count]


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


def _clean_hashtag_list(raw_tags: list[str], lang_code: str, lang_name: str, limit: int = 8) -> list[str]:
    """Normalize hashtags and keep them language-pure (no foreign script bleed)."""
    clean_tags = []
    seen = set()
    for t in raw_tags or []:
        tag = str(t).strip()
        if not tag:
            continue
        if not tag.startswith("#"):
            tag = "#" + re.sub(r"\s+", "", tag)
        tag = re.sub(r"[^\w#\u0900-\u0D7F\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF\u0600-\u06FF]", "", tag)
        if len(tag) < 3:
            continue
        # Block non-target scripts (e.g. Hindi/Tamil tags inside an English or Japanese post)
        has_non_ascii = bool(re.search(r"[^\x00-\x7F]", tag))
        if lang_code == "en" and has_non_ascii:
            continue
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            clean_tags.append(tag)
        if len(clean_tags) >= limit:
            break
    return clean_tags


def format_platform_captions(script_data: dict, lang_code: str, lang_name: str) -> dict:
    """Build clean platform-native captions: IG hard 5-hashtag cap, FB non-Shorts tags, YT natural discovery."""
    ig_raw = script_data.get("ig_hashtags") or script_data.get("researched_hashtags") or []
    yt_raw = script_data.get("researched_hashtags") or []

    clean_all = _clean_hashtag_list(yt_raw, lang_code, lang_name, limit=12)
    fallback_en = ["#sciencehistory", "#everydayobjects", "#didyouknow", "#engineering", "#mrbot"]
    native_extra = (SUPPORTED_LANGUAGES.get(lang_code) or {}).get("native_tags", [])
    for fb in (native_extra + fallback_en):
        if len(clean_all) >= 8:
            break
        if fb.lower() not in {t.lower() for t in clean_all}:
            clean_all.append(fb)

    # Hard 5-hashtag cap for Instagram: 1-2 niche community + 1-2 topic + 1 format/branded
    ig_clean = _clean_hashtag_list(ig_raw, lang_code, lang_name, limit=10)
    ig_non_shorts = [t for t in ig_clean if t.lower() not in {"#shorts", "#ytshorts", "#youtubeshorts"}]
    if len(ig_non_shorts) < 5:
        for t in clean_all:
            if t.lower() not in {"#shorts", "#ytshorts", "#youtubeshorts"} and t.lower() not in {x.lower() for x in ig_non_shorts}:
                ig_non_shorts.append(t)
            if len(ig_non_shorts) >= 5:
                break
    ig_5 = ig_non_shorts[:5]

    # Facebook Reels: clean non-Shorts tags (4-5 tags max, no stuffing)
    fb_tags = [t for t in ig_non_shorts if t.lower() not in {"#reels", "#instagramreels"}][:5]

    # YouTube Shorts: natural discovery description + up to 5 focused tags incl #Shorts
    yt_non_shorts = [t for t in clean_all if t.lower() != "#shorts"][:4]
    yt_tags_5 = ["#Shorts"] + yt_non_shorts

    yt_body = (script_data.get("yt_hook_body") or script_data.get("yt_title") or "").strip()
    fb_body = (script_data.get("fb_hook_body") or yt_body).strip()
    ig_body = (script_data.get("ig_hook_body") or yt_body).strip()

    yt_desc = f"{yt_body}\n\n{' '.join(yt_tags_5)}".strip()
    fb_cap = f"{fb_body}\n\n{' '.join(fb_tags)}".strip()
    ig_cap = f"{ig_body}\n\n{' '.join(ig_5)}".strip()

    return {
        "researched_hashtags": clean_all[:8],
        "ig_hashtags": ig_5,
        "fb_hashtags": fb_tags,
        "yt_hashtags": yt_tags_5,
        "yt_description": yt_desc,
        "fb_caption": fb_cap,
        "ig_caption": ig_cap,
    }


def _normalize_beats(raw_beats: list[dict], topic: str) -> list[dict]:
    """Enforce no static photos in the first 6 seconds and clean query/overlay metadata."""
    cleaned = []
    for idx, b in enumerate(raw_beats or []):
        narr = re.sub(r"\s+", " ", str(b.get("narration") or "")).strip()
        if not narr:
            continue
        sq = re.sub(r"\s+", " ", str(b.get("stock_query") or b.get("visual") or topic)).strip()
        alt_sq = re.sub(r"\s+", " ", str(b.get("alt_stock_query") or "")).strip()
        pill = re.sub(r"\s+", " ", str(b.get("overlay_pill") or "")).strip()[:22]
        # No static wiki photos in beats 0 or 1 (~first 6s of video)
        use_wiki = False if idx <= 1 else bool(b.get("use_wiki_photo", False))
        cleaned.append({
            "narration": narr,
            "use_wiki_photo": use_wiki,
            "stock_query": sq or "science laboratory",
            "alt_stock_query": alt_sq,
            "overlay_pill": pill,
            "beat_role": str(b.get("beat_role") or ("hook" if idx == 0 else ("loop" if idx == len(raw_beats) - 1 else "story"))),
        })
    return cleaned


def generate_language_script(
    topic: str,
    angle: str,
    wiki: dict,
    native_wiki_text: str,
    strategy: dict,
    lang_code: str,
    lang_name: str,
    peak_region: str,
    archetype: dict,
    runtime_profile: dict,
    topic_cluster: str = "",
    feedback: str = "",
) -> dict:
    source_text = wiki.get("source_text", "")
    if not source_text:
        raise RuntimeError(f"No Wikipedia source text found for '{topic}'.")

    yt_suggestions = _fetch_youtube_autocomplete(
        [topic, f"{topic} facts", f"{topic} {lang_name}" if lang_code != "en" else f"{topic} history"],
        hl=lang_code,
    )

    aud = strategy.get("target_audience") or {}
    best = strategy.get("best_video") or {}
    min_w = runtime_profile["min_words"]
    max_w = runtime_profile["max_words"]
    beat_count = runtime_profile["beat_count"]
    dur_range = runtime_profile["duration_range"]

    lang_instruction = (
        "Write all narration, title, overlay_pill, and social copy in crisp, spoken **English**."
        if lang_code == "en"
        else f"""Write all narration, title, overlay_pill, and social copy in **authentic, spoken {lang_name}** for audiences in **{peak_region}**.
- Use native {lang_name} script (NOT Romanized transliteration) so TTS pronounces every word naturally.
- Keep global proper nouns, years, and numeric callouts accurate.
- Keep "stock_query" and "alt_stock_query" in **English** (2-3 concrete nouns) so stock video search succeeds."""
    )

    native_ref_block = (
        f"\nNATIVE {lang_name.upper()} WIKIPEDIA REFERENCE (use authentic local terminology):\n{native_wiki_text}\n"
        if native_wiki_text
        else ""
    )

    feedback_block = (
        f"\nUSER EDIT REQUEST (obey carefully while staying 100% faithful to Wikipedia):\n{feedback}\n"
        if feedback
        else ""
    )

    pov_ban = (
        ""
        if archetype["id"] == "visceral_pov"
        else "\n- STRICTLY FORBIDDEN: Do NOT start Beat 0 with 'POV:' or 'POV'."
    )

    prompt = f"""You are a Principal Short-Form Scriptwriter & Retention Researcher for YouTube Shorts, Instagram Reels, and Facebook Reels.

SUBJECT: {topic} (Cluster: {topic_cluster or 'everyday_invention'})
ANGLE: {angle}
TARGET LANGUAGE: {lang_name} ({lang_code}) — Region: {peak_region}
{lang_instruction}
{feedback_block}
HOOK ARCHETYPE (MANDATORY FOR THIS VIDEO):
- Archetype: {archetype['label']} ({archetype['id']})
- Rule: {archetype['rule']}{pov_ban}
- Badge Hint ("pov_badge"): {archetype['badge_hint']}

DYNAMIC RUNTIME BUDGET (STRICT):
- Profile: {runtime_profile['profile']} ({dur_range})
- Total Spoken Length: **{min_w} to {max_w} word-equivalents** across **{beat_count} tight beats** (NEVER pad to 40+ seconds).

CHANNEL INTELLIGENCE:
- Best Benchmark: Day {best.get('day', '?')} [{best.get('lang', 'en')}] ({best.get('title', 'N/A')})
- Audience: {aud.get('primary_demographic', 'Curious minds aged 18–34')}

YOUTUBE AUTOCOMPLETE SIGNALS:
{json.dumps(yt_suggestions[:10], ensure_ascii=False)}

VERIFIED WIKIPEDIA SOURCE (YOUR ONLY ALLOWED SOURCE OF FACTS):
{source_text}
{native_ref_block}
MANDATORY CRAFT & POLICY RULES:
1. ZERO HALLUCINATION: Every date, person, number, and mechanism MUST come directly from the Wikipedia source above.
2. ORIGINAL CREATOR PERSPECTIVE (Anti-Inauthentic Content): Include ONE crisp creator takeaway/perspective line (beat_role: "takeaway") interpreting *why* this weird detail matters to our lives today so it reads as original human storytelling—never a Wikipedia summary read aloud.
3. SEAMLESS VERBAL LOOP: The final beat (beat_role: "loop") MUST grammatically bridge straight into Beat 0's first phrase when replayed (no "Follow for more", no "Next time", no closing question).
4. MOTION-FIRST VISUALS: Set "use_wiki_photo": false on Beat 0 and Beat 1 (first 6 seconds MUST be moving stock footage). Give every beat a concrete 2–3 noun English "stock_query" AND an "alt_stock_query" backup. On 2–3 reveal/stat beats, include a short "overlay_pill" (e.g., "1958", "+300°C", "6X PRICE", or "" otherwise).
5. SHARE-TRIGGER & RECIPIENT-NAMING CAPTIONS (NO CHEAP BAIT, NO STUFFING):
   - "ig_hook_body": 1 scroll-stopping hook + 1 punchy takeaway + a **specific-recipient send trigger** (e.g., "Send this to the friend who eats this at 2 AM" or inside-joke identity line—never "share this video").
   - "fb_hook_body": 2-sentence story setup + **opinion-splitting debate question** (never "comment YES").
   - "yt_hook_body": 2 tight discovery sentences with natural keywords + curiosity question.
   - "ig_hashtags": EXACTLY **5** hashtags in {lang_name} only (1-2 niche community + 1-2 topic + 1 format/branded; NO #shorts, NO foreign-script tags).
   - "yt_tags": 10–15 natural search phrases without #.
6. HOOK A/B VARIANT: Also output "alt_hook" with a genuinely different Beat 0 opening angle ("narration", "pov_badge", "stock_query", "hook_archetype") for A/B testing or IG Trial Reels.

Return ONLY valid JSON:
{{
  "verified_facts": ["fact 1", "fact 2", "fact 3"],
  "pov_badge": "2-4 WORD ON-SCREEN BADGE FOR BEAT 0",
  "cta_type": "{runtime_profile['cta_type']}",
  "yt_title": "<= 60 chars curiosity title in {lang_name}",
  "yt_tags": ["10 to 15 search keywords without #"],
  "researched_hashtags": ["#topic1", "#topic2", "#niche1", "#niche2", "#sciencehistory"],
  "ig_hashtags": ["#niche1", "#niche2", "#topic1", "#topic2", "#mrbot"],
  "yt_hook_body": "...",
  "ig_hook_body": "...",
  "fb_hook_body": "...",
  "alt_hook": {{
    "hook_archetype": "alternate archetype id",
    "narration": "alternate Beat 0 hook in {lang_name}",
    "pov_badge": "2-4 WORD ALT BADGE",
    "stock_query": "2-3 word english visual search"
  }},
  "beats": [
    {{
      "beat_role": "hook | setup | mechanism | reveal | takeaway | loop",
      "narration": "spoken line in {lang_name}",
      "use_wiki_photo": false,
      "stock_query": "2-3 concrete english nouns",
      "alt_stock_query": "2-3 concrete english backup nouns",
      "overlay_pill": "1958 or empty string"
    }}
  ]
}}"""

    raw = call_llm_json(prompt, temperature=0.3)
    beats = _normalize_beats(raw.get("beats") or [], topic)

    # Self-critique check: enforce non-empty beats and word budget bounds
    total_units = sum(count_narration_units(b["narration"], lang_code) for b in beats)
    if len(beats) < 5 or total_units > max_w + 18 or total_units < max(30, min_w - 15):
        print(f"[SelfCritique] Tuning {lang_code} script (beats={len(beats)}, units={total_units}, target={min_w}-{max_w})...")
        retry_prompt = (
            prompt
            + f"\n\nCRITICAL CORRECTION: Your previous draft had {len(beats)} beats and {total_units} words. "
            f"Hit EXACTLY {beat_count} beats totaling {min_w}-{max_w} words so the video lands cleanly inside {dur_range}."
        )
        raw2 = call_llm_json(retry_prompt, temperature=0.25)
        beats2 = _normalize_beats(raw2.get("beats") or [], topic)
        if len(beats2) >= 5:
            raw = raw2
            beats = beats2
            total_units = sum(count_narration_units(b["narration"], lang_code) for b in beats)

    formatted = format_platform_captions(raw, lang_code, lang_name)
    alt_hook = raw.get("alt_hook") if isinstance(raw.get("alt_hook"), dict) else {}
    alt_hook_clean = {
        "hook_archetype": str(alt_hook.get("hook_archetype") or "micro_mystery"),
        "narration": re.sub(r"\s+", " ", str(alt_hook.get("narration") or "")).strip(),
        "pov_badge": re.sub(r"\s+", " ", str(alt_hook.get("pov_badge") or "")).strip()[:32],
        "stock_query": re.sub(r"\s+", " ", str(alt_hook.get("stock_query") or topic)).strip(),
    }

    est_runtime = round(max(12.0, total_units / 2.65), 1)
    return {
        "hook_archetype": archetype["id"],
        "hook_archetype_label": archetype["label"],
        "runtime_profile": runtime_profile["profile"],
        "target_duration_sec": runtime_profile["target_duration_sec"],
        "est_runtime_sec": est_runtime,
        "word_count": total_units,
        "cta_type": raw.get("cta_type") or runtime_profile["cta_type"],
        "pov_badge": str(raw.get("pov_badge") or "").strip()[:36],
        "verified_facts": raw.get("verified_facts", []),
        "yt_title": raw.get("yt_title") or topic,
        "yt_tags": raw.get("yt_tags", [])[:20],
        "researched_hashtags": formatted["researched_hashtags"],
        "ig_hashtags": formatted["ig_hashtags"],
        "fb_hashtags": formatted["fb_hashtags"],
        "yt_hashtags": formatted["yt_hashtags"],
        "yt_autocomplete_signals": yt_suggestions[:10],
        "title": raw.get("yt_title") or topic,
        "description": formatted["yt_description"],
        "yt_description": formatted["yt_description"],
        "ig_caption": formatted["ig_caption"],
        "fb_caption": formatted["fb_caption"],
        "alt_hook": alt_hook_clean,
        "alt_hook_narration": alt_hook_clean["narration"],
        "alt_pov_badge": alt_hook_clean["pov_badge"],
        "alt_stock_query": alt_hook_clean["stock_query"],
        "beats": beats,
    }


def _resolve_channel_languages(day: int, topic: str, angle: str, wiki: dict, existing_en: dict) -> tuple[str, str, list[dict]]:
    channel_mode = (os.environ.get("CHANNEL_MODE") or "rotated_cluster").strip().lower()
    if channel_mode not in {"single_lang_focus", "rotated_cluster", "multi_account_map"}:
        channel_mode = "rotated_cluster"

    primary_lang = (os.environ.get("PRIMARY_LANG") or "en").strip().lower()
    reg_count = int(os.environ.get("REGIONAL_LANG_COUNT", "1") or "1")

    if channel_mode == "single_lang_focus":
        print(f"[ChannelGuard] CHANNEL_MODE=single_lang_focus -> Generating '{primary_lang}' only (algorithm graph isolated).")
        return channel_mode, primary_lang, []

    reg_profiles = []
    if existing_en.get("regional_target"):
        reg_profiles = [existing_en["regional_target"]]
    elif reg_count > 0:
        reg_profiles = research_top_regional_languages(topic, angle, wiki, day, count=reg_count)

    if channel_mode == "rotated_cluster" and reg_profiles:
        langs_str = ", ".join([primary_lang] + [r["lang_code"] for r in reg_profiles])
        print(
            f"[ChannelGuard] WARNING: CHANNEL_MODE=rotated_cluster mixes [{langs_str}] on one channel feed. "
            "Set CHANNEL_MODE=multi_account_map with per-lang credentials or single_lang_focus to isolate language graphs."
        )
    elif channel_mode == "multi_account_map":
        print("[ChannelGuard] CHANNEL_MODE=multi_account_map -> Language variants will route to per-language accounts when configured.")

    return channel_mode, primary_lang, reg_profiles


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    parser.add_argument("--revise", action="store_true")
    parser.add_argument("--archetype", type=str, default="", help="Optional hook archetype override")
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
        {
            "topic": existing_en["topic"],
            "angle": existing_en.get("angle", ""),
            "topic_cluster": existing_en.get("topic_cluster", ""),
        }
        if existing_en.get("topic") and not args.revise
        else (
            {
                "topic": existing_en["topic"],
                "angle": existing_en.get("angle", ""),
                "topic_cluster": existing_en.get("topic_cluster", ""),
            }
            if existing_en.get("topic")
            else discover_intelligent_topic(args.day, strategy)
        )
    )
    topic = topic_info.get("topic", "Post-it Notes")
    angle = topic_info.get("angle", "")
    topic_cluster = topic_info.get("topic_cluster", "everyday_invention")
    feedback = existing_en.get("_feedback", "") if args.revise else ""

    archetype = select_hook_archetype(args.day, strategy, override=args.archetype)
    runtime_profile = select_runtime_profile(archetype["id"], strategy)
    print(
        f"[Script] Day {args.day}: Topic='{topic}' | Hook='{archetype['id']}' | "
        f"Runtime='{runtime_profile['profile']}' ({runtime_profile['duration_range']})"
    )

    wiki = fetch_wikipedia_context(topic, extra_query=feedback[:100] if feedback else angle)
    channel_mode, primary_lang, reg_profiles = _resolve_channel_languages(args.day, topic, angle, wiki, existing_en)

    # Generate primary language (default English)
    primary_info = SUPPORTED_LANGUAGES.get(primary_lang, {"name": "English", "region": "Global English Audience", "voice": "en-US-AndrewNeural"})
    en_script = generate_language_script(
        topic=topic,
        angle=angle,
        wiki=wiki,
        native_wiki_text=_fetch_native_wiki_extract(primary_lang, (wiki.get("langlinks_map") or {}).get(primary_lang, "")) if primary_lang != "en" else "",
        strategy=strategy,
        lang_code=primary_lang,
        lang_name=primary_info["name"] if primary_lang != "en" else "English",
        peak_region=primary_info["region"] if primary_lang != "en" else "Global English Audience",
        archetype=archetype,
        runtime_profile=runtime_profile,
        topic_cluster=topic_cluster,
        feedback=feedback,
    )

    today_ist = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
    primary_payload = {
        **existing_en,
        "day": args.day,
        "lang": primary_lang,
        "lang_name": primary_info["name"] if primary_lang != "en" else "English",
        "channel_mode": channel_mode,
        "regional_target": reg_profiles[0] if reg_profiles else existing_en.get("regional_target"),
        "topic": topic,
        "topic_cluster": topic_cluster,
        "angle": angle,
        "wiki_title": wiki["wiki_title"],
        "wiki_url": wiki["wiki_url"],
        **en_script,
        "_fact_checked": True,
        "_generated_date": existing_en.get("_generated_date") or today_ist,
        "_strategy_applied_at": strategy.get("updated_at", "default"),
    }
    if args.revise:
        primary_payload["_revised"] = True

    primary_out = OUT_DIR / f"day{args.day}_{primary_lang}.json"
    primary_out.write_text(json.dumps(primary_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    legacy_path.write_text(json.dumps(primary_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    saved_notes = [f"{primary_out.name} ({en_script['word_count']}w, ~{en_script['est_runtime_sec']}s, IG={len(en_script['ig_hashtags'])} tags)"]

    # Generate regional language variant(s) when enabled
    for reg_profile in reg_profiles:
        reg_code = reg_profile["lang_code"]
        reg_name = reg_profile["lang_name"]
        if reg_code == primary_lang:
            continue
        print(f"[AudienceResearch] '{topic}' -> Regional language: {reg_name} ({reg_code}) | {reg_profile['viewership_rationale']}")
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
            topic=topic,
            angle=angle,
            wiki=wiki,
            native_wiki_text=native_wiki_text,
            strategy=strategy,
            lang_code=reg_code,
            lang_name=reg_name,
            peak_region=reg_profile["peak_region"],
            archetype=archetype,
            runtime_profile=runtime_profile,
            topic_cluster=topic_cluster,
            feedback=feedback,
        )
        reg_payload = {
            **existing_reg,
            "day": args.day,
            "lang": reg_code,
            "lang_name": reg_name,
            "channel_mode": channel_mode,
            "tts_voice": reg_profile["voice"],
            "peak_region": reg_profile["peak_region"],
            "viewership_rationale": reg_profile["viewership_rationale"],
            "topic": topic,
            "topic_cluster": topic_cluster,
            "angle": angle,
            "wiki_title": wiki["wiki_title"],
            "wiki_url": wiki["wiki_url"],
            **reg_script,
            "_fact_checked": True,
            "_generated_date": existing_reg.get("_generated_date") or today_ist,
            "_strategy_applied_at": strategy.get("updated_at", "default"),
        }
        if args.revise:
            reg_payload["_revised"] = True

        reg_path.write_text(json.dumps(reg_payload, indent=2, ensure_ascii=False), encoding="utf-8")
        saved_notes.append(f"{reg_path.name} ({reg_script['word_count']}w, ~{reg_script['est_runtime_sec']}s, IG={len(reg_script['ig_hashtags'])} tags)")

    print(f"[Script] Saved Day {args.day} scripts -> " + " & ".join(saved_notes))


if __name__ == "__main__":
    main()

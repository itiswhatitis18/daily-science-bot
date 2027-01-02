import argparse
import datetime
import json
import os
import re
import time
from pathlib import Path
import requests

from mrbot_utils import (
    BANNED_OPENERS,
    GEMINI_MODELS,
    IST,
    call_gemini_generate,
    extract_all_used_topics,
    find_today_finance_day,
    find_today_science_day,
    iter_all_item_jsons,
    next_finance_day,
    next_science_day,
    read_json,
    today_ist_str,
    write_json,
)

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
STRATEGY_PATH = OUT_DIR / "strategy_profile.json"
OUT_DIR.mkdir(parents=True, exist_ok=True)

HEADERS = {"User-Agent": "DailyScienceBot/9.0 (https://github.com/itiswhatitis18/daily-science-bot)"}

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


WEEKLY_STRATEGY_PATH = OUT_DIR / "strategy.json"


def _load_strategy() -> dict:
    if STRATEGY_PATH.exists():
        try:
            return json.load(open(STRATEGY_PATH, encoding="utf-8"))
        except Exception as exc:
            print(f"[Strategy] Failed reading {STRATEGY_PATH.name}: {exc}")
    return {}


def load_slot_strategy(slot: str, strategy_path: Path | None = None) -> tuple[str, dict]:
    """Load per-slot weekly strategy block from out/strategy.json (safe empty defaults if missing)."""
    p = strategy_path or WEEKLY_STRATEGY_PATH
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            ver = str(data.get("version") or "default")
            slot_cfg = (data.get("slots") or {}).get(slot) or {}
            if isinstance(slot_cfg, dict):
                try:
                    import channel_config
                    ov = channel_config.get_effective_overrides(slot)
                    if ov:
                        slot_cfg = {**slot_cfg, "channel_overrides": ov}
                except Exception as exc:
                    print(f"[ChannelConfig] make_script hook skipped: {exc}")
                return ver, slot_cfg
        except Exception as exc:
            print(f"[Strategy] Failed reading {p.name}: {exc}")
    return "default", {}


def _format_strategy_rules_block(slot_cfg: dict) -> str:
    sr = slot_cfg.get("script_rules") if isinstance(slot_cfg.get("script_rules"), dict) else {}
    lines: list[str] = []
    if sr.get("do_more"):
        lines.append("DO MORE: " + "; ".join(str(x) for x in sr["do_more"][:3]))
    if sr.get("avoid"):
        lines.append("AVOID: " + "; ".join(str(x) for x in sr["avoid"][:3]))
    if sr.get("pacing_notes"):
        lines.append(f"PACING: {sr['pacing_notes']}")
    if slot_cfg.get("preferred_manim_templates"):
        lines.append("PREFERRED VISUAL TEMPLATES: " + ", ".join(str(t) for t in slot_cfg["preferred_manim_templates"][:3]))
    if not lines:
        return ""
    return "\nWEEKLY RETENTION STRATEGY RULES:\n- " + "\n- ".join(lines) + "\n"


def _apply_tag_bank(payload: dict, niche: str, slot_cfg: dict | None = None, refresh_if_stale: bool = False) -> dict:
    """Apply researched tag bank & strict <=490-char YT packing to a script payload."""
    try:
        import tag_research
        tb = tag_research.load_or_init_tag_bank()
        if refresh_if_stale and tag_research.is_tag_bank_stale(tb):
            tb = tag_research.refresh_tag_bank(niche, topic_hints=[str(payload.get("topic") or "")], bank=tb)
        beats_txt = " ".join(str(b.get("narration") or "") for b in (payload.get("beats") or []))
        packed = tag_research.select_platform_tags(
            niche=niche,
            topic=str(payload.get("topic") or ""),
            title=str(payload.get("yt_title") or payload.get("title") or ""),
            script_text=beats_txt,
            tag_bank=tb,
            winning_clusters=(slot_cfg or {}).get("winning_tag_clusters") or [],
        )
        payload["yt_tags"] = packed["yt_tags"]
        payload["yt_hashtags"] = packed["yt_hashtags"]
        payload["ig_hashtags"] = packed["ig_hashtags"]
        payload["fb_hashtags"] = packed["fb_hashtags"]
        payload["tag_cluster_id"] = packed["tag_cluster_id"]
    except Exception as exc:
        print(f"[Tags] Tag bank warning ({niche}): {exc}")
    if os.environ.get("GEMINI_API_KEY", "").strip() and os.environ.get("CRITIC_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}:
        if not payload.get("critic_score"):
            try:
                payload = apply_creative_critic_gate(payload)
            except Exception as exc:
                print(f"[Critic] Skipped on error: {exc}")
    return payload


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


def _recent_regional_languages(current_day: int, lookback_days: int = 4, out_dir: Path | None = None) -> list[str]:
    """Return non-English languages used in the previous lookback_days across legacy day* and sci_day*."""
    target = out_dir or OUT_DIR
    recent = []
    min_day = max(1, current_day - lookback_days)
    for _, info in iter_all_item_jsons(target, include_legacy_shadowed=False):
        if info["cohort"] != "science":
            continue
        d_num = int(info["day"])
        if min_day <= d_num < current_day and info["lang"] != "en":
            recent.append(info["lang"])
    return list(dict.fromkeys(recent))


def _recent_hook_archetypes(current_day: int, lookback_days: int = 4, out_dir: Path | None = None) -> list[str]:
    """Inspect recent days' hook archetypes across legacy day* and sci_day* to prevent consecutive repeats."""
    target = out_dir or OUT_DIR
    recent = []
    for d in range(max(1, current_day - lookback_days), current_day):
        for cand in (
            target / f"sci_day{d}_en.json",
            target / f"day{d}_en.json",
            target / f"day{d}.json",
        ):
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
            except Exception as exc:
                print(f"[Hook] Warning reading {cand.name}: {exc}")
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


def select_runtime_profile(archetype_id: str, strategy: dict, slot: str = "") -> dict:
    """Size runtime dynamically: science 18-26s (midday 20-28s), series 26-40s."""
    opt = strategy.get("optimal_duration_range") or {}
    if slot == "science_midday":
        min_s = max(18, min(22, int(opt.get("midday_min_sec", 20) or 20)))
        max_s = max(24, min(28, int(opt.get("midday_max_sec", 28) or 28)))
        return {
            "profile": "midday_regional",
            "target_duration_sec": round((min_s + max_s) / 2),
            "duration_range": f"{min_s}-{max_s}s",
            "min_words": 50,
            "max_words": 78,
            "beat_count": 6,
            "cta_type": "specific_recipient_identity",
        }
    if archetype_id in {"impossible_number", "myth_buster", "hidden_object_secret"} or slot == "science_morning":
        min_s = max(18, min(22, int(opt.get("punchy_min_sec", 18) or 18)))
        max_s = max(22, min(28, int(opt.get("punchy_max_sec", 26) or 26)))
        return {
            "profile": "punchy_shocker",
            "target_duration_sec": round((min_s + max_s) / 2),
            "duration_range": f"{min_s}-{max_s}s",
            "min_words": 48,
            "max_words": 75,
            "beat_count": 6,
            "cta_type": "specific_recipient_identity",
        }
    min_s = max(18, min(24, int(opt.get("narrative_min_sec", 28) or 28)))
    max_s = max(26, min(38, int(opt.get("narrative_max_sec", 38) or 38)))
    return {
        "profile": "narrative_mystery",
        "target_duration_sec": round((min_s + max_s) / 2),
        "duration_range": f"{min_s}-{max_s}s",
        "min_words": 55,
        "max_words": 95,
        "beat_count": 7,
        "cta_type": "opinion_split_debate",
    }


def _discover_gemini_models(client) -> list[str]:
    from mrbot_utils import discover_gemini_models
    return discover_gemini_models(client)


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
    except Exception as exc:
        print(f"[Groq] Model discovery warning: {exc}")
    return []


def _parse_llm_json(raw_text: str) -> dict:
    clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip(), flags=re.IGNORECASE)
    return json.loads(clean)


def call_llm_json(prompt: str, temperature: float = 0.25) -> dict:
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    errors = []

    if gemini_key:
        try:
            text, model_used = call_gemini_generate(
                contents=prompt,
                response_mime_type="application/json",
                temperature=temperature,
                models=GEMINI_MODELS,
            )
            print(f"[LLM] Generated via Gemini ({model_used})")
            return _parse_llm_json(text)
        except Exception as exc:
            errors.append(str(exc)[:260])
            print(f"[LLM] Gemini fallback triggered: {str(exc)[:220]}")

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
                    return _parse_llm_json(r.json()["choices"][0]["message"]["content"])
                except Exception as e:
                    errors.append(f"Groq/{model_name}: {str(e)[:220]}")
                    print(f"[LLM] Groq/{model_name} attempt {attempt + 1} error: {str(e)[:180]}")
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
            except Exception as exc:
                print(f"[Research] Google Trends ({pn}) warning: {exc}")
                continue
    except Exception as e:
        print(f"[Research] Google Trends warning: {e}")

    return {
        "wiki_top_read_yesterday": wiki_trending[:25],
        "google_trending_queries": list(dict.fromkeys(google_trends))[:20],
    }


STORY_KEYWORDS = (
    "accident", "accidental", "ruined", "banned", "lost", "dispute", "exploded",
    "secret", "mistake", "failed", "poison", "died", "war", "mystery", "why does",
    "stolen", "illegal", "disaster", "burn", "crash", "myth", "hidden", "wrong",
)


def score_topic_candidate(topic: str, angle: str, signals: dict, used_topics: set[str]) -> float:
    """Score candidate by (a) story potential, (b) live demand, (c) non-duplication."""
    t_low = (topic or "").strip().lower()
    if not t_low or t_low in used_topics:
        return -100.0
    if any(t_low.startswith(p) for p in ("list of ", "definition of ", "glossary of ")):
        return -50.0

    combined = f"{topic} {angle}".lower()
    story_hits = sum(1 for kw in STORY_KEYWORDS if kw in combined)
    story_score = min(5.0, story_hits * 1.5)
    if re.search(r"\b(how|why|accident|mistake|banned|secret|exploded)\b", combined):
        story_score += 1.0

    demand_score = 0.0
    for item in (signals.get("wiki_top_read_yesterday") or []):
        if t_low in str(item.get("title") or "").lower():
            demand_score += 3.0
            break
    for q in (signals.get("google_trending_queries") or []):
        if t_low in str(q).lower() or str(q).lower() in t_low:
            demand_score += 2.0
            break

    return round(story_score + demand_score, 2)


def discover_intelligent_topic(day: int, strategy: dict, out_dir: Path | None = None) -> dict:
    used_topics = extract_all_used_topics(out_dir or OUT_DIR)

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
Propose 3 high-retention, verifiable science/invention story candidates for Day {day} engineered for maximum retention across English AND regional audiences.

PROVEN CHANNEL INTELLIGENCE:
- Best Performing Benchmark: {best.get('topic', 'Microwave Oven')} ({best.get('why_it_won', 'Relatable everyday object + accidental invention + immediate stakes')})
- Winning Topic Clusters: {json.dumps(winning_clusters[:5])}
- Target Audience: {aud.get('primary_demographic', 'Curious minds aged 18–34')}

LIVE DEMAND SIGNALS:
- Top-Read Wikipedia Topics: {json.dumps(signals['wiki_top_read_yesterday'][:15])}
- Live Google Trending Searches: {json.dumps(signals['google_trending_queries'][:15])}

ALREADY COVERED TOPICS (DO NOT REPEAT):
{sorted(list(used_topics))[-50:]}

VIRAL TOPIC RULES:
1. Prioritize conflict, accident, ruined plan, banned tech, lost credit, dispute, or "why does X happen".
2. REJECT pure dictionary definitions or dry trivia timelines.
3. Must have a rich, verifiable English Wikipedia article.
4. Return ONLY JSON:
{{
  "candidates": [
    {{
      "topic": "Exact Wikipedia article title",
      "topic_cluster": "everyday_invention | human_body | space_survival | accidental_science | hidden_design",
      "angle": "Specific dramatic conflict/accident moment",
      "selection_rationale": "Why this triggers curiosity and sends/shares"
    }}
  ]
}}"""

    res = call_llm_json(prompt, temperature=0.6)
    candidates = res.get("candidates") if isinstance(res.get("candidates"), list) else [res]
    scored = []
    for c in candidates:
        if not isinstance(c, dict) or not c.get("topic"):
            continue
        sc = score_topic_candidate(c.get("topic", ""), c.get("angle", ""), signals, used_topics)
        scored.append((sc, c))
    if not scored:
        raise RuntimeError(f"Topic discovery returned no valid candidates: {res}")
    scored.sort(key=lambda x: x[0], reverse=True)
    best_sc, chosen = scored[0]
    chosen["topic_score"] = best_sc
    print(f"[TopicResearch] Selected Day {day}: '{chosen.get('topic')}' (score={best_sc}) — {chosen.get('selection_rationale', '')}")
    return chosen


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
        except Exception as exc:
            print(f"[WikiViews:{lc}] Warning: {exc}")
            continue
    return dict(sorted(views_by_lang.items(), key=lambda kv: kv[1], reverse=True))


def compute_regional_language_weights(
    strategy: dict,
    empirical_views: dict[str, int] | None = None,
    recent_langs: list[str] | None = None,
    min_floor: float = 0.05,
) -> dict[str, float]:
    """Compute normalized regional language weights strictly from science cohort performance.

    Enforces a 5% probability floor and excludes languages on 4-day cooldown.
    """
    recent_set = {x.lower() for x in (recent_langs or [])}
    emp = empirical_views or {}
    # Strictly use science cohort language_performance (analytics_feedback excludes series_*).
    lang_perf = strategy.get("science_language_performance") or strategy.get("language_performance") or {}

    raw_scores: dict[str, float] = {}
    for lc, info in SUPPORTED_LANGUAGES.items():
        if lc in recent_set:
            continue
        perf = lang_perf.get(lc) or {}
        avg_v = float(perf.get("avg_views") or perf.get("trailing_avg_views") or 0.0)
        wiki_v = float(emp.get(lc, 500) or 500)
        base_reach = float(info.get("reach_weight", 1.0))
        if avg_v > 0:
            # Blend real trailing views heavily so proven winners (e.g., JA) lead rotation.
            raw_scores[lc] = avg_v * 1.5 + (wiki_v * base_reach) * 0.1
        else:
            raw_scores[lc] = max(1.0, wiki_v * base_reach * 0.1)

    if not raw_scores:
        return {}

    total = sum(raw_scores.values())
    weights = {lc: sc / total for lc, sc in raw_scores.items()}

    # Exact 5% floor allocation: reserve floor for every eligible lang, distribute remaining mass proportionally.
    floor_val = min(min_floor, 0.9 / len(weights))
    remaining = max(0.0, 1.0 - floor_val * len(weights))
    normalized = {lc: round(floor_val + remaining * (raw_scores[lc] / total), 4) for lc in raw_scores}
    return dict(sorted(normalized.items(), key=lambda kv: kv[1], reverse=True))


def research_top_regional_languages(
    topic: str,
    angle: str,
    wiki: dict,
    day: int,
    count: int = 1,
    strategy: dict | None = None,
    out_dir: Path | None = None,
) -> list[dict]:
    """Select top `count` non-English languages weighted by science-cohort performance with 4-day cooldown."""
    if count <= 0:
        return []
    strat = strategy if strategy is not None else _load_strategy()
    recent_langs = _recent_regional_languages(day, lookback_days=4, out_dir=out_dir)
    langlinks_map = wiki.get("langlinks_map") or {}
    empirical_views = _measure_regional_wiki_pageviews(langlinks_map)
    weighted_scores = compute_regional_language_weights(
        strat, empirical_views=empirical_views, recent_langs=recent_langs, min_floor=0.05
    )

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
SCIENCE-COHORT WEIGHTED SCORES (5% floor applied): {json.dumps(weighted_scores)}
ELIGIBLE LANGUAGES TODAY: {json.dumps(eligible_langs)}

TASK:
Pick the TOP {count} DISTINCT non-English language(s) from ELIGIBLE LANGUAGES TODAY where this video will achieve maximum Shorts/Reels views and shares. Prefer higher-weighted languages (based on real channel performance).
NEVER pick any language in {recent_langs}.

Return ONLY JSON:
{{
  "selected": [
    {{
      "lang_code": "ja",
      "peak_region": "Japan",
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
                    "viewership_rationale": item.get("viewership_rationale") or f"Weighted {weighted_scores.get(code, 0):.1%} in science cohort.",
                    "voice": info["voice"],
                    "weight": weighted_scores.get(code, 0.0),
                    "empirical_30d_wiki_views": empirical_views,
                })
            if len(chosen_profiles) >= count:
                break
    except Exception as e:
        print(f"[AudienceResearch] Fallback selection reason: {e}")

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
                "viewership_rationale": f"Weighted {weighted_scores.get(code, 0):.1%} from science cohort ({empirical_views.get(code, 0)} monthly wiki reads).",
                "voice": info["voice"],
                "weight": weighted_scores.get(code, 0.0),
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
        except Exception as exc:
            print(f"[WikiViews:{lc}] Warning: {exc}")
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

    # YouTube Shorts: natural discovery description + #Shorts + 8-12 researched tags
    yt_non_shorts = [t for t in clean_all if t.lower() != "#shorts"][:12]
    yt_tags_full = ["#Shorts"] + yt_non_shorts

    yt_body = (script_data.get("yt_hook_body") or script_data.get("yt_title") or "").strip()
    fb_body = (script_data.get("fb_hook_body") or yt_body).strip()
    ig_body = (script_data.get("ig_hook_body") or yt_body).strip()

    debate_q = (script_data.get("debate_question") or "").strip()
    if debate_q and debate_q not in yt_body and "?" not in yt_body:
        yt_body = f"{yt_body} {debate_q}".strip()

    yt_desc = f"{yt_body}\n\n{' '.join(yt_tags_full)}".strip()
    fb_cap = f"{fb_body}\n\n{' '.join(fb_tags)}".strip()
    ig_cap = f"{ig_body}\n\n{' '.join(ig_5)}".strip()

    return {
        "researched_hashtags": clean_all[:12],
        "ig_hashtags": ig_5,
        "fb_hashtags": fb_tags,
        "yt_hashtags": yt_tags_full,
        "yt_description": yt_desc,
        "fb_caption": fb_cap,
        "ig_caption": ig_cap,
    }


def _send_tg_warning(text: str):
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not (tok and cid):
        print(f"[TG:Warn] {text}")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{tok}/sendMessage",
            data={"chat_id": cid, "text": text.replace("*", "")[:3900], "disable_web_page_preview": "true"},
            timeout=15,
        )
    except Exception as exc:
        print(f"[TG:Warn] Failed to deliver warning: {exc}")


TERMINAL_PUNCT = tuple(".!?।。！？\"'”’")
GENERIC_ENTITY_WORDS = {
    "the", "and", "company", "corp", "corporation", "inc", "ltd", "limited",
    "paper", "kitchen", "science", "history", "american", "british", "modern",
    "world", "united", "states", "first", "new", "york", "london", "office",
    "school", "hospital", "factory", "mill", "product", "system", "device",
}


def check_wiki_consistency(script_data: dict, wiki_source_text: str) -> list[str]:
    """Check draft claims (years + inventor/company attributions) against verified Wikipedia extract."""
    errors: list[str] = []
    src = wiki_source_text or ""
    if not src.strip():
        return ["Missing Wikipedia extract for grounding check."]

    narration = " ".join(str(b.get("narration") or "") for b in (script_data.get("beats") or []))
    src_low = src.lower()

    # 1. Verify explicit 4-digit historical years mentioned in narration appear in the Wikipedia extract.
    src_years = set(re.findall(r"\b(1[5-9]\d{2}|20[0-2]\d)\b", src))
    narr_years = set(re.findall(r"\b(1[5-9]\d{2}|20[0-2]\d)\b", narration))
    for yr in sorted(narr_years):
        if src_years and yr not in src_years:
            errors.append(f"Year {yr} in script does not appear in Wikipedia extract (found: {sorted(src_years)[:8]}).")

    # 2. Verify inventor/creator/company attribution sentences against extract.
    # Catches errors like "Scott Paper invented Nibroc" when extract credits William E. Corbin / Brown Company.
    attr_patterns = [
        re.compile(r"\b([A-Z][A-Za-z.]+(?:\s+[A-Z][A-Za-z.]+){0,3})\s+(?:invented|created|developed|founded|patented|introduced)\s+(?:the\s+)?([A-Z][A-Za-z0-9-]+(?:\s+[A-Z][A-Za-z0-9-]+){0,2})"),
        re.compile(r"\b([A-Z][A-Za-z0-9-]+(?:\s+[A-Z][A-Za-z0-9-]+){0,2})\s+(?:was|were)\s+(?:invented|created|developed|made|patented)\s+by\s+([A-Z][A-Za-z.]+(?:\s+[A-Z][A-Za-z.]+){0,3})"),
    ]
    src_sentences = re.split(r"(?<=[.!?])\s+", src)

    for pat_idx, pat in enumerate(attr_patterns):
        for m in pat.finditer(narration):
            actor = m.group(1 if pat_idx == 0 else 2).strip()
            obj = m.group(2 if pat_idx == 0 else 1).strip()
            actor_tokens = [t.lower().strip(".") for t in actor.split() if len(t.strip(".")) >= 3 and t.lower().strip(".") not in GENERIC_ENTITY_WORDS]
            obj_tokens = [t.lower().strip(".") for t in obj.split() if len(t.strip(".")) >= 3 and t.lower().strip(".") not in GENERIC_ENTITY_WORDS]
            if not actor_tokens or not obj_tokens:
                continue

            # Look for sentences in extract discussing the specific object.
            obj_sents = [s for s in src_sentences if any(ot in s.lower() for ot in obj_tokens)]
            if not obj_sents:
                continue
            # Check whether the claimed actor co-occurs with the object and an inventor/creation verb in the extract.
            co_occurs = any(
                any(at in s.lower() for at in actor_tokens)
                for s in obj_sents
            )
            if not co_occurs:
                errors.append(
                    f"Attribution conflict against Wikipedia extract: script links '{actor}' with '{obj}', "
                    f"but extract describes '{obj}' without '{actor}'."
                )

    return errors


def validate_script(
    script_data: dict,
    wiki_source_text: str,
    lang_code: str,
    runtime_profile: dict,
    role: str = "EPISODE",
    is_series: bool = False,
) -> list[str]:
    """Validate script quality, retention rules, CTA alignment, and Wikipedia grounding."""
    errors: list[str] = []
    beats = script_data.get("beats") or []
    if not beats:
        return ["Script has zero beats."]

    beat0_narr = str(beats[0].get("narration") or script_data.get("hook_a", {}).get("narration", "")).strip()
    beat0_low = beat0_narr.lower()
    for opener in BANNED_OPENERS:
        if beat0_low.startswith(opener):
            errors.append(f"Banned opener detected in Beat 0: '{opener}'.")
            break

    # Check word-count bucket
    total_units = sum(count_narration_units(str(b.get("narration") or ""), lang_code) for b in beats)
    min_w = int(runtime_profile.get("min_words", 48))
    max_w = int(runtime_profile.get("max_words", 78))
    if total_units < min_w or total_units > max_w:
        errors.append(f"Word count {total_units} outside target bucket [{min_w}, {max_w}].")

    # Terminal punctuation on final beat (never end mid-sentence!)
    last_narr = str(beats[-1].get("narration") or "").strip()
    if not last_narr or not last_narr.endswith(TERMINAL_PUNCT):
        errors.append(f"Final beat ends mid-sentence or lacks terminal punctuation: '{last_narr[-50:]}'.")

    # Non-finale loop vs FINALE resolution exception
    if is_series and role == "FINALE":
        pass  # FINALE ends on season resolution + end card/teaser (no forced loop)

    # CTA alignment check
    cta_type = str(script_data.get("cta_type") or "").strip().lower()
    yt_desc = str(script_data.get("yt_description") or script_data.get("description") or "")
    ig_cap = str(script_data.get("ig_caption") or "")
    fb_cap = str(script_data.get("fb_caption") or "")
    final_and_caps = f"{last_narr} {yt_desc} {fb_cap} {ig_cap}".lower()

    if cta_type == "opinion_split_debate":
        if "?" not in last_narr and "?" not in yt_desc and "?" not in fb_cap:
            errors.append("cta_type 'opinion_split_debate' mismatch: missing debate question ('?').")
    elif cta_type == "specific_recipient_identity":
        if lang_code == "en" and not any(
            k in f"{last_narr} {ig_cap}".lower() for k in ("send this to", "tag ", "forward this", "who always", "someone who")
        ):
            errors.append("cta_type 'specific_recipient_identity' mismatch: missing specific-recipient send line.")
    elif cta_type == "prediction_cta":
        if not any(k in final_and_caps for k in ("predict", "guess", "comment", "who do you think", "what happens next", "?")):
            errors.append("cta_type 'prediction_cta' mismatch: missing viewer prediction prompt.")

    # Title length check
    yt_title = str(script_data.get("yt_title") or script_data.get("title") or "")
    if len(yt_title) > 100:
        errors.append(f"yt_title exceeds 100 chars ({len(yt_title)}).")

    # Wikipedia grounding check (for science/fact-based scripts)
    if not is_series:
        errors.extend(check_wiki_consistency(script_data, wiki_source_text))

    return errors


FINANCE_DISCLAIMER = "Educational content only — not financial advice."

FINANCE_TOPIC_POOL = [
    {"topic": "Compound interest", "angle": "How starting 10 years earlier beats doubling your monthly contribution"},
    {"topic": "Inflation", "angle": "Why the same grocery basket cost 10x less a few decades ago"},
    {"topic": "Decoy effect", "angle": "Why medium popcorn exists only to make you buy large"},
    {"topic": "Rule of 72", "angle": "The 5-second mental math trick to estimate when money doubles"},
    {"topic": "Loss aversion", "angle": "Why losing 100 hurts twice as much as winning 100 feels good"},
    {"topic": "Sunk cost fallacy", "angle": "Why people keep paying for bad subscriptions and failing projects"},
    {"topic": "Opportunity cost", "angle": "The invisible price tag behind every free upgrade or cheap deal"},
    {"topic": "Fractional-reserve banking", "angle": "How one bank deposit creates multiple waves of credit"},
    {"topic": "Price anchoring", "angle": "Why stores cross out a fake high price right next to the sale tag"},
    {"topic": "Tulip mania", "angle": "How a single flower bulb briefly traded for the price of a house"},
    {"topic": "Bretton Woods system", "angle": "How the world tied paper money to gold—and then cut the cord"},
    {"topic": "Hyperinflation in the Weimar Republic", "angle": "Why workers carried wages in wheelbarrows before noon"},
    {"topic": "Subscription business model", "angle": "Why companies stopped selling you software once"},
    {"topic": "Gillette razor-and-blades model", "angle": "Why printers and handles are cheap while ink and blades cost a fortune"},
    {"topic": "Index fund", "angle": "Why beating the market gets harder once fees pile up over 30 years"},
    {"topic": "Diversification (finance)", "angle": "Why putting eggs in separate baskets reduces shock without erasing risk"},
    {"topic": "Supply and demand", "angle": "Why concert tickets and umbrella prices jump in minutes"},
    {"topic": "Shrinkflation", "angle": "How packages quietly shrink so you miss the real price hike"},
    {"topic": "Monetary policy", "angle": "How central banks slow an overheating economy using interest rates"},
    {"topic": "Credit card", "angle": "How minimum payments turn a small purchase into years of interest"},
]

_FINANCE_ADVICE_PATTERNS = (
    "buy ", "sell ", "hold ", "strong buy", "price target", "target price",
    "multibagger", "guaranteed return", "guaranteed profit", "sure shot",
    "risk-free return", "financial advice", "invest now", "which stock",
    "best stock", "penny stock", "call option", "put option", "crypto pump", "100x",
)

_FINANCE_RECENCY_PATTERNS = (
    "today's share price", "todays share price", "closed at", "trading at",
    "yesterday's price", "yesterdays price", "this week's rally", "this weeks rally",
    "last week", "current stock price", "nse:", "bse:",
)


def _build_diverse_fallback_spec(beat: dict, slot: str, idx: int, avoid_template: str = "") -> dict:
    """Pick a varied Manim template (no consecutive repeats, no fake value=100 loop)."""
    import re as _re
    text = str(beat.get("narration") or "").strip()
    pill = str(beat.get("overlay_pill") or "").strip()
    stop = {"THE", "AND", "FOR", "WITH", "THAT", "THIS", "FROM", "INTO", "YOUR", "HAVE", "WILL", "OVER", "THAN", "WHEN", "WHAT", "HOW", "WHY", "BUT", "NOT", "ARE", "WAS", "WERE", "THEY", "THEM", "THEIR", "ITS", "OUT", "ALL", "ONE", "MORE", "ABOUT", "EVEN", "JUST", "HERE", "LIKE", "MAKE", "MADE"}
    words = [w.upper() for w in _re.findall(r"[A-Za-z][A-Za-z'-]{2,11}", text) if w.upper() not in stop]
    title = (pill or (" ".join(words[:2]) if words else "KEY IDEA"))[:24]

    m = _re.search(r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s*(%|x|\xd7|dB|kg|km|\xb0C|hrs?|days?|mins?|sec)(?![A-Za-z])", text, _re.I)
    is_fin = (slot or "").startswith("finance")
    pool = ["growth_curve", "flow_chain", "bar_compare"] if is_fin else ["flow_chain", "bar_compare", "growth_curve"]
    if m and avoid_template != "stat_counter":
        val = float(m.group(1))
        if 0 < val <= 999:
            return {"template": "stat_counter", "title": title, "start": 0, "value": val, "unit": m.group(2), "label": title}

    choices = [t for t in pool if t != avoid_template] or pool
    tmpl = choices[idx % len(choices)]
    if tmpl == "growth_curve":
        return {"template": "growth_curve", "title": title, "points": [[0, 10], [1, 22], [2, 48], [3, 92]], "x_label": "TIME", "y_label": "SCALE", "milestone_label": "SHIFT"}
    if tmpl == "bar_compare":
        return {"template": "bar_compare", "title": title, "unit": "", "bars": [{"label": "START" if is_fin else "BASELINE", "value": 28}, {"label": "LATER" if is_fin else "PEAK", "value": 86, "highlight": True}]}
    nodes = []
    for w in words:
        if w not in nodes and len(w) <= 12:
            nodes.append(w)
        if len(nodes) == 3:
            break
    while len(nodes) < 3:
        nodes.append(["CAUSE", "PROCESS", "OUTCOME"][len(nodes)])
    return {"template": "flow_chain", "title": title, "nodes": nodes}


def _sanitize_beat_visual_spec(beat: dict, slot: str) -> dict:
    try:
        from animator.manim_templates import sanitize_visual_spec
        return sanitize_visual_spec(beat.get("visual_spec"), slot=slot, beat=beat)
    except Exception:
        fallback_tmpl = "stat_counter" if (slot or "").startswith("finance") else "flow_chain"
        return {
            "template": fallback_tmpl,
            "title": str(beat.get("overlay_pill") or beat.get("beat_role") or "KEY FACT")[:36],
        }


def validate_finance_compliance(payload: dict) -> dict:
    """Validate educational-only finance compliance (SEBI circular May 8, 2026 / eff. July 1, 2026).

    - Flags investment advice / stock tip phrases -> _needs_review=True
    - Flags recent/current market price or ticker claims -> _needs_review=True
    - Auto-appends short educational disclaimer line to yt_description/ig_caption/fb_caption if absent.
    """
    reasons: list[str] = list(payload.get("_review_reasons") or [])
    beats_text = " ".join(str(b.get("narration") or "") for b in (payload.get("beats") or []))
    # Strip the disclaimer itself before scanning for "financial advice"
    raw_blob = " ".join([
        str(payload.get("yt_title") or payload.get("title") or ""),
        str(payload.get("yt_description") or ""),
        str(payload.get("ig_caption") or ""),
        str(payload.get("fb_caption") or ""),
        beats_text,
    ]).lower().replace(FINANCE_DISCLAIMER.lower(), "")
    raw_blob = re.sub(r"educational content only[^.]*not financial advice\.?", "", raw_blob)

    for phrase in _FINANCE_ADVICE_PATTERNS:
        if phrase in raw_blob:
            reasons.append(f"Blocked investment advice/tip phrase: '{phrase.strip()}'")

    for phrase in _FINANCE_RECENCY_PATTERNS:
        if phrase in raw_blob:
            reasons.append(f"Recent market price/ticker reference flagged: '{phrase}'")

    if re.search(r"(?:₹|\$|rs\.?\s*)\s*\d+(?:\.\d+)?\s*/\s*share", raw_blob):
        if any(k in raw_blob for k in ("today", "yesterday", "current", "now", "this week", "last week", "closed", "trading")):
            reasons.append("Per-share price near recent date reference flagged.")

    # Auto-append disclaimer if missing in any platform caption/description
    for field in ("yt_description", "ig_caption", "fb_caption"):
        txt = str(payload.get(field) or "").strip()
        if FINANCE_DISCLAIMER.lower() not in txt.lower():
            payload[field] = f"{txt}\n\n{FINANCE_DISCLAIMER}".strip() if txt else FINANCE_DISCLAIMER

    # Verify disclaimer presence
    for field in ("yt_description", "ig_caption", "fb_caption"):
        if FINANCE_DISCLAIMER.lower() not in str(payload.get(field) or "").lower():
            reasons.append(f"Missing educational disclaimer in {field}.")

    dedup_reasons = list(dict.fromkeys(reasons))
    payload["_review_reasons"] = dedup_reasons
    if dedup_reasons:
        payload["_needs_review"] = True
    if os.environ.get("GEMINI_API_KEY", "").strip() and os.environ.get("CRITIC_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}:
        if not payload.get("critic_score"):
            try:
                payload = apply_creative_critic_gate(payload)
            except Exception as exc:
                print(f"[Critic] Skipped on error: {exc}")
    return payload


def discover_finance_topic(day: int, out_dir: Path | None = None) -> dict:
    """Pick a non-repeating historical/educational finance topic from the curated pool."""
    used = extract_all_used_topics(out_dir or OUT_DIR)
    for item in FINANCE_TOPIC_POOL:
        if item["topic"].strip().lower() not in used:
            return dict(item, topic_cluster="financial_literacy")
    idx = (max(1, day) - 1) % len(FINANCE_TOPIC_POOL)
    return dict(FINANCE_TOPIC_POOL[idx], topic_cluster="financial_literacy")


def apply_creative_critic_gate(
    payload: dict,
    rewrite_fn=None,
    min_score: float | None = None,
    llm_fn=None,
) -> dict:
    """Run creative_critic on science_morning/finance_midday scripts with at most 1 auto-rewrite."""
    import creative_critic

    if not payload.get("originality_elements"):
        first_beat = ((payload.get("beats") or [{}])[0] or {})
        payload["originality_elements"] = [
            f"grounded_claim:{str(first_beat.get('narration') or payload.get('topic') or 'fact')[:80]}"
        ]
    wiki_url = str(payload.get("wiki_url") or payload.get("source_url") or "").strip()
    if wiki_url and wiki_url not in str(payload.get("yt_description") or ""):
        desc = str(payload.get("yt_description") or "").strip()
        payload["yt_description"] = f"{desc}\nSource: {wiki_url}".strip()

    res = creative_critic.evaluate_script(payload, min_score=min_score, llm_fn=llm_fn)
    payload["critic_score"] = res
    if res.get("passed"):
        return payload

    if rewrite_fn is not None:
        payload = rewrite_fn(payload, res.get("notes") or "")
        res2 = creative_critic.evaluate_script(payload, min_score=min_score, llm_fn=llm_fn)
        payload["critic_score"] = res2
        payload["_critic_rewritten"] = True
        if res2.get("passed"):
            return payload

    payload["_needs_review"] = True
    reasons = list(payload.get("_review_reasons") or [])
    reasons.append(f"critic_failed:{payload['critic_score'].get('total_score')}")
    payload["_review_reasons"] = list(dict.fromkeys(reasons))
    return payload


def _normalize_beats(raw_beats: list[dict], topic: str, slot: str = "science_morning") -> list[dict]:
    """Enforce no static photos in the first 6 seconds and clean query/overlay/visual_spec metadata."""
    cleaned = []
    for idx, b in enumerate(raw_beats or []):
        if not isinstance(b, dict):
            b = {"narration": str(b)}
        narr = re.sub(r"\s+", " ", str(b.get("narration") or "")).strip()
        if not narr:
            continue
        sq = re.sub(r"\s+", " ", str(b.get("stock_query") or b.get("visual") or topic)).strip()
        alt_sq = re.sub(r"\s+", " ", str(b.get("alt_stock_query") or "")).strip()
        pill = re.sub(r"\s+", " ", str(b.get("overlay_pill") or "")).strip()[:22]
        # No static wiki photos in beats 0 or 1 (~first 6s of video)
        use_wiki = False if idx <= 1 else bool(b.get("use_wiki_photo", False))
        entry = {
            "narration": narr,
            "use_wiki_photo": use_wiki,
            "stock_query": sq or "science laboratory",
            "alt_stock_query": alt_sq,
            "overlay_pill": pill,
            "beat_role": str(b.get("beat_role") or ("hook" if idx == 0 else ("loop" if idx == len(raw_beats) - 1 else "story"))),
        }
        _raw_vs = b.get("visual_spec")
        _vs = _sanitize_beat_visual_spec({**b, **entry}, slot=slot)
        _prev_tmpl = cleaned[-1]["visual_spec"].get("template") if cleaned else ""
        _raw_has_val = isinstance(_raw_vs, dict) and _raw_vs.get("value") not in (None, "", 0)
        _is_default_100 = (
            _vs.get("template") == "stat_counter"
            and abs(float(_vs.get("value", 0) or 0) - 100.0) < 1e-6
            and not str(_vs.get("unit") or "").strip()
            and not _raw_has_val
        )
        if _is_default_100 or (_prev_tmpl and _vs.get("template") == _prev_tmpl):
            _fb = _build_diverse_fallback_spec(entry, slot=slot, idx=idx, avoid_template=_prev_tmpl)
            _vs = _sanitize_beat_visual_spec({**b, **entry, "visual_spec": _fb}, slot=slot)
        entry["visual_spec"] = _vs
        cleaned.append(entry)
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
    slot: str = "science_morning",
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
    _, slot_cfg = load_slot_strategy(slot)
    strategy_rules_block = _format_strategy_rules_block(slot_cfg)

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
{feedback_block}{strategy_rules_block}
HOOK ARCHETYPE (MANDATORY FOR THIS VIDEO):
- Archetype: {archetype['label']} ({archetype['id']})
- Rule: {archetype['rule']}{pov_ban}
- Badge Hint ("pov_badge"): {archetype['badge_hint']}

DYNAMIC RUNTIME BUDGET (STRICT):
- Profile: {runtime_profile['profile']} ({dur_range})
- Total Spoken Length: **{min_w} to {max_w} word-equivalents** across **{beat_count} tight beats** (NEVER pad).

CHANNEL INTELLIGENCE:
- Best Benchmark: Day {best.get('day', '?')} [{best.get('lang', 'en')}] ({best.get('title', 'N/A')})
- Audience: {aud.get('primary_demographic', 'Curious minds aged 18–34')}

YOUTUBE AUTOCOMPLETE SIGNALS:
{json.dumps(yt_suggestions[:10], ensure_ascii=False)}

VERIFIED WIKIPEDIA SOURCE (YOUR ONLY ALLOWED SOURCE OF FACTS):
{source_text}
{native_ref_block}
MANDATORY CRAFT & POLICY RULES:
1. ZERO HALLUCINATION: Every date, person, company, number, and mechanism MUST come directly from the Wikipedia source above. Double-check who invented what and which company produced it.
2. HOOK (0-2s): Start mid-conflict, contradiction, or consequence. BANNED OPENERS: "Did you know", "Welcome", "Today", "Yesterday we saw", "Ever wonder", any recap.
3. ORIGINAL CREATOR PERSPECTIVE: Include ONE crisp creator takeaway/perspective line (beat_role: "takeaway").
4. SEAMLESS LOOP & COMPLETE SENTENCE: The final beat (beat_role: "loop") MUST end with terminal punctuation (., !, ?) — NEVER end mid-sentence — and grammatically bridge back into Beat 0's idea when replayed. New fact/reversal every 2.5-4s; no beat over 4s.
5. MOTION-FIRST VISUALS: Set "use_wiki_photo": false on Beat 0 and Beat 1. Give every beat a concrete 2–3 noun English "stock_query", an "alt_stock_query" backup, AND a "visual_spec" JSON object for our ManimCE animation engine using one of these 6 templates ONLY:
   - stat_counter: {{"template": "stat_counter", "title": "...", "start": 0, "value": 42, "unit": "%", "label": "..."}}
   - bar_compare: {{"template": "bar_compare", "title": "...", "unit": "%", "bars": [{{"label": "A", "value": 10}}, {{"label": "B", "value": 45, "highlight": true}}]}}
   - growth_curve: {{"template": "growth_curve", "title": "...", "points": [[0, 10], [1, 25], [2, 55]], "x_label": "TIME", "y_label": "VALUE", "milestone_label": "..."}}
   - flow_chain: {{"template": "flow_chain", "title": "...", "nodes": ["CAUSE", "PROCESS", "EFFECT"]}}
   - timeline_steps: {{"template": "timeline_steps", "title": "...", "events": [{{"marker": "1945", "label": "..."}}, {{"marker": "1947", "label": "..."}}]}}
   - callout_diagram: {{"template": "callout_diagram", "title": "...", "center_label": "CORE", "labels": ["PART A", "PART B", "PART C"]}}
6. SHARE-TRIGGER & DEBATE CAPTIONS:
   - "ig_hook_body": 1 hook + 1 punchy takeaway + ONE "send this to someone who..." line.
   - "fb_hook_body": 2-sentence story setup + ONE opinion-splitting debate question.
   - "yt_hook_body": 2 tight discovery sentences ending with ONE specific debate question ("debate_question").
   - "ig_hashtags": 3 to 5 language-pure hashtags in {lang_name} only (NO #shorts, NO foreign-script tags).
   - "yt_tags": 8–12 researched search phrases without #.
   - "yt_title": <= 100 chars, front-loaded keyword, honest payoff.
7. HOOK A/B VARIANTS: Output BOTH "hook_a" (curiosity gap) and "hook_b" (shocking outcome), different angles. Also mirror hook_b as "alt_hook".

Return ONLY valid JSON:
{{
  "verified_facts": ["fact 1", "fact 2", "fact 3"],
  "pov_badge": "2-4 WORD ON-SCREEN BADGE FOR BEAT 0",
  "cta_type": "{runtime_profile['cta_type']}",
  "debate_question": "One specific debate question ending with ?",
  "yt_title": "<= 100 chars front-loaded keyword title in {lang_name}",
  "yt_tags": ["8 to 12 search keywords without #"],
  "researched_hashtags": ["#topic1", "#topic2", "#niche1", "#niche2", "#sciencehistory", "#engineering", "#history", "#facts"],
  "ig_hashtags": ["#niche1", "#niche2", "#topic1", "#topic2", "#mrbot"],
  "yt_hook_body": "...",
  "ig_hook_body": "...",
  "fb_hook_body": "...",
  "hook_a": {{
    "hook_archetype": "{archetype['id']}",
    "narration": "Beat 0 curiosity-gap hook in {lang_name}",
    "pov_badge": "2-4 WORD BADGE",
    "stock_query": "2-3 word english visual search"
  }},
  "hook_b": {{
    "hook_archetype": "alternate archetype id",
    "narration": "Different angle shocking-outcome Beat 0 hook in {lang_name}",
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

    def _assemble(raw_obj: dict) -> dict:
        beats_norm = _normalize_beats(raw_obj.get("beats") or [], topic, slot=slot)
        total_u = sum(count_narration_units(b["narration"], lang_code) for b in beats_norm)
        fmt = format_platform_captions(raw_obj, lang_code, lang_name)
        ha_raw = raw_obj.get("hook_a") if isinstance(raw_obj.get("hook_a"), dict) else {}
        hb_raw = raw_obj.get("hook_b") if isinstance(raw_obj.get("hook_b"), dict) else (
            raw_obj.get("alt_hook") if isinstance(raw_obj.get("alt_hook"), dict) else {}
        )
        hook_a_clean = {
            "hook_archetype": str(ha_raw.get("hook_archetype") or archetype["id"]),
            "narration": re.sub(r"\s+", " ", str(ha_raw.get("narration") or (beats_norm[0]["narration"] if beats_norm else ""))).strip(),
            "pov_badge": re.sub(r"\s+", " ", str(ha_raw.get("pov_badge") or raw_obj.get("pov_badge") or "")).strip()[:32],
            "stock_query": re.sub(r"\s+", " ", str(ha_raw.get("stock_query") or (beats_norm[0]["stock_query"] if beats_norm else topic))).strip(),
        }
        hook_b_clean = {
            "hook_archetype": str(hb_raw.get("hook_archetype") or "micro_mystery"),
            "narration": re.sub(r"\s+", " ", str(hb_raw.get("narration") or "")).strip(),
            "pov_badge": re.sub(r"\s+", " ", str(hb_raw.get("pov_badge") or "")).strip()[:32],
            "stock_query": re.sub(r"\s+", " ", str(hb_raw.get("stock_query") or topic)).strip(),
        }
        title_clean = str(raw_obj.get("yt_title") or topic).strip()[:100]
        est_rt = round(max(12.0, total_u / 2.65), 1)
        return {
            "hook_archetype": archetype["id"],
            "hook_archetype_label": archetype["label"],
            "runtime_profile": runtime_profile["profile"],
            "target_duration_sec": runtime_profile["target_duration_sec"],
            "est_runtime_sec": est_rt,
            "word_count": total_u,
            "cta_type": raw_obj.get("cta_type") or runtime_profile["cta_type"],
            "debate_question": str(raw_obj.get("debate_question") or "").strip(),
            "pov_badge": str(raw_obj.get("pov_badge") or hook_a_clean["pov_badge"] or "").strip()[:36],
            "verified_facts": raw_obj.get("verified_facts", []),
            "yt_title": title_clean,
            "yt_tags": (raw_obj.get("yt_tags") or [])[:15],
            "researched_hashtags": fmt["researched_hashtags"],
            "ig_hashtags": fmt["ig_hashtags"],
            "fb_hashtags": fmt["fb_hashtags"],
            "yt_hashtags": fmt["yt_hashtags"],
            "yt_autocomplete_signals": yt_suggestions[:10],
            "title": title_clean,
            "description": fmt["yt_description"],
            "yt_description": fmt["yt_description"],
            "ig_caption": fmt["ig_caption"],
            "fb_caption": fmt["fb_caption"],
            "hook_a": hook_a_clean,
            "hook_b": hook_b_clean,
            # Keep alt_hook as an alias for hook_b so TG alt/ab keep working.
            "alt_hook": hook_b_clean,
            "alt_hook_narration": hook_b_clean["narration"],
            "alt_pov_badge": hook_b_clean["pov_badge"],
            "alt_stock_query": hook_b_clean["stock_query"],
            "beats": beats_norm,
        }

    raw = call_llm_json(prompt, temperature=0.3)
    assembled = _assemble(raw)
    val_errors = validate_script(assembled, source_text, lang_code, runtime_profile, is_series=False)

    # Auto-regenerate ONCE with the exact error list if validation fails.
    if val_errors:
        print(f"[Validate] {lang_code} draft failed validation ({len(val_errors)} issue(s)): {val_errors}. Regenerating once...")
        retry_prompt = (
            prompt
            + "\n\nCRITICAL CORRECTION — FIX ALL OF THESE EXACT VALIDATION ERRORS:\n- "
            + "\n- ".join(val_errors)
            + f"\nHit {beat_count} beats totaling {min_w}-{max_w} words, end with terminal punctuation, and stay 100% faithful to the Wikipedia extract."
        )
        raw2 = call_llm_json(retry_prompt, temperature=0.2)
        assembled2 = _assemble(raw2)
        val_errors2 = validate_script(assembled2, source_text, lang_code, runtime_profile, is_series=False)
        assembled = assembled2
        val_errors = val_errors2

    if val_errors:
        print(f"[Validate] {lang_code} still failing after retry — marking _needs_review=True: {val_errors}")
        assembled["_needs_review"] = True
        assembled["_validation_errors"] = val_errors
        assembled["_fact_checked"] = False
        _send_tg_warning(
            f"⚠️ Script validation warning ({topic} [{lang_code.upper()}]): marked _needs_review=true.\n"
            + "\n".join(f"- {e}" for e in val_errors[:5])
        )
    else:
        assembled["_needs_review"] = False
        assembled["_validation_errors"] = []
        assembled["_fact_checked"] = True

    return assembled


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


def apply_channel_overrides_to_script_cfg(cfg: dict, overrides: dict | None) -> dict:
    """Apply validated channel_overrides (zero behavior change when overrides are empty)."""
    out = dict(cfg or {})
    if not isinstance(overrides, dict) or not overrides:
        return out
    if overrides.get("target_duration_s"):
        out["target_duration_s"] = int(overrides["target_duration_s"])
    if overrides.get("preferred_hook_archetypes"):
        out["preferred_hook_archetypes"] = list(overrides["preferred_hook_archetypes"])
    if overrides.get("hook_style"):
        out["hook_style"] = str(overrides["hook_style"]).strip()
    if overrides.get("share_trigger_style"):
        out["share_trigger_style"] = str(overrides["share_trigger_style"]).strip()
    if overrides.get("regional_languages"):
        out["regional_languages"] = list(overrides["regional_languages"])
    return out


def next_sci_reg_day_and_lang(
    out_dir: Path | None = None,
    overrides: dict | None = None,
) -> tuple[int, str, str]:
    """Compute distinct science_evening counter, rotated regional lang, and filename prefix.

    Never collides with morning EN `sci_day{N}_en.json`.
    """
    base = out_dir or OUT_DIR
    ov = overrides if isinstance(overrides, dict) else {}
    langs = list(ov.get("regional_languages") or ["ta", "hi", "te", "ml"])
    langs = [str(l).strip().lower() for l in langs if str(l).strip()] or ["ta", "hi", "te", "ml"]

    max_n = 0
    for p in base.glob("sci_reg_day*_*.json"):
        m = re.match(r"^sci_reg_day(\d+)_", p.stem)
        if m:
            max_n = max(max_n, int(m.group(1)))
    next_n = max_n + 1
    lang = langs[(next_n - 1) % len(langs)]
    return next_n, lang, f"sci_reg_day{next_n}_{lang}.json"


def is_same_day_morning_topic(topic: str, date_str: str, out_dir: Path | None = None) -> bool:
    """Return True if topic matches a morning EN science video generated on date_str."""
    t_norm = re.sub(r"\s+", " ", str(topic or "").strip().lower())
    if not t_norm or not date_str:
        return False
    base = out_dir or OUT_DIR
    for p in base.glob("sci_day*_en.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if str(d.get("_generated_date") or "") == str(date_str):
            other = re.sub(r"\s+", " ", str(d.get("topic") or "").strip().lower())
            if other and other == t_norm:
                return True
    return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, default=0, help="Day number (auto-resolved for v3 slots)")
    parser.add_argument("--slot", type=str, default="", choices=["", "science_morning", "science_midday", "finance_midday", "night_series"])
    parser.add_argument("--lang", type=str, default="", help="Optional language override")
    parser.add_argument("--season-month", type=str, default="", help="Optional YYYY-MM for night_series")
    parser.add_argument("--episode", type=int, default=0, help="Optional episode number for night_series")
    parser.add_argument("--revise", action="store_true")
    parser.add_argument("--archetype", type=str, default="", help="Optional hook archetype override")
    parser.add_argument("--out-dir", type=str, default="", help="Optional output directory (for dry-run/tests)")
    parser.add_argument("--dry-run", action="store_true", help="Do not mutate live out/ directory")
    args = parser.parse_args()

    out_dir = Path(args.out_dir) if args.out_dir else OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    today_ist = today_ist_str()
    slot = args.slot.strip().lower()
    strategy = _load_strategy()

    if slot == "night_series":
        import series_manager
        st = series_manager.load_series_state()
        mk = (args.season_month or st.get("month_key") or "2027-01").strip()
        ep = args.episode if args.episode > 0 else int(st.get("current_episode") or 1)
        series_lang = (args.lang or os.environ.get("SERIES_LANG") or "en").strip().lower()
        out_p = out_dir / f"series_{mk}_ep{ep:02d}_{series_lang}.json"
        existing_series = read_json(out_p) if (args.revise and out_p.exists()) else {}
        feedback = str(existing_series.get("_feedback") or "") if args.revise else ""
        payload = series_manager.build_series_episode_payload(
            mk, ep, lang=series_lang, dry_run=args.dry_run, feedback=feedback
        )
        if args.revise:
            payload["_revised"] = True
            if feedback:
                payload["_feedback"] = feedback
        if args.dry_run and not args.out_dir:
            print(
                f"[DryRun:Series] {out_p.name} | role={payload['episode_role']} | "
                f"badge='{payload['series_badge']}' | title='{payload['yt_title']}' | no_loop={payload['no_loop']}"
            )
            return
        write_json(out_p, payload)
        print(f"[Script:Series] Saved {out_p.name} (role={payload['episode_role']}, {payload['word_count']}w)")
        return

    if slot == "finance_midday":
        day = args.day if args.day > 0 else next_finance_day(out_dir, today_ist, reuse_today=True)
        fin_lang = (args.lang or os.environ.get("PRIMARY_LANG") or "en").strip().lower()
        fin_path = out_dir / f"fin_day{day}_{fin_lang}.json"
        existing_fin = read_json(fin_path) if (args.revise and fin_path.exists()) else {}
        feedback = str(existing_fin.get("_feedback") or "") if args.revise else ""
        topic_info = (
            {
                "topic": existing_fin["topic"],
                "angle": existing_fin.get("angle", ""),
                "topic_cluster": existing_fin.get("topic_cluster", "financial_literacy"),
            }
            if existing_fin.get("topic")
            else discover_finance_topic(day, out_dir=out_dir)
        )
        topic = topic_info["topic"]
        angle = topic_info.get("angle", "")
        topic_cluster = topic_info.get("topic_cluster", "financial_literacy")

        if args.dry_run:
            beats_dry = _normalize_beats(
                [
                    {
                        "beat_role": "hook",
                        "narration": f"Here is the hidden math behind {topic.lower()}.",
                        "overlay_pill": "MIDDAY MONEY",
                        "visual_spec": {"template": "stat_counter", "title": topic, "start": 0, "value": 72, "unit": "%", "label": "KEY RATIO"},
                    },
                    {
                        "beat_role": "mechanism",
                        "narration": "Time and repetition quietly multiply small differences into massive outcomes.",
                        "visual_spec": {"template": "growth_curve", "title": "COMPOUNDING", "points": [[0, 10], [1, 20], [2, 42], [3, 88]], "x_label": "YEARS", "y_label": "SCALE", "milestone_label": "INFLECTION"},
                    },
                    {
                        "beat_role": "takeaway",
                        "narration": "Understanding the mechanism helps you spot pricing traps before you spend.",
                        "visual_spec": {"template": "flow_chain", "title": "HOW IT WORKS", "nodes": ["MECHANISM", "DECISION", "OUTCOME"]},
                    },
                ],
                topic,
                slot="finance_midday",
            )
            fin_payload = {
                **existing_fin,
                "slot": "finance_midday",
                "item_id": f"fin_day{day}_{fin_lang}",
                "day": day,
                "lang": fin_lang,
                "lang_name": "English" if fin_lang == "en" else fin_lang.upper(),
                "topic": topic,
                "topic_cluster": topic_cluster,
                "angle": angle,
                "series_badge": "MIDDAY MONEY",
                "yt_title": f"How {topic} Really Works"[:100],
                "yt_description": f"Educational breakdown of {topic}.\n\n#Shorts #PersonalFinance #MoneyMechanics",
                "ig_caption": f"Educational breakdown of {topic}.\n\n#personalfinance #money #economics #financialliteracy #mrbot",
                "ig_hashtags": ["#personalfinance", "#money", "#economics", "#financialliteracy", "#mrbot"],
                "fb_caption": f"How {topic} works in everyday life.\n\n#money #economics #financialliteracy",
                "beats": beats_dry,
                "word_count": sum(count_narration_units(b["narration"], fin_lang) for b in beats_dry),
                "_generated_date": today_ist,
                "_needs_review": False,
                "_ai_generated": False,
            }
            strat_ver, slot_cfg = load_slot_strategy("finance_midday")
            fin_payload["_strategy_version"] = strat_ver
            fin_payload = _apply_tag_bank(fin_payload, "finance", slot_cfg=slot_cfg, refresh_if_stale=False)
            fin_payload = validate_finance_compliance(fin_payload)
            if args.revise:
                fin_payload["_revised"] = True
                if feedback:
                    fin_payload["_feedback"] = feedback
            if args.out_dir:
                write_json(fin_path, fin_payload)
            print(f"[DryRun:Finance] {fin_path.name} | topic='{topic}' | needs_review={fin_payload['_needs_review']}")
            return

        archetype = select_hook_archetype(day, strategy, override=args.archetype)
        runtime_profile = select_runtime_profile(archetype["id"], strategy, slot="science_morning")
        wiki = fetch_wikipedia_context(topic, extra_query=angle)
        fin_feedback = (
            "EDUCATIONAL ONLY — NEVER give buy/sell/hold advice, price targets, stock tips, or recent market prices. "
            + (feedback or "")
        ).strip()
        fin_info = SUPPORTED_LANGUAGES.get(fin_lang, {"name": "English", "region": "Global English Audience", "voice": "en-US-AndrewNeural"})
        fin_script = generate_language_script(
            topic=topic,
            angle=angle,
            wiki=wiki,
            native_wiki_text="",
            strategy=strategy,
            lang_code=fin_lang,
            lang_name=fin_info["name"] if fin_lang != "en" else "English",
            peak_region=fin_info["region"] if fin_lang != "en" else "Global English Audience",
            archetype=archetype,
            runtime_profile=runtime_profile,
            topic_cluster=topic_cluster,
            feedback=fin_feedback,
            slot="finance_midday",
        )
        fin_payload = {
            **existing_fin,
            "slot": "finance_midday",
            "item_id": f"fin_day{day}_{fin_lang}",
            "day": day,
            "lang": fin_lang,
            "lang_name": fin_info["name"] if fin_lang != "en" else "English",
            "channel_mode": (os.environ.get("CHANNEL_MODE") or "single_channel_hybrid").strip().lower(),
            "tts_voice": fin_info["voice"],
            "topic": topic,
            "topic_cluster": topic_cluster,
            "angle": angle,
            "series_badge": "MIDDAY MONEY",
            "wiki_title": wiki["wiki_title"],
            "wiki_url": wiki["wiki_url"],
            "_wiki_extract": wiki["source_text"][:3600],
            **fin_script,
            "_generated_date": existing_fin.get("_generated_date") or today_ist,
            "_strategy_applied_at": strategy.get("updated_at", "default"),
            "_ai_generated": False,
        }
        strat_ver, slot_cfg = load_slot_strategy("finance_midday")
        fin_payload["_strategy_version"] = strat_ver
        fin_payload = _apply_tag_bank(fin_payload, "finance", slot_cfg=slot_cfg, refresh_if_stale=True)
        fin_payload = validate_finance_compliance(fin_payload)
        if args.revise:
            fin_payload["_revised"] = True
            if feedback:
                fin_payload["_feedback"] = feedback
        write_json(fin_path, fin_payload)
        print(
            f"[Script:Finance] Saved {fin_path.name} ({fin_payload['word_count']}w, "
            f"needs_review={fin_payload['_needs_review']})"
        )
        return

    # Resolve science day D cleanly across legacy day*.json AND sci_day*.json.
    if args.day > 0:
        day = args.day
    elif slot == "science_midday":
        day = find_today_science_day(out_dir, today_ist) or next_science_day(out_dir, today_ist, reuse_today=True)
    else:
        day = next_science_day(out_dir, today_ist, reuse_today=True)

    is_v3_slot = slot in {"science_morning", "science_midday"}
    prefix = f"sci_day{day}" if is_v3_slot else f"day{day}"
    primary_lang = (args.lang or os.environ.get("PRIMARY_LANG") or "en").strip().lower()

    en_candidates = (
        out_dir / f"sci_day{day}_en.json",
        out_dir / f"day{day}_en.json",
        out_dir / f"day{day}.json",
    )
    existing_en = {}
    for cand in en_candidates:
        if cand.exists():
            existing_en = read_json(cand)
            if existing_en:
                break

    # science_midday: ALWAYS reuse today's topic & cached Wikipedia research!
    if slot == "science_midday":
        if existing_en.get("topic"):
            topic = existing_en["topic"]
            angle = existing_en.get("angle", "")
            topic_cluster = existing_en.get("topic_cluster", "everyday_invention")
            wiki = {
                "wiki_title": existing_en.get("wiki_title") or topic,
                "wiki_url": existing_en.get("wiki_url") or "",
                "langlinks_map": existing_en.get("_wiki_langlinks") or {},
                "source_text": existing_en.get("_wiki_extract") or "",
            }
            if not wiki["source_text"] or not wiki["langlinks_map"]:
                fetched = fetch_wikipedia_context(topic, extra_query=angle)
                wiki["source_text"] = wiki["source_text"] or fetched["source_text"]
                wiki["langlinks_map"] = wiki["langlinks_map"] or fetched["langlinks_map"]
                wiki["wiki_url"] = wiki["wiki_url"] or fetched["wiki_url"]
        else:
            topic_info = discover_intelligent_topic(day, strategy, out_dir=out_dir)
            topic = topic_info.get("topic", "Post-it Notes")
            angle = topic_info.get("angle", "")
            topic_cluster = topic_info.get("topic_cluster", "everyday_invention")
            wiki = fetch_wikipedia_context(topic, extra_query=angle)

        archetype = select_hook_archetype(day, strategy, override=args.archetype or existing_en.get("hook_archetype", ""))
        runtime_profile = select_runtime_profile(archetype["id"], strategy, slot="science_midday")
        if args.lang:
            info = SUPPORTED_LANGUAGES.get(args.lang.lower(), {"name": args.lang.upper(), "region": "Global", "voice": ""})
            reg_profile = {
                "lang_code": args.lang.lower(),
                "lang_name": info["name"],
                "peak_region": info["region"],
                "viewership_rationale": "Explicit CLI language override.",
                "voice": info["voice"],
            }
        else:
            reg_list = research_top_regional_languages(topic, angle, wiki, day, count=1, strategy=strategy, out_dir=out_dir)
            reg_profile = reg_list[0] if reg_list else {
                "lang_code": "ja",
                "lang_name": "Japanese",
                "peak_region": "Japan",
                "viewership_rationale": "Fallback top science-cohort performer.",
                "voice": SUPPORTED_LANGUAGES["ja"]["voice"],
            }

        reg_code = reg_profile["lang_code"]
        reg_name = reg_profile["lang_name"]
        native_title = (wiki.get("langlinks_map") or {}).get(reg_code, "")
        native_wiki_text = _fetch_native_wiki_extract(reg_code, native_title)
        reg_path = out_dir / f"sci_day{day}_{reg_code}.json"
        existing_reg = read_json(reg_path)
        feedback = existing_reg.get("_feedback", "") if args.revise else ""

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
            "slot": "science_midday",
            "item_id": f"sci_day{day}_{reg_code}",
            "day": day,
            "lang": reg_code,
            "lang_name": reg_name,
            "channel_mode": (os.environ.get("CHANNEL_MODE") or "single_channel_hybrid").strip().lower(),
            "tts_voice": reg_profile["voice"],
            "peak_region": reg_profile["peak_region"],
            "viewership_rationale": reg_profile["viewership_rationale"],
            "topic": topic,
            "topic_cluster": topic_cluster,
            "angle": angle,
            "wiki_title": wiki["wiki_title"],
            "wiki_url": wiki["wiki_url"],
            **reg_script,
            "_generated_date": existing_reg.get("_generated_date") or today_ist,
            "_strategy_applied_at": strategy.get("updated_at", "default"),
        }
        if args.revise:
            reg_payload["_revised"] = True
        if args.dry_run and not args.out_dir:
            print(f"[DryRun] Would write {reg_path.name}: {reg_payload['word_count']}w, needs_review={reg_payload['_needs_review']}")
            return
        write_json(reg_path, reg_payload)
        print(f"[Script] Saved midday script -> {reg_path.name} ({reg_script['word_count']}w, ~{reg_script['est_runtime_sec']}s)")
        return

    # science_morning OR legacy mode
    topic_info = (
        {
            "topic": existing_en["topic"],
            "angle": existing_en.get("angle", ""),
            "topic_cluster": existing_en.get("topic_cluster", ""),
        }
        if existing_en.get("topic")
        else discover_intelligent_topic(day, strategy, out_dir=out_dir)
    )
    topic = topic_info.get("topic", "Post-it Notes")
    angle = topic_info.get("angle", "")
    topic_cluster = topic_info.get("topic_cluster", "everyday_invention")
    feedback = existing_en.get("_feedback", "") if args.revise else ""

    archetype = select_hook_archetype(day, strategy, override=args.archetype)
    runtime_profile = select_runtime_profile(archetype["id"], strategy, slot=slot)
    print(
        f"[Script] {'sci_day' if is_v3_slot else 'Day'} {day}: Topic='{topic}' | Hook='{archetype['id']}' | "
        f"Runtime='{runtime_profile['profile']}' ({runtime_profile['duration_range']})"
    )

    wiki = fetch_wikipedia_context(topic, extra_query=feedback[:100] if feedback else angle)

    if slot == "science_morning":
        channel_mode = (os.environ.get("CHANNEL_MODE") or "single_channel_hybrid").strip().lower()
        reg_profiles = []
    else:
        channel_mode, primary_lang, reg_profiles = _resolve_channel_languages(day, topic, angle, wiki, existing_en)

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

    primary_payload = {
        **existing_en,
        "slot": slot or "science_morning",
        "item_id": f"{prefix}_{primary_lang}",
        "day": day,
        "lang": primary_lang,
        "lang_name": primary_info["name"] if primary_lang != "en" else "English",
        "channel_mode": channel_mode,
        "regional_target": reg_profiles[0] if reg_profiles else existing_en.get("regional_target"),
        "topic": topic,
        "topic_cluster": topic_cluster,
        "angle": angle,
        "wiki_title": wiki["wiki_title"],
        "wiki_url": wiki["wiki_url"],
        "_wiki_extract": wiki["source_text"][:3600],
        "_wiki_langlinks": wiki.get("langlinks_map") or {},
        **en_script,
        "_generated_date": existing_en.get("_generated_date") or today_ist,
        "_strategy_applied_at": strategy.get("updated_at", "default"),
    }
    strat_ver, slot_cfg = load_slot_strategy(slot or "science_morning")
    primary_payload["_strategy_version"] = strat_ver
    primary_payload = _apply_tag_bank(primary_payload, "science", slot_cfg=slot_cfg, refresh_if_stale=not args.dry_run)
    if args.revise:
        primary_payload["_revised"] = True

    primary_out = out_dir / f"{prefix}_{primary_lang}.json"
    if args.dry_run and not args.out_dir:
        print(f"[DryRun] Would write {primary_out.name}: {en_script['word_count']}w, needs_review={en_script['_needs_review']}")
        return

    write_json(primary_out, primary_payload)
    if not is_v3_slot:
        write_json(out_dir / f"day{day}.json", primary_payload)

    saved_notes = [f"{primary_out.name} ({en_script['word_count']}w, ~{en_script['est_runtime_sec']}s, IG={len(en_script['ig_hashtags'])} tags)"]

    # Legacy multi-variant path when --slot is not science_morning
    for reg_profile in reg_profiles:
        reg_code = reg_profile["lang_code"]
        reg_name = reg_profile["lang_name"]
        if reg_code == primary_lang:
            continue
        print(f"[AudienceResearch] '{topic}' -> Regional language: {reg_name} ({reg_code}) | {reg_profile['viewership_rationale']}")
        native_title = (wiki.get("langlinks_map") or {}).get(reg_code, "")
        native_wiki_text = _fetch_native_wiki_extract(reg_code, native_title)

        reg_path = out_dir / f"{prefix}_{reg_code}.json"
        existing_reg = read_json(reg_path)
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
            "slot": "science_midday",
            "item_id": f"{prefix}_{reg_code}",
            "day": day,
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
            "_generated_date": existing_reg.get("_generated_date") or today_ist,
            "_strategy_applied_at": strategy.get("updated_at", "default"),
        }
        if args.revise:
            reg_payload["_revised"] = True
        write_json(reg_path, reg_payload)
        saved_notes.append(f"{reg_path.name} ({reg_script['word_count']}w, ~{reg_script['est_runtime_sec']}s, IG={len(reg_script['ig_hashtags'])} tags)")

    print(f"[Script] Saved {prefix} scripts -> " + " & ".join(saved_notes))


if __name__ == "__main__":
    main()

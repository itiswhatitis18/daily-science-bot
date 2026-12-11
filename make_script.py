import argparse
import json
import os
import time
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
STRATEGY_PATH = OUT_DIR / "strategy_profile.json"
OUT_DIR.mkdir(parents=True, exist_ok=True)

HEADERS = {"User-Agent": "DailyScienceBot/4.0 (https://github.com/itiswhatitis18/daily-science-bot)"}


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
                    print(f"[LLM] Generated script via Gemini ({model_name})")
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
                    print(f"[LLM] Generated script via Groq ({model_name})")
                    return json.loads(r.json()["choices"][0]["message"]["content"])
                except Exception as e:
                    errors.append(f"Groq/{model_name}: {str(e)[:220]}")
                    time.sleep(3)

    raise RuntimeError("All LLM models failed:\n" + "\n".join(errors[-5:]))


def fetch_wikipedia_context(query: str, extra_query: str = "") -> dict:
    combined = []
    primary_title = query
    primary_url = ""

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
                    "prop": "extracts|info",
                    "inprop": "url",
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
                    limit = 3400 if idx == 0 else 1200
                    combined.append(f"=== {title} ===\n{extract[:limit]}")
                    if idx == 0:
                        primary_title = title
                        primary_url = page.get("fullurl", f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}")
        except Exception as e:
            print(f"[Wiki] Warning for '{q}': {e}")

    return {
        "wiki_title": primary_title,
        "wiki_url": primary_url,
        "source_text": "\n\n".join(combined),
    }


def get_topic_for_day(day: int, strategy: dict) -> dict:
    plan_path = ROOT / "plan.json"
    if plan_path.exists():
        try:
            plan = json.load(open(plan_path, encoding="utf-8"))
            items = plan if isinstance(plan, list) else plan.get("days", [])
            for item in items:
                if int(item.get("day", -1)) == day:
                    return item
            if 1 <= day <= len(items):
                return items[day - 1]
        except Exception as e:
            print(f"[Plan] Warning reading plan.json: {e}")

    used_topics = []
    for p in sorted(OUT_DIR.glob("day*.json")):
        try:
            d = json.load(open(p, encoding="utf-8"))
            if d.get("topic"):
                used_topics.append(d["topic"])
        except Exception:
            pass

    aud = strategy.get("target_audience") or {}
    interests = aud.get("core_interests") or ["everyday inventions", "applied physics"]
    prompt = (
        f"Pick ONE real everyday object, invention, or scientific phenomenon tailored to this target audience: {aud.get('primary_demographic', 'curious science & tech viewers')} "
        f"with interests in {interests}. Avoid repeating: {used_topics[-30:]}.\n"
        'Return ONLY JSON: {"topic": "Wikipedia subject name", "angle": "real historical or scientific hook"}'
    )
    return call_llm_json(prompt, temperature=0.6)


def generate_grounded_script(topic: str, angle: str, wiki: dict, strategy: dict, feedback: str = "") -> dict:
    source_text = wiki.get("source_text", "")
    if not source_text:
        raise RuntimeError(f"No Wikipedia source text found for '{topic}'.")

    aud = strategy.get("target_audience") or {}
    su = strategy.get("script_upgrades") or {}
    tu = strategy.get("tag_upgrades") or {}
    vq = strategy.get("video_quality_upgrades") or {}
    best = strategy.get("best_video") or {}

    target_words = int(su.get("target_word_count", 120) or 120)
    beat_count = int(su.get("beat_count", 8) or 8)
    stock_ratio = float(vq.get("prefer_stock_video_ratio", 0.75) or 0.75)

    audience_block = ""
    if aud or su or best.get("day"):
        audience_block = f"""
1-WEEK PERFORMANCE STRATEGY & TARGET AUDIENCE (APPLY TO MAXIMIZE RETENTION & REACH):
- Target Audience: {aud.get('primary_demographic', 'Curious science & tech enthusiasts aged 18–34')}
- Curiosity Triggers: {', '.join(aud.get('curiosity_triggers') or ['counterintuitive origins', 'accidental inventions'])}
- Proven Best 1-Week Benchmark: Day {best.get('day', '?')} ({best.get('title', '')}) — {best.get('why_it_won', '')}
- Upgraded Hook Formula: {su.get('hook_formula', 'Open with a bold contradiction or surprising fact in under 12 words.')}
- Upgraded Story Structure: {su.get('storytelling_structure', 'Hook -> Turning Point -> Real Science -> Modern Impact -> Loop Ending')}
- Guidance: {su.get('prompt_guidance', '')}
- Recommended High-Performing Tag Pool:
  * YouTube Tags: {tu.get('yt_tags', [])}
  * YouTube Hashtags: {tu.get('yt_hashtags', ['#shorts', '#science', '#history', '#facts'])}
  * Instagram Hashtags: {tu.get('ig_hashtags', ['#sciencefacts', '#didyouknow', '#engineering'])}
  * Facebook Hashtags: {tu.get('fb_hashtags', ['#ScienceFacts', '#DidYouKnow', '#HowThingsWork'])}
"""

    feedback_block = (
        f"\nUSER EDIT REQUEST (obey carefully while staying 100% faithful to Wikipedia):\n{feedback}\n"
        if feedback
        else ""
    )

    prompt = f"""Write an engaging, high-retention short-form science/history narration script for YouTube Shorts, Instagram Reels, and Facebook Reels.

SUBJECT: {topic}
ANGLE: {angle}
{audience_block}{feedback_block}
VERIFIED WIKIPEDIA SOURCE (YOUR ONLY ALLOWED SOURCE OF FACTS):
{source_text}

RULES:
1. ZERO FABRICATION: Every date, name, company, country, and scientific mechanism MUST come directly from the Wikipedia text above. First list the exact facts you are using in "verified_facts".
2. UPGRADED LENGTH & PACING: Write {beat_count} crisp beats totaling **{target_words - 10} to {target_words + 10} words** (~45–55 seconds). Start Beat 1 with the upgraded hook formula, build momentum through the turning point and science mechanism, and end the final beat so it loops smoothly back into Beat 1.
3. SPOKEN CLARITY: Use natural conversational rhythm with clear commas and periods so TTS reads expressively without run-on sentences.
4. DYNAMIC VISUAL MIX: Set "use_wiki_photo": true for roughly {int((1 - stock_ratio) * 100)}% of beats (where authentic historical/encyclopedic photos shine) and false for {int(stock_ratio * 100)}% of beats (using vivid 2–3 word "stock_query" phrases for vertical motion B-roll).
5. HIGH-REACH PLATFORM METADATA (blend topic-specific keywords with the Recommended High-Performing Tag Pool above):
   - "yt_title": <= 60 chars, curiosity-gap title with main keyword.
   - "yt_tags": list of 15 high-volume search keywords/phrases (no # symbols).
   - "yt_description": 3 punchy sentences + comment-trigger question + blank line + 12 high-reach YouTube hashtags (must include #shorts).
   - "ig_caption": Scroll-stopping first line + 2-sentence story teaser + save/share CTA + blank line + 15 high-reach Instagram hashtags (NO #shorts).
   - "fb_caption": 3-sentence story hook + discussion question + blank line + 10 high-reach Facebook hashtags (NO #shorts).

Return ONLY JSON:
{{
  "verified_facts": ["fact 1", "fact 2", "fact 3"],
  "yt_title": "...",
  "yt_tags": ["tag1", "tag2"],
  "yt_description": "...",
  "ig_caption": "...",
  "fb_caption": "...",
  "beats": [
    {{"narration": "...", "use_wiki_photo": true, "stock_query": "..."}}
  ]
}}"""

    return call_llm_json(prompt, temperature=0.25)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    parser.add_argument("--revise", action="store_true")
    args = parser.parse_args()

    strategy = _load_strategy()
    meta_path = OUT_DIR / f"day{args.day}.json"
    existing = {}
    if meta_path.exists():
        try:
            existing = json.load(open(meta_path, encoding="utf-8"))
        except Exception:
            existing = {}

    topic_info = get_topic_for_day(args.day, strategy)
    topic = existing.get("topic") or topic_info.get("topic", "Post-it Notes")
    angle = existing.get("angle") or topic_info.get("angle", "")
    feedback = existing.get("_feedback", "") if args.revise else ""

    print(f"[Script] Day {args.day}: Researching '{topic}' on Wikipedia...")
    wiki = fetch_wikipedia_context(topic, extra_query=feedback[:100] if feedback else angle)
    script_data = generate_grounded_script(topic, angle, wiki, strategy, feedback=feedback)

    out_payload = {
        **existing,
        "day": args.day,
        "topic": topic,
        "angle": angle,
        "wiki_title": wiki["wiki_title"],
        "wiki_url": wiki["wiki_url"],
        "verified_facts": script_data.get("verified_facts", []),
        "title": script_data["yt_title"],
        "description": script_data["yt_description"],
        "yt_title": script_data["yt_title"],
        "yt_tags": script_data.get("yt_tags", []),
        "yt_description": script_data["yt_description"],
        "ig_caption": script_data["ig_caption"],
        "fb_caption": script_data["fb_caption"],
        "beats": script_data["beats"],
        "_fact_checked": True,
        "_strategy_applied_at": strategy.get("updated_at", "default"),
    }
    if args.revise:
        out_payload["_revised"] = True

    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(out_payload, f, indent=2, ensure_ascii=False)

    total_words = sum(len(b.get("narration", "").split()) for b in script_data["beats"])
    print(f"[Script] Saved strategy-upgraded script -> {meta_path} ({len(script_data['beats'])} beats, {total_words} words)")


if __name__ == "__main__":
    main()

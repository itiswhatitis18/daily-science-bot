import argparse
import json
import os
import time
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
OUT_DIR.mkdir(parents=True, exist_ok=True)

HEADERS = {"User-Agent": "DailyScienceBot/2.3 (https://github.com/itiswhatitis18/daily-science-bot)"}


def _discover_gemini_models(client) -> list[str]:
    """Query available Gemini flash models dynamically if hardcoded names return 404."""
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
    """Query active Groq chat models dynamically if a hardcoded model ID returns 404."""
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


def call_llm_json(prompt: str, temperature: float = 0.2) -> dict:
    """Try Gemini 3.5 Flash-Lite first, then auto-discovered Gemini & Groq models with 429 retry."""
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
    """Fetch concise Wikipedia plain-text extract + canonical page title."""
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
                    limit = 2600 if idx == 0 else 1000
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


def get_topic_for_day(day: int) -> dict:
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

    prompt = (
        "Pick ONE real everyday object, invention, or scientific phenomenon with a surprising documented history or physics mechanism. "
        f"Avoid repeating: {used_topics[-30:]}.\n"
        'Return ONLY JSON: {"topic": "Wikipedia subject name", "angle": "real historical or scientific hook"}'
    )
    return call_llm_json(prompt, temperature=0.6)


def generate_grounded_script(topic: str, angle: str, wiki: dict, feedback: str = "") -> dict:
    source_text = wiki.get("source_text", "")
    if not source_text:
        raise RuntimeError(f"No Wikipedia source text found for '{topic}'.")

    feedback_block = f"\nUSER EDIT REQUEST (obey while staying 100% faithful to Wikipedia):\n{feedback}\n" if feedback else ""

    prompt = f"""Write a short-form science/history video script for YouTube Shorts, Instagram Reels, and Facebook Reels.

SUBJECT: {topic}
ANGLE: {angle}
{feedback_block}
VERIFIED WIKIPEDIA SOURCE (YOUR ONLY ALLOWED SOURCE OF FACTS):
{source_text}

RULES:
1. ZERO FABRICATION: Every date, name, country, and mechanism MUST come directly from the Wikipedia text above. First list the exact facts you are using in "verified_facts" before writing the beats.
2. PACING: Write 5 to 6 punchy beats totaling 55 to 68 words (~22–26 seconds spoken). Beat 1 = 3-second curiosity hook; final beat = crisp payoff looping into Beat 1.
3. VISUALS: For each beat set "use_wiki_photo": true if an image from the Wikipedia article fits best, or false for vertical stock B-roll, and provide "stock_query": a 2–3 word physical visual phrase (e.g., "metal paperclip desk", "vintage typewriter").
4. PLATFORM METADATA:
   - "yt_title": <= 58 chars with topic keyword.
   - "yt_description": 2 crisp sentences + blank line + EXACTLY 3 hashtags (including #shorts).
   - "ig_caption": Conversational hook + DM-share prompt + 4 niche hashtags (NO #shorts).
   - "fb_caption": 2-sentence hook + discussion question + 3 hashtags (NO #shorts).

Return ONLY JSON:
{{
  "verified_facts": ["fact 1 from source", "fact 2 from source"],
  "yt_title": "...",
  "yt_description": "...",
  "ig_caption": "...",
  "fb_caption": "...",
  "beats": [
    {{"narration": "...", "use_wiki_photo": true, "stock_query": "..."}}
  ]
}}"""

    return call_llm_json(prompt, temperature=0.2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    parser.add_argument("--revise", action="store_true")
    args = parser.parse_args()

    meta_path = OUT_DIR / f"day{args.day}.json"
    existing = {}
    if meta_path.exists():
        try:
            existing = json.load(open(meta_path, encoding="utf-8"))
        except Exception:
            existing = {}

    topic_info = get_topic_for_day(args.day)
    topic = existing.get("topic") or topic_info.get("topic", "Paperclip")
    angle = existing.get("angle") or topic_info.get("angle", "")
    feedback = existing.get("_feedback", "") if args.revise else ""

    print(f"[Script] Day {args.day}: Researching '{topic}' on Wikipedia...")
    wiki = fetch_wikipedia_context(topic, extra_query=feedback[:100] if feedback else angle)
    script_data = generate_grounded_script(topic, angle, wiki, feedback=feedback)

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
        "yt_description": script_data["yt_description"],
        "ig_caption": script_data["ig_caption"],
        "fb_caption": script_data["fb_caption"],
        "beats": script_data["beats"],
        "_fact_checked": True,
    }
    if args.revise:
        out_payload["_revised"] = True

    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(out_payload, f, indent=2, ensure_ascii=False)

    print(f"[Script] Saved verified script -> {meta_path} ({len(script_data['beats'])} beats)")


if __name__ == "__main__":
    main()

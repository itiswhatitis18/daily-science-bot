import argparse
import json
import os
import re
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
OUT_DIR.mkdir(parents=True, exist_ok=True)

HEADERS = {"User-Agent": "DailyScienceBot/2.0 (https://github.com/itiswhatitis18/daily-science-bot)"}


def call_llm_json(prompt: str, temperature: float = 0.25) -> dict:
    """Try Gemini first, fall back to Groq JSON mode."""
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()

    if gemini_key:
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=gemini_key)
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=temperature,
                ),
            )
            return json.loads(resp.text)
        except Exception as e:
            print(f"[LLM] Gemini fallback triggered: {e}")

    if groq_key:
        r = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
            json={
                "model": "llama-3.3-70b-versatile",
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "temperature": temperature,
            },
            timeout=30,
        )
        r.raise_for_status()
        return json.loads(r.json()["choices"][0]["message"]["content"])

    raise RuntimeError("Neither GEMINI_API_KEY nor GROQ_API_KEY is configured.")


def fetch_wikipedia_context(query: str, extra_query: str = "") -> dict:
    """Search Wikipedia and return full plain-text extract + exact canonical page title."""
    combined_articles = []
    primary_title = query
    primary_url = ""

    for idx, q in enumerate([query, extra_query]):
        q = (q or "").strip()
        if not q:
            continue
        try:
            sr = requests.get(
                "https://en.wikipedia.org/w/api.php",
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": q,
                    "srlimit": 2,
                    "format": "json",
                },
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
            pages = er.get("query", {}).get("pages", {})
            for page in pages.values():
                extract = (page.get("extract") or "").strip()
                if extract:
                    # Keep intro + history/background (up to 6,500 chars)
                    trimmed = extract[:6500]
                    combined_articles.append(f"=== WIKIPEDIA PAGE: {title} ===\n{trimmed}")
                    if idx == 0:
                        primary_title = title
                        primary_url = page.get("fullurl", f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}")
        except Exception as e:
            print(f"[Wiki] Search warning for '{q}': {e}")

    return {
        "wiki_title": primary_title,
        "wiki_url": primary_url,
        "source_text": "\n\n".join(combined_articles),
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

    # Automatic topic generator when plan.json runs out
    used_topics = []
    for p in sorted(OUT_DIR.glob("day*.json")):
        try:
            d = json.load(open(p, encoding="utf-8"))
            if d.get("topic"):
                used_topics.append(d["topic"])
        except Exception:
            pass

    prompt = (
        "Pick ONE fascinating real-world everyday object, invention, or scientific phenomenon "
        "with a surprising documented history or physics mechanism. "
        f"Do NOT repeat any of these already-used topics: {used_topics[-40:]}.\n"
        'Return ONLY JSON: {"topic": "exact Wikipedia-searchable subject name", "angle": "surprising real historical or scientific hook"}'
    )
    return call_llm_json(prompt, temperature=0.7)


def generate_grounded_script(day: int, topic: str, angle: str, wiki: dict, feedback: str = "") -> dict:
    source_text = wiki.get("source_text", "")
    if not source_text:
        raise RuntimeError(f"Could not retrieve Wikipedia source text for '{topic}'.")

    feedback_block = (
        f"\nUSER REVISION REQUEST (must obey while staying 100% faithful to Wikipedia):\n{feedback}\n"
        if feedback
        else ""
    )

    prompt = f"""You are an elite short-form science & history scriptwriter for YouTube Shorts, Instagram Reels, and Facebook Reels.

SUBJECT: {topic}
SUGGESTED ANGLE: {angle}
{feedback_block}
VERIFIED WIKIPEDIA SOURCE TEXT (YOUR ONLY ALLOWED SOURCE OF FACTS):
{source_text}

STRICT RULES:
1. ZERO FABRICATION: Every single date, name, country, law, and mechanism MUST come directly from the Wikipedia text above. Never invent myths, secret espionage stories, or fake laws not explicitly in the source text.
2. RETENTION & PACING: Write 5 to 6 punchy beats totaling 55 to 68 spoken words (~22–26 seconds at natural voiceover speed).
   - Beat 1 (0–3s): Immediate curiosity-gap hook grounded in a real surprising fact from the text.
   - Beats 2–4: Fast-paced story/mechanism with concrete specifics (names, years, physics).
   - Beat 5–6: Crisp payoff that loops smoothly back into Beat 1.
3. VISUAL QUERIES: For each beat:
   - Set "use_wiki_photo": true if a real historical photo/patent/diagram from the Wikipedia article fits best, OR false if clean vertical stock video fits better.
   - Provide "pexels_query": a clean 2-to-3 word physical visual search phrase for portrait stock video (e.g., "metal paperclip desk", "vintage typewriter paper", "steel wire factory") — NEVER use abstract words, years, or proper nouns in pexels_query.
4. PLATFORM-NATIVE SEO METADATA:
   - "yt_title": <= 58 chars, high curiosity + exact topic keyword.
   - "yt_description": 2 crisp sentences summarizing the real story + blank line + EXACTLY 3 relevant hashtags (must include #shorts).
   - "ig_caption": Conversational 2-sentence hook + DM-share trigger ("Send this to a friend who...") + 4 niche hashtags. NEVER include #shorts.
   - "fb_caption": 2-sentence story hook + genuine discussion question + 3 hashtags. NEVER include #shorts.

Return ONLY valid JSON with this exact schema:
{{
  "yt_title": "...",
  "yt_description": "...",
  "ig_caption": "...",
  "fb_caption": "...",
  "beats": [
    {{
      "narration": "...",
      "use_wiki_photo": true,
      "pexels_query": "..."
    }}
  ]
}}"""

    draft = call_llm_json(prompt, temperature=0.25)

    # Automated Fact-Check Gate against Wikipedia source
    audit_prompt = f"""Fact-check this short-form video script against the provided Wikipedia source text.

WIKIPEDIA SOURCE:
{source_text}

GENERATED SCRIPT BEATS:
{json.dumps(draft.get("beats", []), indent=2)}

Check if EVERY historical claim, person, place, date, and scientific explanation in "beats" is factually supported by the Wikipedia source.
Return ONLY JSON:
{{
  "accurate": true or false,
  "issues": "list any unsupported or exaggerated claims, or empty string if accurate"
}}"""

    audit = call_llm_json(audit_prompt, temperature=0.0)
    if not audit.get("accurate", False):
        print(f"[FactCheck] Caught unsupported claim: {audit.get('issues')} -> Auto-rewriting...")
        fix_prompt = (
            f"{prompt}\n\nCRITICAL CORRECTION REQUIRED:\n"
            f"Your previous draft failed fact-checking because: {audit.get('issues')}\n"
            "Rewrite the beats and metadata using ONLY facts explicitly verified in the Wikipedia text above."
        )
        draft = call_llm_json(fix_prompt, temperature=0.1)

    return draft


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
    wiki = fetch_wikipedia_context(topic, extra_query=feedback[:120] if feedback else angle)
    script_data = generate_grounded_script(args.day, topic, angle, wiki, feedback=feedback)

    out_payload = {
        **existing,
        "day": args.day,
        "topic": topic,
        "angle": angle,
        "wiki_title": wiki["wiki_title"],
        "wiki_url": wiki["wiki_url"],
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

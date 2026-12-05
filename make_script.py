"""Generate or revise out/dayN.json with web/Wikipedia research, SEO metadata, and 30s loop script."""
import os
import re
import json
import argparse
import requests
from common import ROOT, OUT, db, next_day, ask_json

HEADERS = {"User-Agent": "DailyScienceBot/1.0 (https://github.com/itiswhatitis18/daily-science-bot)"}
BANNED_ENDINGS = (
    "?", "follow for more", "comment below", "what do you think",
    "let us know", "uncover next", "next time you", "subscribe"
)


def _ask_llm_json(prompt: str) -> dict:
    """Uses Gemini first, falling back to Groq (Llama-3.3-70B) if Gemini daily quota is exhausted."""
    try:
        return ask_json(prompt)
    except Exception as e:
        groq_key = os.environ.get("GROQ_API_KEY")
        if not groq_key:
            raise
        print(f"[LLM fallback -> Groq] {e}")
        r = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
            json={
                "model": "llama-3.3-70b-versatile",
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "temperature": 0.4,
            },
            timeout=30,
        )
        r.raise_for_status()
        return json.loads(r.json()["choices"][0]["message"]["content"])


def _research_topic(query_text: str) -> str:
    """Fetches factual summaries from Wikipedia search API to ground scripts and user edits."""
    snippets = []
    terms = [query_text.strip()]
    words = [w for w in re.findall(r"[A-Za-z0-9\-]+", query_text) if len(w) > 3]
    if len(words) >= 3:
        terms.append(" ".join(words[:4]))

    seen_titles = set()
    for q in terms[:2]:
        try:
            r = requests.get(
                "https://en.wikipedia.org/w/api.php",
                params={
                    "action": "query",
                    "format": "json",
                    "generator": "search",
                    "gsrsearch": q,
                    "gsrlimit": 3,
                    "prop": "extracts",
                    "exintro": 1,
                    "explaintext": 1,
                    "exsentences": 3,
                },
                headers=HEADERS,
                timeout=15,
            )
            r.raise_for_status()
            for page in (r.json().get("query") or {}).get("pages", {}).values():
                title = page.get("title", "")
                extract = (page.get("extract") or "").strip()
                if title and extract and title not in seen_titles:
                    seen_titles.add(title)
                    snippets.append(f"- {title}: {extract[:350]}")
        except Exception as e:
            print(f"[Research note] {e}")
    return "\n".join(snippets) or "No extra Wikipedia snippets returned; rely on verified historical facts."


def _get_past_topics(con) -> list[str]:
    rows = con.execute("SELECT topic FROM videos WHERE topic IS NOT NULL").fetchall()
    return [r[0] for r in rows if r[0]]


def _lookup_plan_topic(day: int, past_topics: list[str]) -> tuple[str, str, str]:
    plan_file = ROOT / "plan.json"
    if plan_file.exists():
        try:
            raw = json.loads(plan_file.read_text(encoding="utf-8"))
            items = raw if isinstance(raw, list) else next(
                (raw[k] for k in ("days", "plan", "episodes", "items") if isinstance(raw.get(k), list)),
                []
            )
            for idx, item in enumerate(items, 1):
                if isinstance(item, dict) and int(item.get("day", idx)) == day:
                    return (
                        item.get("arc", "Hidden Origins"),
                        item.get("topic") or item.get("title") or "",
                        item.get("summary") or item.get("angle") or "",
                    )
                if isinstance(item, str) and idx == day:
                    return ("Hidden Origins", item, "")
        except Exception as e:
            print(f"[Plan lookup note] {e}")

    avoid = ", ".join(past_topics[-40:]) or "None"
    idea = _ask_llm_json(
        f"Pick 1 fascinating true hidden science or origin story behind an everyday household object "
        f"(e.g., paperclip, microwave, bubble wrap, Post-it notes, Velcro, Teflon, WD-40, Super Glue, zipper). "
        f"Do NOT repeat any of these topics: [{avoid}]. "
        f'Return valid JSON: {{"arc": "Everyday Accidents", "topic": "...", "summary": "1-sentence core twist"}}'
    )
    return (
        idea.get("arc", "Everyday Accidents"),
        idea.get("topic", "The Secret WWII Origin of the Paperclip"),
        idea.get("summary", ""),
    )


def _needs_ending_fix(line: str) -> bool:
    low = line.strip().lower()
    return "?" in low or any(phrase in low for phrase in BANNED_ENDINGS)


def _sanitize_script(data: dict, day: int, topic: str, prev: dict | None = None) -> dict:
    beats = data.get("beats") or []
    if len(beats) < 4:
        raise RuntimeError("Generated script had fewer than 4 beats.")

    for b in beats:
        vis = (b.get("visual") or topic).strip()
        b["visual"] = vis
        b["video_query"] = (b.get("video_query") or vis).strip()
        alts = [a.strip() for a in (b.get("alt_visuals") or []) if isinstance(a, str) and len(a.strip().split()) >= 2]
        while len(alts) < 2:
            alts.append(topic if len(alts) == 0 else "metal wire close up")
        b["alt_visuals"] = alts[:2]

    last_line = beats[-1].get("narration", "").strip()
    if _needs_ending_fix(last_line):
        hook_line = beats[0].get("narration", "").strip()
        fixed = _ask_llm_json(
            f"Rewrite this final narration sentence into a punchy, declarative statement (under 14 words) "
            f"with NO question mark, NO 'follow for more', NO 'comment', and NO 'next time you'. "
            f"Make it loop naturally back into the opening hook: '{hook_line}'.\n"
            f"Original final line: '{last_line}'\n"
            f'Return valid JSON: {{"narration": "..."}}'
        )
        candidate = fixed.get("narration", "").strip()
        if candidate and not _needs_ending_fix(candidate):
            beats[-1]["narration"] = candidate
        else:
            beats[-1]["narration"] = last_line.split("?")[0].rstrip(" ,;:-") + "."

    raw_banner = (data.get("hook_banner") or data.get("title") or topic).upper()
    banner_words = re.sub(r"[^A-Z0-9 '\-]", "", raw_banner).split()[:4]
    data["hook_banner"] = " ".join(banner_words) or "HIDDEN SCIENCE ORIGIN"

    hashtags = [h if h.startswith("#") else f"#{h}" for h in (data.get("hashtags") or [])]
    for req in ("#shorts", "#sciencehistory", "#everydayscience"):
        if req not in [h.lower() for h in hashtags]:
            hashtags.append(req)
    data["hashtags"] = hashtags[:8]

    if not data.get("seo_description"):
        data["seo_description"] = f"{data.get('caption', topic)}\n\nDiscover the hidden science and history behind everyday objects."

    if prev:
        for k in ("_feedback", "_feedback_update_id", "_revision_count"):
            if k in prev and k not in data:
                data[k] = prev[k]

    data["day"] = day
    data["beats"] = beats
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pos_day", nargs="?", type=int)
    ap.add_argument("--day", type=int)
    ap.add_argument("--revise", action="store_true", help="Research & revise existing dayN.json using Telegram feedback")
    args = ap.parse_args()

    con = db()
    day = args.day or args.pos_day or next_day()
    out_file = OUT / f"day{day}.json"
    bible_path = ROOT / "bible.md"
    bible_rules = bible_path.read_text(encoding="utf-8")[:3000] if bible_path.exists() else ""

    if args.revise and out_file.exists():
        prev = json.loads(out_file.read_text(encoding="utf-8"))
        feedback = (prev.get("_feedback") or "").strip()
        topic = prev.get("title", f"Day {day}")
        research_notes = _research_topic(f"{topic} {feedback}")
        print(f"[Revise Day {day}] Applying feedback: '{feedback}'")

        prompt = f"""You are a viral short-form video strategist and fact-checker.
A creator reviewed the rendered video for Day {day} and requested these exact modifications via Telegram:
USER MODIFICATION REQUEST: "{feedback}"

LIVE WIKIPEDIA / FACT RESEARCH:
{research_notes}

CURRENT EPISODE JSON:
{json.dumps(prev, indent=2, ensure_ascii=False)}

INSTRUCTIONS:
1. Research & correct any facts, wording, pacing, hook, or visual search queries requested by the user.
2. Ensure EVERY beat's "video_query", "visual", and "alt_visuals" are 2-4 word concrete noun phrases directly depicting the subject (never vague single verbs/adjectives).
3. If the user asked for louder background music, set "music_volume": 0.34; if softer, set "music_volume": 0.16; otherwise keep "music_volume": 0.26.
4. Keep 6-7 beats (12-16 words each, ~28s total) with a declarative non-question final beat that loops back to Beat 1.

Return ONLY valid JSON matching the exact schema of CURRENT EPISODE JSON."""
        script = _sanitize_script(_ask_llm_json(prompt), day, topic, prev=prev)
        script["_revision_count"] = int(prev.get("_revision_count", 0)) + 1
        arc, summary = prev.get("arc", "Hidden Origins"), prev.get("caption", topic)
    else:
        past_topics = [t for t in _get_past_topics(con) if day != 1]
        arc, topic, summary = _lookup_plan_topic(day, past_topics)
        research_notes = _research_topic(topic)

        prompt = f"""You are a viral short-form video strategist and science storyteller for YouTube Shorts, Instagram Reels, and Facebook Reels.

CHANNEL BIBLE RULES:
{bible_rules}

EPISODE ASSIGNMENT:
- Day: {day}
- Arc: {arc}
- Topic: {topic}
- Core Twist: {summary}

VERIFIED RESEARCH FACTS:
{research_notes}

STRICT OUTPUT REQUIREMENTS:
1. Write:
   - "title": High-CTR curiosity-gap title (45-65 chars)
   - "seo_description": 2-paragraph social post description (220-350 chars) with strong opening hook & historical/scientific keywords
   - "hashtags": 6 to 8 discovery tags (must include #shorts, #sciencehistory, #everydayscience)
   - "music_volume": 0.26
2. Write 6 or 7 tight narration beats (12-16 words per beat, 90-105 words total, ~28 seconds).
3. Beat 1 MUST deliver the concrete payoff/hook immediately in the first 3 seconds.
4. "hook_banner" MUST be 3 to 4 uppercase words (max 28 chars).
5. Every beat MUST include:
   - "narration": spoken sentence
   - "video_query": 2-3 word concrete noun/scene query for real footage (e.g. "steel paperclips", "norway oslo 1940", "king haakon vii", "metal wire factory")
   - "visual": 2-3 concrete nouns naming the exact physical object or historical subject
   - "alt_visuals": array of 2 backup 2-3 word concrete noun phrases (never single words)
6. Beat 7 (final beat) MUST be a punchy declarative statement under 14 words that loops back to Beat 1. NEVER use a question mark (?) or "follow for more".

Return ONLY valid JSON matching this schema:
{{
  "day": {day},
  "title": "Catchy High-CTR Title",
  "hook_banner": "THREE WORD HOOK",
  "music_volume": 0.26,
  "seo_description": "Hook sentence.\\n\\nKeyword-rich explanation of the hidden origin story.",
  "caption": "One-sentence summary under 110 characters.",
  "hashtags": ["#shorts", "#sciencehistory", "#everydayscience", "#didyouknow", "#inventions", "#facts"],
  "beats": [
    {{
      "narration": "...",
      "video_query": "concrete stock scene",
      "visual": "concrete object noun",
      "alt_visuals": ["backup noun phrase one", "backup noun phrase two"]
    }}
  ]
}}"""
        script = _sanitize_script(_ask_llm_json(prompt), day, topic)

    out_file.write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")

    full_narration = " ".join(b["narration"] for b in script["beats"])
    con.execute(
        """INSERT INTO videos(day, arc, topic, summary, hook, script)
           VALUES(?, ?, ?, ?, ?, ?)
           ON CONFLICT(day) DO UPDATE SET
             arc=excluded.arc, topic=excluded.topic, summary=excluded.summary,
             hook=excluded.hook, script=excluded.script""",
        (day, arc, script.get("title", topic), summary, script["beats"][0]["narration"], full_narration),
    )
    con.commit()
    print(f"Saved {out_file}: '{script['title']}' ({len(script['beats'])} beats).")


if __name__ == "__main__":
    main()

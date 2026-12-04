"""Generate out/dayN.json with SEO metadata, stock-video queries, and 30s loop script."""
import re
import json
import argparse
from common import ROOT, OUT, db, next_day, ask_json

BANNED_ENDINGS = (
    "?", "follow for more", "comment below", "what do you think",
    "let us know", "uncover next", "next time you", "subscribe"
)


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
    idea = ask_json(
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


def _sanitize_script(data: dict, day: int, topic: str) -> dict:
    beats = data.get("beats") or []
    if len(beats) < 4:
        raise RuntimeError("Generated script had fewer than 4 beats.")

    for b in beats:
        vis = (b.get("visual") or topic).strip()
        b["visual"] = vis
        b["video_query"] = (b.get("video_query") or vis).strip()
        alts = [a.strip() for a in (b.get("alt_visuals") or []) if isinstance(a, str) and a.strip()]
        while len(alts) < 2:
            alts.append(topic if len(alts) == 0 else "science laboratory experiment")
        b["alt_visuals"] = alts[:2]

    last_line = beats[-1].get("narration", "").strip()
    if _needs_ending_fix(last_line):
        hook_line = beats[0].get("narration", "").strip()
        fixed = ask_json(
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

    data["day"] = day
    data["beats"] = beats
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pos_day", nargs="?", type=int)
    ap.add_argument("--day", type=int)
    args = ap.parse_args()

    con = db()
    day = args.day or args.pos_day or next_day()
    past_topics = [t for t in _get_past_topics(con) if day != 1]
    arc, topic, summary = _lookup_plan_topic(day, past_topics)

    bible_path = ROOT / "bible.md"
    bible_rules = bible_path.read_text(encoding="utf-8")[:3500] if bible_path.exists() else ""

    prompt = f"""You are a viral short-form video strategist and science storyteller for YouTube Shorts, Instagram Reels, and Facebook Reels.

CHANNEL BIBLE RULES:
{bible_rules}

EPISODE ASSIGNMENT:
- Day: {day}
- Arc: {arc}
- Topic: {topic}
- Core Twist: {summary}

STRICT OUTPUT REQUIREMENTS:
1. Analyze search & curiosity-gap patterns for this topic and write:
   - "title": High-CTR curiosity-gap title (45-65 chars, no clickbait lies)
   - "seo_description": 2-paragraph social post description (220-350 chars) with a strong opening hook line, concrete historical/scientific keywords for algorithm indexing, and zero generic "like and subscribe" filler
   - "hashtags": 6 to 8 high-reach niche + broad discovery tags (must include #shorts, #sciencehistory, #everydayscience)
2. Write 6 or 7 tight narration beats (12-16 words per beat, 90-105 words total, ~30 seconds).
3. Beat 1 MUST deliver the concrete payoff/hook immediately in the first 3 seconds.
4. "hook_banner" MUST be 3 to 4 uppercase words (max 28 chars) summarizing the hook.
5. Every beat MUST include:
   - "narration": spoken sentence
   - "video_query": 2-3 word stock-video scene/action query that returns real moving footage (e.g. "metal paperclips", "office paperwork", "steel wire factory", "melting chocolate", "popcorn popping")
   - "visual": 2-3 concrete nouns naming the exact physical object or historical subject
   - "alt_visuals": array of 2 backup 2-3 word concrete noun queries for sub-cuts
6. Beat 7 (final beat) MUST be a punchy declarative statement under 14 words that loops back to Beat 1. NEVER use a question mark (?) or "follow for more".

Return ONLY valid JSON matching this exact schema:
{{
  "day": {day},
  "title": "Catchy High-CTR Title",
  "hook_banner": "THREE WORD HOOK",
  "seo_description": "Hook sentence.\\n\\nKeyword-rich explanation of the hidden origin story.",
  "caption": "One-sentence summary under 110 characters.",
  "hashtags": ["#shorts", "#sciencehistory", "#everydayscience", "#didyouknow", "#inventions", "#facts"],
  "beats": [
    {{
      "narration": "...",
      "video_query": "moving stock scene",
      "visual": "concrete object noun",
      "alt_visuals": ["backup noun one", "backup noun two"]
    }}
  ],
  "facts_to_verify": ["Fact 1 with year/name", "Fact 2 with year/name"]
}}"""

    script = _sanitize_script(ask_json(prompt), day, topic)
    out_file = OUT / f"day{day}.json"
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
    print(f"Generated {out_file}: '{script['title']}' ({len(script['beats'])} beats).")


if __name__ == "__main__":
    main()

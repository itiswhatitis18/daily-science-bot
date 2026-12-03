"""Write today's screenplay -> out/dayN.json (edit it by hand if you like).

Usage:
  python make_script.py            # next day according to the ledger
  python make_script.py --day 5    # a specific day
  python make_script.py --force    # overwrite an existing out/dayN.json
"""
import json
import argparse
from common import ROOT, OUT, db, next_day, ask_json

SCHEMA = """{
  "title": "max 60 chars, curiosity-driven, never a lie",
  "hook": "the opening line, under 12 words",
  "summary": "2 sentences: the story told in this video",
  "beats": [
    {"narration": "spoken words for this beat", "visual": "2-4 word stock-footage search query, concrete and filmable"}
  ],
  "facts": ["every factual claim made, so a human can verify it"],
  "caption": "short post caption ending with a question that invites comments",
  "hashtags": ["5 to 8 hashtags without the # sign"]
}"""

RULES = """RULES FOR THIS SCRIPT
- Total narration 110-140 words. 6 to 9 beats. The first beat IS the hook.
- Hook under 3 seconds when spoken. No greeting, no "did you know".
- One idea per beat. Use one simple analogy in the middle.
- End with a payoff, then a line that makes people rewatch or follow.
- Never invent facts, dates or quotes. If you are not sure, leave it out.
- Visual queries must be things stock-footage libraries really have."""


def build_prompt(bible, ep, past):
    past_txt = (
        "\n".join(f"- [{t}] hook: {h} | {s}" for t, s, h in past)
        or "(nothing yet - this is the first video)"
    )
    return (
        bible
        + "\n\n---\nALREADY PUBLISHED (never repeat a topic, story or hook; "
        "you may briefly call back to one):\n"
        + past_txt
        + "\n\n---\nTODAY'S EPISODE\nArc: "
        + ep["arc"]
        + " (episode "
        + str(ep.get("arc_episode", "?"))
        + " of 10)\nArc visual mood: "
        + ep.get("visual_style", "")
        + "\nTopic: "
        + ep["topic"]
        + "\nAngle: "
        + ep["angle"]
        + "\n\n"
        + RULES
        + "\n\nReturn ONLY JSON in exactly this shape:\n"
        + SCHEMA
    )


def validate(s):
    for k in ("title", "hook", "summary", "beats", "caption", "hashtags"):
        if k not in s:
            raise ValueError("missing key: " + k)
    if not s["beats"]:
        raise ValueError("no beats")
    for b in s["beats"]:
        if not b.get("narration") or not b.get("visual"):
            raise ValueError("a beat is missing narration or visual")
    return sum(len(b["narration"].split()) for b in s["beats"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", type=int)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()

    day = a.day or next_day()
    target = OUT / f"day{day}.json"
    if target.exists() and not a.force:
        raise SystemExit(f"{target.name} already exists. Edit it, or use --force.")

    plan = json.loads((ROOT / "plan.json").read_text(encoding="utf-8"))
    if day > len(plan):
        raise SystemExit("The plan is finished. Time to plan the next season!")
    ep = plan[day - 1]
    bible = (ROOT / "bible.md").read_text(encoding="utf-8")
    past = (
        db()
        .execute("SELECT topic, summary, hook FROM videos ORDER BY day DESC LIMIT 40")
        .fetchall()
    )

    print(f"Day {day}: {ep['topic']}  (arc: {ep['arc']})")
    draft = ask_json(build_prompt(bible, ep, past))
    final = ask_json(
        "You are a harsh short-form video editor. Check this screenplay against "
        "the rules and the style guide below. Fix a weak hook, jargon, filler, "
        "repeated ideas, unverifiable facts and a word count outside 110-140. "
        "Return the improved screenplay as JSON in the SAME shape.\n\n"
        + RULES
        + "\n\nSTYLE GUIDE\n"
        + bible
        + "\n\nSCREENPLAY\n"
        + json.dumps(draft)
    )
    words = validate(final)
    target.write_text(json.dumps(final, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\n=== " + final["title"] + " ===")
    for i, b in enumerate(final["beats"], 1):
        print(f"{i}. {b['narration']}\n   [visual: {b['visual']}]")
    print(f"\nWords: {words}  (target 110-140)")
    print("Facts to verify before posting:")
    for f in final.get("facts", []):
        print("  -", f)
    print(f"\nSaved {target}. Edit it if you want, then run: python make_video.py")


if __name__ == "__main__":
    main()

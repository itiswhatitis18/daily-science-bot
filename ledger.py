"""The channel's memory. After you post a video, record it here so the AI
never repeats itself.

  python ledger.py add 1 --yt VIDEO_ID --ig POST_ID --fb POST_ID
  python ledger.py list
"""
import json
import argparse
import sqlite3
from common import ROOT, OUT, db


def add(day, yt, ig, fb):
    src = OUT / f"day{day}.json"
    if not src.exists():
        raise SystemExit(f"{src.name} not found.")
    s = json.loads(src.read_text(encoding="utf-8"))
    plan = json.loads((ROOT / "plan.json").read_text(encoding="utf-8"))
    ep = plan[day - 1]
    try:
        with db() as con:
            con.execute(
                "INSERT INTO videos(day, arc, topic, summary, hook, script, yt_id, ig_id, fb_id)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (day, ep["arc"], ep["topic"], s["summary"], s["hook"],
                 json.dumps(s, ensure_ascii=False), yt, ig, fb),
            )
    except sqlite3.IntegrityError:
        raise SystemExit(f"Day {day} is already in the ledger.")
    print(f"Recorded day {day}: {ep['topic']}")


def show():
    rows = db().execute("SELECT day, arc, topic, hook, posted_at FROM videos ORDER BY day").fetchall()
    if not rows:
        print("Ledger is empty.")
    for d, arc, topic, hook, at in rows:
        print(f"{d:>3} | {arc} | {topic} | {hook} | {at}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add")
    p.add_argument("day", type=int)
    p.add_argument("--yt")
    p.add_argument("--ig")
    p.add_argument("--fb")
    sub.add_parser("list")
    a = ap.parse_args()
    if a.cmd == "add":
        add(a.day, a.yt, a.ig, a.fb)
    else:
        show()

import argparse
import datetime
import glob
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
STATE_PATH = OUT_DIR / "tg_state.json"
OUT_DIR.mkdir(parents=True, exist_ok=True)

APPROVE_WORDS = {"ok", "okay", "k", "approve", "approved", "yes", "y", "publish", "post", "go"}
STATS_WORDS = {"stats", "stat", "views", "analytics", "report", "metrics"}
UPGRADE_WORDS = {"upgrade", "optimize", "strategy", "audience", "best"}


def resolve_workflow():
    event_name = (os.getenv("EVENT_NAME") or "").strip()
    manual_mode = (os.getenv("MANUAL_MODE") or "").strip()
    manual_day = (os.getenv("MANUAL_DAY") or "").strip()

    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    now_ist = datetime.datetime.now(ist)
    today_str = now_ist.strftime("%Y-%m-%d")

    days = {}
    generated_today = False
    for p in glob.glob(str(OUT_DIR / "day*.json")):
        m = re.search(r"day(\d+)\.json$", p)
        if m:
            d = int(m.group(1))
            try:
                data = json.load(open(p, encoding="utf-8"))
            except Exception:
                data = {}
            days[d] = bool(data.get("_published"))
            if data.get("_generated_date") == today_str or (data.get("_published_at") or "").startswith(today_str):
                generated_today = True

    unpublished = sorted(d for d, pub in days.items() if not pub)
    day = int(manual_day) if manual_day else (
        unpublished[0] if unpublished else ((max(days) + 1) if days else 1)
    )

    if event_name == "workflow_dispatch":
        mode = manual_mode or "preview"
    else:
        past_morning_trigger = (now_ist.hour > 8) or (now_ist.hour == 8 and now_ist.minute >= 30)
        has_pending_preview = (OUT_DIR / f"day{day}.json").exists() and not days.get(day, False)
        if past_morning_trigger and not generated_today and not has_pending_preview:
            mode = "preview"
        else:
            mode = "poll_tg"

    print(f"day={day}")
    print(f"mode={mode}")


def _tg_base() -> str:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN.")
    return f"https://api.telegram.org/bot{token}"


def _chat_id() -> str:
    cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not cid:
        raise RuntimeError("Missing TELEGRAM_CHAT_ID.")
    return cid


def send_message(text: str):
    import requests
    try:
        requests.post(
            f"{_tg_base()}/sendMessage",
            data={"chat_id": _chat_id(), "text": text, "disable_web_page_preview": "true"},
            timeout=20,
        )
    except Exception as e:
        print(f"[TG] sendMessage warning: {e}")


def send_video_for_approval(day: int):
    import requests
    meta_path = OUT_DIR / f"day{day}.json"
    video_path = OUT_DIR / f"day{day}.mp4"
    if not meta_path.exists() or not video_path.exists():
        raise FileNotFoundError(f"Missing {meta_path} or {video_path}")

    data = json.load(open(meta_path, encoding="utf-8"))
    title = data.get("yt_title") or data.get("title") or f"Day {day}"
    topic = data.get("topic", "")
    narration = " ".join(b.get("narration", "").strip() for b in data.get("beats", []) if b.get("narration"))

    caption = (
        f"🎬 *Day {day} Preview* — {title}\n"
        f"Topic: {topic}\n\n"
        f"{narration[:640]}\n\n"
        f"Reply *ok* to publish, *stats* for 1-week leaderboard, *upgrade* to tune strategy, or send *edit instructions*."
    )[:1020]

    with open(video_path, "rb") as vf:
        res = requests.post(
            f"{_tg_base()}/sendVideo",
            data={"chat_id": _chat_id(), "caption": caption, "parse_mode": "Markdown"},
            files={"video": (video_path.name, vf, "video/mp4")},
            timeout=180,
        )
    if not res.ok:
        print(f"[TG] sendVideo failed ({res.status_code}): {res.text[:300]} — falling back to text.")
        send_message(caption.replace("*", ""))


def _load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.load(open(STATE_PATH, encoding="utf-8"))
        except Exception:
            pass
    return {"last_update_id": 0, "pending_day": None}


def _save_state(state: dict):
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _find_pending_day(state: dict) -> int | None:
    if state.get("pending_day"):
        p = OUT_DIR / f"day{state['pending_day']}.json"
        if p.exists():
            d = json.load(open(p, encoding="utf-8"))
            if not d.get("_published"):
                return int(state["pending_day"])

    candidates = []
    for p in sorted(OUT_DIR.glob("day*.json")):
        try:
            d = json.load(open(p, encoding="utf-8"))
            if "day" in d and not d.get("_published"):
                candidates.append(int(d["day"]))
        except Exception:
            continue
    return max(candidates) if candidates else None


def poll_updates():
    import requests
    state = _load_state()
    offset = int(state.get("last_update_id", 0)) + 1
    expected_chat = str(_chat_id())

    try:
        r = requests.get(
            f"{_tg_base()}/getUpdates",
            params={"offset": offset, "timeout": 5, "allowed_updates": json.dumps(["message"])},
            timeout=20,
        )
        r.raise_for_status()
        updates = r.json().get("result", [])
    except Exception as e:
        print(f"[TG] getUpdates error: {e}")
        return

    if not updates:
        print("[TG] No new Telegram replies.")
        return

    latest_cmd = None
    for upd in updates:
        uid = upd.get("update_id", 0)
        if uid >= offset:
            state["last_update_id"] = uid

        msg = upd.get("message") or {}
        chat = msg.get("chat") or {}
        if str(chat.get("id", "")) != expected_chat:
            continue
        text = (msg.get("text") or "").strip()
        if text:
            latest_cmd = text

    _save_state(state)

    if not latest_cmd:
        print("[TG] No text commands found in new updates.")
        return

    clean_word = latest_cmd.lower().strip(".,!?/ ")
    if clean_word in STATS_WORDS:
        print("[TG] 1-week stats status requested via Telegram.")
        subprocess.run([sys.executable, "analytics_feedback.py", "--mode", "status"], check=True)
        return

    if clean_word in UPGRADE_WORDS:
        print("[TG] 1-week strategy upgrade forced via Telegram.")
        subprocess.run([sys.executable, "analytics_feedback.py", "--mode", "force"], check=True)
        return

    day = _find_pending_day(state)
    if day is None:
        print(f"[TG] Received '{latest_cmd}', but no unpublished day is waiting for approval.")
        return

    meta_path = OUT_DIR / f"day{day}.json"
    data = json.load(open(meta_path, encoding="utf-8"))

    if clean_word in APPROVE_WORDS:
        print(f"[TG] Approved Day {day} via '{latest_cmd}'. Rendering & publishing...")
        send_message(f"🚀 Approved Day {day}! Rendering final video & publishing to YouTube, Instagram, and Facebook...")
        video_path = OUT_DIR / f"day{day}.mp4"
        if not video_path.exists():
            subprocess.run([sys.executable, "make_video.py", "--day", str(day)], check=True)
        subprocess.run([sys.executable, "publish_all.py", "--day", str(day)], check=True)
        state["pending_day"] = None
        _save_state(state)
    else:
        print(f"[TG] Revision requested for Day {day}: {latest_cmd}")
        data["_feedback"] = latest_cmd
        data["_revised"] = True
        meta_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

        send_message(f"✏️ Got your edit for Day {day}: \"{latest_cmd}\"\nRegenerating script & clean voiceover now...")
        subprocess.run([sys.executable, "make_script.py", "--day", str(day), "--revise"], check=True)
        subprocess.run([sys.executable, "make_video.py", "--day", str(day)], check=True)
        send_video_for_approval(day)
        state["pending_day"] = day
        _save_state(state)


def set_pending_day(day: int):
    state = _load_state()
    state["pending_day"] = day
    _save_state(state)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=["resolve_workflow", "send_video_for_approval", "poll_updates", "set_pending"],
    )
    parser.add_argument("day", type=int, nargs="?")
    args = parser.parse_args()

    if args.action == "resolve_workflow":
        resolve_workflow()
    elif args.action == "send_video_for_approval":
        if args.day is None:
            raise ValueError("Day argument required for send_video_for_approval")
        set_pending_day(args.day)
        send_video_for_approval(args.day)
    elif args.action == "set_pending":
        if args.day is None:
            raise ValueError("Day argument required for set_pending")
        set_pending_day(args.day)
    elif args.action == "poll_updates":
        poll_updates()


if __name__ == "__main__":
    main()

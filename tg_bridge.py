"""Telegram approval & interactive modification bridge for Daily Science Bot."""
import os
import sys
import json
import requests
from common import OUT

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
API = f"https://api.telegram.org/bot{TOKEN}"


def _send_text(text: str):
    if not TOKEN or not CHAT_ID:
        return
    requests.post(f"{API}/sendMessage", json={"chat_id": CHAT_ID, "text": text}, timeout=20)


def send_video_for_approval(day: int):
    mp4 = OUT / f"day{day}.mp4"
    meta_file = OUT / f"day{day}.json"
    if not mp4.exists():
        raise SystemExit(f"Missing {mp4}")

    data = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {}
    title = data.get("title", f"Day {day}")
    rev = int(data.get("_revision_count", 0))
    rev_tag = f" (Rev #{rev})" if rev > 0 else ""

    caption = (
        f"Day {day}{rev_tag}: {title}\n\n"
        "• Reply 'ok' or 'yes' to publish to YouTube, Instagram & Facebook.\n"
        "• Or reply with ANY edits you want (e.g., fix voice/music, change clips, verify facts) — "
        "I will research your changes and regenerate the video."
    )

    with open(mp4, "rb") as f:
        r = requests.post(
            f"{API}/sendVideo",
            data={"chat_id": CHAT_ID, "caption": caption[:1024]},
            files={"video": (mp4.name, f, "video/mp4")},
            timeout=120,
        )
    r.raise_for_status()

    seo = data.get("seo_description", "")
    tags = " ".join(data.get("hashtags", []))
    if seo or tags:
        _send_text(f"SEO Metadata for Day {day}:\n\nTitle: {title}\n\n{seo}\n\n{tags}")
    print(f"Sent Day {day}{rev_tag} video + SEO metadata to Telegram.")


def check_telegram(day: int):
    meta_file = OUT / f"day{day}.json"
    if not meta_file.exists():
        print("ACTION=wait")
        return

    data = json.loads(meta_file.read_text(encoding="utf-8"))
    if data.get("_published"):
        print("ACTION=done")
        return

    last_handled_id = int(data.get("_feedback_update_id", 0))
    r = requests.get(f"{API}/getUpdates", params={"offset": last_handled_id + 1, "limit": 50}, timeout=20)
    r.raise_for_status()

    latest_msg = None
    max_uid = last_handled_id
    for upd in r.json().get("result", []):
        uid = int(upd.get("update_id", 0))
        if uid > max_uid:
            max_uid = uid
        msg = upd.get("message") or upd.get("edited_message") or {}
        if str(msg.get("chat", {}).get("id", "")) == CHAT_ID and msg.get("text"):
            latest_msg = (uid, msg["text"].strip())

    if not latest_msg:
        print("ACTION=wait")
        return

    uid, text = latest_msg
    low = text.lower().strip(" .!?,")

    if low in ("ok", "yes", "approve", "approved", "publish", "go", "good"):
        data["_approved"] = True
        data["_feedback_update_id"] = uid
        meta_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        _send_text(f"Approved! Publishing Day {day} to YouTube, Instagram & Facebook now...")
        print("ACTION=publish")
    else:
        data["_approved"] = False
        data["_feedback"] = text
        data["_feedback_update_id"] = uid
        meta_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        _send_text(f"Got your modification request for Day {day}:\n\"{text}\"\n\nResearching facts, updating script & regenerating video now...")
        print("ACTION=modify")


if __name__ == "__main__":
    cmd = sys.argv[1]
    day_num = int(sys.argv[2])
    if cmd == "send_video_for_approval":
        send_video_for_approval(day_num)
    elif cmd == "check_telegram":
        check_telegram(day_num)

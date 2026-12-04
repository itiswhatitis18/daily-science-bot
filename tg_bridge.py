import json
import os
import sys
import time
import requests

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = str(os.environ["TELEGRAM_CHAT_ID"])
BASE = f"https://api.telegram.org/bot{TOKEN}"


def _request_with_retry(method: str, url: str, retries: int = 5, **kwargs):
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            r = requests.request(method, url, **kwargs)
            r.raise_for_status()
            return r
        except Exception as e:
            last_err = e
            print(f"[Telegram retry {attempt}/{retries}] {type(e).__name__}: {e}")
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"Telegram request failed after {retries} attempts: {last_err}")


def send_script(day: int):
    path = f"out/day{day}.json"
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    beats = data.get("beats", [])
    narration = "\n".join(f"{i+1}. {b.get('narration', '')}" for i, b in enumerate(beats))
    facts = "\n".join(f"- {fact}" for fact in data.get("facts_to_verify", []))

    msg = (
        f"DAY {day} SCRIPT REVIEW\n"
        f"Title: {data.get('title', 'Untitled')}\n\n"
        f"{narration}\n\n"
        f"Verify Facts:\n{facts or 'None listed'}\n\n"
        f"Reply 'ok' to approve, or reply with edited numbered lines (1. ...). "
        f"Auto-approves in 4 hours."
    )

    r = _request_with_retry(
        "POST",
        f"{BASE}/sendMessage",
        json={"chat_id": CHAT_ID, "text": msg[:4000]},
        timeout=(10, 30),
    )
    res = r.json()["result"]
    data["_tg_msg_id"] = res["message_id"]
    data["_tg_sent_ts"] = res["date"]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"Sent Day {day} script to Telegram (msg_id={res['message_id']}).")


def check_approval(day: int):
    path = f"out/day{day}.json"
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    sent_ts = data.get("_tg_sent_ts", 0)
    try:
        r = _request_with_retry(
            "GET",
            f"{BASE}/getUpdates",
            params={"timeout": 5},
            timeout=(10, 30),
        )
    except Exception as e:
        print(f"Warning: Telegram unreachable ({e}) — auto-approving script.")
        return

    latest_reply = None
    for upd in r.json().get("result", []):
        msg = upd.get("message", {})
        if str(msg.get("chat", {}).get("id")) == CHAT_ID and msg.get("date", 0) > sent_ts:
            if msg.get("text"):
                latest_reply = msg["text"].strip()

    if not latest_reply:
        print("No reply received — auto-approving script.")
        return

    if latest_reply.lower() in {"ok", "approve", "yes", "lgtm"}:
        print("Approved via Telegram reply.")
        return

    beats = data.get("beats", [])
    for line in latest_reply.splitlines():
        if "." in line and line.split(".", 1)[0].strip().isdigit():
            idx = int(line.split(".", 1)[0].strip()) - 1
            if 0 <= idx < len(beats):
                beats[idx]["narration"] = line.split(".", 1)[1].strip()
    data["beats"] = beats
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print("Applied Telegram edits to script.")


def send_video(day: int):
    video_path = f"out/day{day}.mp4"
    json_path = f"out/day{day}.json"
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    caption = (
        f"Day {day} Ready to Post\n\n"
        f"Title: {data.get('title', '')}\n"
        f"Caption: {data.get('caption', '')}\n"
        f"Hashtags: {' '.join(data.get('hashtags', []))}"
    )[:1024]

    last_err = None
    for attempt in range(1, 6):
        try:
            with open(video_path, "rb") as vf:
                r = requests.post(
                    f"{BASE}/sendVideo",
                    data={"chat_id": CHAT_ID, "caption": caption, "supports_streaming": True},
                    files={"video": vf},
                    timeout=(15, 180),
                )
            r.raise_for_status()
            print(f"Delivered Day {day} video to Telegram.")
            return
        except Exception as e:
            last_err = e
            print(f"[Telegram video retry {attempt}/5] {type(e).__name__}: {e}")
            if attempt < 5:
                time.sleep(3 * attempt)
    raise RuntimeError(f"Failed to send video after 5 attempts: {last_err}")


if __name__ == "__main__":
    cmd, day_num = sys.argv[1], int(sys.argv[2])
    if cmd == "send_script":
        send_script(day_num)
    elif cmd == "check_approval":
        check_approval(day_num)
    elif cmd == "send_video":
        send_video(day_num)

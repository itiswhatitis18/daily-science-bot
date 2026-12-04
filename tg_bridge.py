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


def send_video_for_approval(day: int):
    video_path = f"out/day{day}.mp4"
    json_path = f"out/day{day}.json"
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    title = data.get("title", f"Day {day} Hidden Origin")
    desc = data.get("seo_description") or data.get("caption", "")
    tags = " ".join(data.get("hashtags", []))

    short_caption = (
        f"DAY {day} READY FOR APPROVAL\n\n"
        f"Title: {title}\n\n"
        f"Reply 'ok' or 'yes' to publish on YouTube Shorts, Instagram Reels & Facebook Reels."
    )[:1024]

    last_err = None
    for attempt in range(1, 6):
        try:
            with open(video_path, "rb") as vf:
                r = requests.post(
                    f"{BASE}/sendVideo",
                    data={"chat_id": CHAT_ID, "caption": short_caption, "supports_streaming": True},
                    files={"video": vf},
                    timeout=(15, 180),
                )
            r.raise_for_status()
            res = r.json()["result"]
            break
        except Exception as e:
            last_err = e
            print(f"[Telegram video retry {attempt}/5] {type(e).__name__}: {e}")
            if attempt < 5:
                time.sleep(3 * attempt)
    else:
        raise RuntimeError(f"Failed to send video after 5 attempts: {last_err}")

    # Send full analyzed SEO description + hashtags in a clean follow-up message
    details_msg = (
        f"DAY {day} PUBLISH METADATA\n\n"
        f"Title:\n{title}\n\n"
        f"Description:\n{desc}\n\n"
        f"Hashtags:\n{tags}\n\n"
        f"Reply 'ok' or 'yes' to publish now."
    )[:4000]

    r2 = _request_with_retry(
        "POST",
        f"{BASE}/sendMessage",
        json={"chat_id": CHAT_ID, "text": details_msg},
        timeout=(10, 30),
    )
    res2 = r2.json()["result"]

    data["_tg_video_msg_id"] = res["message_id"]
    data["_tg_video_sent_ts"] = res2["date"]
    data["_approved_to_publish"] = False
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"Sent Day {day} video + SEO metadata to Telegram (awaiting 'ok'/'yes').")


def check_publish_approval(day: int):
    json_path = f"out/day{day}.json"
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if data.get("_approved_to_publish"):
        print(f"Day {day} already approved for publishing.")
        return

    sent_ts = data.get("_tg_video_sent_ts", 0)
    r = _request_with_retry(
        "GET",
        f"{BASE}/getUpdates",
        params={"timeout": 5},
        timeout=(10, 30),
    )

    approved = False
    for upd in r.json().get("result", []):
        msg = upd.get("message", {})
        if str(msg.get("chat", {}).get("id")) == CHAT_ID and msg.get("date", 0) >= sent_ts:
            txt = (msg.get("text") or "").strip().lower()
            if txt in {"ok", "yes", "y", "approve", "approved", "publish", "go", "lgtm"} or txt.startswith(("ok ", "yes ")):
                approved = True

    data["_approved_to_publish"] = approved
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    if approved:
        print(f"Confirmed 'ok'/'yes' reply on Telegram for Day {day} — proceeding to publish.")
    else:
        print(f"No 'ok'/'yes' reply received yet for Day {day} — waiting before publishing.")


if __name__ == "__main__":
    cmd, day_num = sys.argv[1], int(sys.argv[2])
    if cmd == "send_video_for_approval":
        send_video_for_approval(day_num)
    elif cmd == "check_publish_approval":
        check_publish_approval(day_num)

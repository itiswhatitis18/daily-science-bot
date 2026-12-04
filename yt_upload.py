"""Auto-upload out/dayN.mp4 to YouTube Shorts via YouTube Data API v3 (OAuth2 refresh token).

Usage:
  python yt_upload.py --day 2
"""
import os
import json
import time
import argparse
from pathlib import Path
import requests
from common import OUT, db, next_day


def _get_access_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def _notify_telegram(text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": str(chat_id), "text": text},
            timeout=20,
        )
    except Exception as e:
        print(f"[Telegram notify note] {e}")


def upload_short(day: int):
    cid = os.environ.get("YT_CLIENT_ID")
    csec = os.environ.get("YT_CLIENT_SECRET")
    rtok = os.environ.get("YT_REFRESH_TOKEN")
    if not (cid and csec and rtok):
        print("YouTube secrets not configured yet — skipping auto-upload (Telegram delivery active).")
        return

    video_path = OUT / f"day{day}.mp4"
    json_path = OUT / f"day{day}.json"
    if not video_path.exists():
        raise SystemExit(f"{video_path} not found.")

    data = json.loads(json_path.read_text(encoding="utf-8")) if json_path.exists() else {}
    if data.get("yt_id"):
        print(f"Day {day} already uploaded to YouTube (yt_id={data['yt_id']}).")
        return

    raw_title = data.get("title", f"Hidden Science Origin Day {day}").strip()
    title = raw_title if "#shorts" in raw_title.lower() else f"{raw_title} #Shorts"
    title = title[:100]

    hashtags = " ".join(data.get("hashtags") or ["#sciencehistory", "#everydayscience", "#shorts"])
    description = (
        f"{data.get('caption', raw_title)}\n\n"
        f"{hashtags}\n\n"
        f"Footage: Coverr / Wikimedia Commons"
    )[:5000]
    privacy = os.environ.get("YT_PRIVACY", "public")

    access_token = _get_access_token(cid, csec, rtok)
    file_size = video_path.stat().st_size

    init_resp = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos",
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(file_size),
            "X-Upload-Content-Type": "video/mp4",
        },
        json={
            "snippet": {
                "title": title,
                "description": description,
                "tags": [t.lstrip("#") for t in hashtags.split()],
                "categoryId": "28",  # Science & Technology
            },
            "status": {
                "privacyStatus": privacy,
                "selfDeclaredMadeForKids": False,
            },
        },
        timeout=30,
    )
    init_resp.raise_for_status()
    upload_url = init_resp.headers["Location"]

    for attempt in range(1, 4):
        try:
            with open(video_path, "rb") as vf:
                up = requests.put(
                    upload_url,
                    headers={"Content-Type": "video/mp4", "Content-Length": str(file_size)},
                    data=vf,
                    timeout=300,
                )
            up.raise_for_status()
            yt_id = up.json()["id"]
            break
        except Exception as e:
            print(f"[YouTube upload retry {attempt}/3] {e}")
            if attempt == 3:
                raise
            time.sleep(3 * attempt)

    data["yt_id"] = yt_id
    if json_path.exists():
        json_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    con = db()
    con.execute("UPDATE videos SET yt_id = ? WHERE day = ?", (yt_id, day))
    con.commit()

    url = f"https://youtube.com/shorts/{yt_id}"
    print(f"Published Day {day} to YouTube Shorts: {url}")
    _notify_telegram(f"Published Day {day} to YouTube Shorts ({privacy}):\n{url}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", type=int)
    args = ap.parse_args()
    day = args.day or max(next_day() - 1, 1)
    upload_short(day)


if __name__ == "__main__":
    main()

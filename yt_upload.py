"""Publish approved out/dayN.mp4 to YouTube Shorts, Facebook Reels & Instagram Reels.

Usage:
  python publish_all.py --day 1
"""
import os
import json
import time
import argparse
from pathlib import Path
import requests
from common import OUT, db


def _notify_telegram(text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": str(chat_id), "text": text[:4000]},
            timeout=20,
        )
    except Exception as e:
        print(f"[Telegram notify note] {e}")


# ---------- 1. YouTube Shorts (YouTube Data API v3) ----------
def _publish_youtube(video_path: Path, title: str, full_description: str, hashtags: list[str]) -> str | None:
    cid = os.environ.get("YT_CLIENT_ID")
    csec = os.environ.get("YT_CLIENT_SECRET")
    rtok = os.environ.get("YT_REFRESH_TOKEN")
    if not (cid and csec and rtok):
        print("[YouTube] Secrets not set — skipping YouTube.")
        return None

    tok_resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": cid,
            "client_secret": csec,
            "refresh_token": rtok,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    tok_resp.raise_for_status()
    access_token = tok_resp.json()["access_token"]

    yt_title = title if "#shorts" in title.lower() else f"{title} #Shorts"
    yt_title = yt_title[:100]
    privacy = os.environ.get("YT_PRIVACY", "public")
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
                "title": yt_title,
                "description": full_description[:5000],
                "tags": [t.lstrip("#") for t in hashtags],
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

    with open(video_path, "rb") as vf:
        up = requests.put(
            upload_url,
            headers={"Content-Type": "video/mp4", "Content-Length": str(file_size)},
            data=vf,
            timeout=300,
        )
    up.raise_for_status()
    yt_id = up.json()["id"]
    print(f"[YouTube] Published: https://youtube.com/shorts/{yt_id}")
    return yt_id


# ---------- 2. Facebook Reels (Official Meta Graph API 3-Step Upload) ----------
def _publish_facebook_reel(video_path: Path, full_caption: str) -> str | None:
    page_id = os.environ.get("META_PAGE_ID")
    token = os.environ.get("META_ACCESS_TOKEN")
    if not (page_id and token):
        print("[Facebook] META_PAGE_ID / META_ACCESS_TOKEN not set — skipping Facebook.")
        return None

    graph = "https://graph.facebook.com/v22.0"
    start = requests.post(
        f"{graph}/{page_id}/video_reels",
        params={"upload_phase": "start", "access_token": token},
        timeout=30,
    )
    start.raise_for_status()
    start_data = start.json()
    video_id = start_data["video_id"]
    upload_url = start_data["upload_url"]

    file_size = video_path.stat().st_size
    with open(video_path, "rb") as vf:
        up = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {token}",
                "offset": "0",
                "file_size": str(file_size),
            },
            data=vf,
            timeout=300,
        )
    up.raise_for_status()

    fin = requests.post(
        f"{graph}/{page_id}/video_reels",
        params={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": full_caption[:2200],
            "access_token": token,
        },
        timeout=60,
    )
    fin.raise_for_status()
    print(f"[Facebook] Published Reel ID: {video_id}")
    return str(video_id)


# ---------- 3. Instagram Reels (Official Instagram Graph API via Temp GitHub Release URL) ----------
def _create_temp_release_url(video_path: Path, day: int):
    gh_token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not (gh_token and repo):
        raise RuntimeError("GITHUB_TOKEN or GITHUB_REPOSITORY missing for temporary IG hosting.")

    tag = f"temp-ig-day{day}-{int(time.time())}"
    headers = {"Authorization": f"Bearer {gh_token}", "Accept": "application/vnd.github+json"}
    rel = requests.post(
        f"https://api.github.com/repos/{repo}/releases",
        headers=headers,
        json={"tag_name": tag, "name": tag, "draft": False, "prerelease": True},
        timeout=30,
    )
    rel.raise_for_status()
    rel_json = rel.json()
    rel_id = rel_json["id"]
    upload_url = rel_json["upload_url"].split("{")[0]

    with open(video_path, "rb") as vf:
        up = requests.post(
            f"{upload_url}?name=day{day}.mp4",
            headers={**headers, "Content-Type": "video/mp4"},
            data=vf,
            timeout=180,
        )
    up.raise_for_status()
    asset_id = up.json()["id"]

    # Resolve signed public CDN URL (valid for ~1 hour)
    dl = requests.get(
        f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}",
        headers={"Authorization": f"Bearer {gh_token}", "Accept": "application/octet-stream"},
        allow_redirects=False,
        timeout=30,
    )
    signed_url = dl.headers["Location"]
    return signed_url, rel_id, tag


def _cleanup_temp_release(rel_id: int, tag: str):
    gh_token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not (gh_token and repo):
        return
    headers = {"Authorization": f"Bearer {gh_token}", "Accept": "application/vnd.github+json"}
    requests.delete(f"https://api.github.com/repos/{repo}/releases/{rel_id}", headers=headers, timeout=20)
    requests.delete(f"https://api.github.com/repos/{repo}/git/refs/tags/{tag}", headers=headers, timeout=20)


def _publish_instagram_reel(video_path: Path, day: int, full_caption: str) -> str | None:
    ig_user_id = os.environ.get("IG_USER_ID")
    token = os.environ.get("META_ACCESS_TOKEN")
    if not (ig_user_id and token):
        print("[Instagram] IG_USER_ID / META_ACCESS_TOKEN not set — skipping Instagram.")
        return None

    graph = "https://graph.facebook.com/v22.0"
    signed_url, rel_id, tag = _create_temp_release_url(video_path, day)
    try:
        container = requests.post(
            f"{graph}/{ig_user_id}/media",
            data={
                "media_type": "REELS",
                "video_url": signed_url,
                "caption": full_caption[:2200],
                "share_to_feed": "true",
                "access_token": token,
            },
            timeout=60,
        )
        container.raise_for_status()
        creation_id = container.json()["id"]

        # Poll container processing status (typically 15-45 seconds)
        for _ in range(24):
            time.sleep(5)
            st = requests.get(
                f"{graph}/{creation_id}",
                params={"fields": "status_code", "access_token": token},
                timeout=30,
            ).json()
            code = st.get("status_code")
            if code == "FINISHED":
                break
            if code == "ERROR":
                raise RuntimeError(f"Instagram Reels container processing failed: {st}")
        else:
            raise RuntimeError("Instagram Reels container timed out waiting for FINISHED.")

        pub = requests.post(
            f"{graph}/{ig_user_id}/media_publish",
            data={"creation_id": creation_id, "access_token": token},
            timeout=60,
        )
        pub.raise_for_status()
        ig_id = pub.json()["id"]
        print(f"[Instagram] Published Reel ID: {ig_id}")
        return str(ig_id)
    finally:
        _cleanup_temp_release(rel_id, tag)


def publish_day(day: int):
    json_path = OUT / f"day{day}.json"
    video_path = OUT / f"day{day}.mp4"
    if not json_path.exists() or not video_path.exists():
        print(f"Day {day} files not ready yet — skipping publish.")
        return

    data = json.loads(json_path.read_text(encoding="utf-8"))
    if data.get("_published"):
        print(f"Day {day} already published.")
        return
    if not data.get("_approved_to_publish"):
        print(f"Day {day} awaiting 'ok'/'yes' reply on Telegram — not publishing yet.")
        return

    title = data.get("title", f"Hidden Science Origin Day {day}").strip()
    desc = (data.get("seo_description") or data.get("caption") or title).strip()
    hashtags = data.get("hashtags") or ["#shorts", "#sciencehistory", "#everydayscience"]
    tags_str = " ".join(hashtags)

    full_social_caption = f"{title}\n\n{desc}\n\n{tags_str}\n\nFootage: Coverr / Wikimedia Commons"

    results = {}
    if not data.get("yt_id"):
        try:
            yt_id = _publish_youtube(video_path, title, full_social_caption, hashtags)
            if yt_id:
                data["yt_id"] = yt_id
                results["YouTube Shorts"] = f"https://youtube.com/shorts/{yt_id}"
        except Exception as e:
            print(f"[YouTube Error] {e}")
            results["YouTube Error"] = str(e)

    if not data.get("fb_id"):
        try:
            fb_id = _publish_facebook_reel(video_path, full_social_caption)
            if fb_id:
                data["fb_id"] = fb_id
                results["Facebook Reels"] = f"Published (Video ID: {fb_id})"
        except Exception as e:
            print(f"[Facebook Error] {e}")
            results["Facebook Error"] = str(e)

    if not data.get("ig_id"):
        try:
            ig_id = _publish_instagram_reel(video_path, day, full_social_caption)
            if ig_id:
                data["ig_id"] = ig_id
                results["Instagram Reels"] = f"Published (Media ID: {ig_id})"
        except Exception as e:
            print(f"[Instagram Error] {e}")
            results["Instagram Error"] = str(e)

    any_published = bool(data.get("yt_id") or data.get("fb_id") or data.get("ig_id"))
    if any_published:
        data["_published"] = True
        con = db()
        con.execute(
            "UPDATE videos SET yt_id = ?, ig_id = ?, fb_id = ?, posted_at = CURRENT_TIMESTAMP WHERE day = ?",
            (data.get("yt_id"), data.get("ig_id"), data.get("fb_id"), day),
        )
        con.commit()

        summary_lines = [f"DAY {day} PUBLISHED: {title}\n"] + [f"- {k}: {v}" for k, v in results.items()]
        _notify_telegram("\n".join(summary_lines))
    else:
        print("No platforms published (check platform API secrets in GitHub Settings).")

    json_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", type=int, required=True)
    args = ap.parse_args()
    publish_day(args.day)


if __name__ == "__main__":
    main()

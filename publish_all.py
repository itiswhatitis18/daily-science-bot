import argparse
import json
import os
import time
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"


def send_telegram(text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"},
            timeout=15,
        )
    except Exception as e:
        print(f"[Telegram] Warning: {e}")


def publish_youtube(video_path: Path, title: str, description: str) -> str:
    client_id = os.environ.get("YT_CLIENT_ID", "").strip()
    client_secret = os.environ.get("YT_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("YT_REFRESH_TOKEN", "").strip()
    privacy = (os.environ.get("YT_PRIVACY", "public") or "public").strip()

    if not (client_id and client_secret and refresh_token):
        raise RuntimeError("Missing YouTube OAuth secrets.")

    tok_res = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=20,
    )
    tok_res.raise_for_status()
    access_token = tok_res.json()["access_token"]

    meta = {
        "snippet": {
            "title": title[:95],
            "description": description[:4900],
            "categoryId": "28",  # Science & Technology
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }

    init_res = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos",
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(video_path.stat().st_size),
            "X-Upload-Content-Type": "video/mp4",
        },
        json=meta,
        timeout=30,
    )
    init_res.raise_for_status()
    upload_url = init_res.headers["Location"]

    with open(video_path, "rb") as f:
        up_res = requests.put(
            upload_url,
            headers={"Content-Type": "video/mp4"},
            data=f,
            timeout=180,
        )
    up_res.raise_for_status()
    vid_id = up_res.json()["id"]
    url = f"https://youtube.com/shorts/{vid_id}"
    print(f"[YouTube] Published -> {url}")
    return url


def publish_facebook(video_path: Path, caption: str) -> str:
    token = os.environ.get("META_ACCESS_TOKEN", "").strip()
    page_id = os.environ.get("META_PAGE_ID", "").strip()
    if not (token and page_id):
        raise RuntimeError("Missing META_ACCESS_TOKEN or META_PAGE_ID.")

    with open(video_path, "rb") as f:
        res = requests.post(
            f"https://graph-video.facebook.com/v21.0/{page_id}/videos",
            data={"access_token": token, "description": caption[:2000]},
            files={"source": (video_path.name, f, "video/mp4")},
            timeout=180,
        )
    res.raise_for_status()
    fb_id = res.json().get("id", "")
    print(f"[Facebook] Published video ID -> {fb_id}")
    return fb_id


def _upload_temp_release_asset(video_path: Path, day: int) -> tuple[str, str]:
    """Host MP4 briefly as a GitHub Release asset so Instagram Graph API can fetch it via HTTPS."""
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "itiswhatitis18/daily-science-bot").strip()
    if not gh_token:
        raise RuntimeError("Missing GITHUB_TOKEN for Instagram video staging.")

    headers = {
        "Authorization": f"Bearer {gh_token}",
        "Accept": "application/vnd.github+json",
    }
    tag = f"ig-stage-day{day}-{int(time.time())}"
    rel_res = requests.post(
        f"https://api.github.com/repos/{repo}/releases",
        headers=headers,
        json={"tag_name": tag, "name": tag, "prerelease": True},
        timeout=20,
    )
    rel_res.raise_for_status()
    rel = rel_res.json()
    release_id = str(rel["id"])

    with open(video_path, "rb") as f:
        up_res = requests.post(
            f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets",
            params={"name": video_path.name},
            headers={**headers, "Content-Type": "application/octet-stream"},
            data=f,
            timeout=180,
        )
    up_res.raise_for_status()
    download_url = up_res.json()["browser_download_url"]
    return release_id, download_url


def _cleanup_temp_release(release_id: str):
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "itiswhatitis18/daily-science-bot").strip()
    if not gh_token or not release_id:
        return
    try:
        requests.delete(
            f"https://api.github.com/repos/{repo}/releases/{release_id}",
            headers={"Authorization": f"Bearer {gh_token}", "Accept": "application/vnd.github+json"},
            timeout=15,
        )
    except Exception:
        pass


def publish_instagram(video_path: Path, caption: str, day: int) -> str:
    token = os.environ.get("META_ACCESS_TOKEN", "").strip()
    ig_user_id = os.environ.get("IG_USER_ID", "").strip()
    if not (token and ig_user_id):
        raise RuntimeError("Missing META_ACCESS_TOKEN or IG_USER_ID.")

    release_id = ""
    try:
        release_id, public_video_url = _upload_temp_release_asset(video_path, day)
        create_res = requests.post(
            f"https://graph.facebook.com/v21.0/{ig_user_id}/media",
            data={
                "media_type": "REELS",
                "video_url": public_video_url,
                "caption": caption[:2100],
                "share_to_feed": "true",
                "access_token": token,
            },
            timeout=30,
        )
        create_res.raise_for_status()
        creation_id = create_res.json()["id"]

        for _ in range(24):
            time.sleep(5)
            st_res = requests.get(
                f"https://graph.facebook.com/v21.0/{creation_id}",
                params={"fields": "status_code", "access_token": token},
                timeout=15,
            ).json()
            status = st_res.get("status_code")
            if status == "FINISHED":
                break
            if status == "ERROR":
                raise RuntimeError(f"Instagram container processing failed: {st_res}")

        pub_res = requests.post(
            f"https://graph.facebook.com/v21.0/{ig_user_id}/media_publish",
            data={"creation_id": creation_id, "access_token": token},
            timeout=30,
        )
        pub_res.raise_for_status()
        ig_media_id = pub_res.json().get("id", "")
        print(f"[Instagram] Published Reel ID -> {ig_media_id}")
        return ig_media_id
    finally:
        _cleanup_temp_release(release_id)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    args = parser.parse_args()

    meta_path = OUT_DIR / f"day{args.day}.json"
    video_path = OUT_DIR / f"day{args.day}.mp4"
    if not meta_path.exists() or not video_path.exists():
        raise FileNotFoundError(f"Missing day{args.day}.json or day{args.day}.mp4")

    data = json.load(open(meta_path, encoding="utf-8"))
    yt_title = (data.get("yt_title") or data.get("title") or f"Science Story #{args.day}").strip()
    yt_desc = (data.get("yt_description") or data.get("description") or "").strip()
    ig_cap = (data.get("ig_caption") or data.get("description") or "").strip()
    fb_cap = (data.get("fb_caption") or data.get("description") or "").strip()

    results = {}
    errors = []

    try:
        results["youtube"] = publish_youtube(video_path, yt_title, yt_desc)
    except Exception as e:
        errors.append(f"YouTube: {e}")

    try:
        results["facebook"] = publish_facebook(video_path, fb_cap)
    except Exception as e:
        errors.append(f"Facebook: {e}")

    try:
        results["instagram"] = publish_instagram(video_path, ig_cap, args.day)
    except Exception as e:
        errors.append(f"Instagram: {e}")

    if not results:
        msg = f"❌ Day {args.day} failed on all platforms:\n" + "\n".join(errors)
        send_telegram(msg)
        raise RuntimeError(msg)

    data["_published"] = True
    data["published_results"] = results
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    summary = [f"✅ Day {args.day} Published ({yt_title})"]
    if "youtube" in results:
        summary.append(f"• YouTube Shorts: {results['youtube']}")
    if "instagram" in results:
        summary.append(f"• Instagram Reel ID: {results['instagram']}")
    if "facebook" in results:
        summary.append(f"• Facebook Video ID: {results['facebook']}")
    if errors:
        summary.append("\n⚠️ Partial warnings:\n" + "\n".join(errors))

    send_telegram("\n".join(summary))


if __name__ == "__main__":
    main()

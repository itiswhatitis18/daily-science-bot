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


def _raise_with_body(res: requests.Response, label: str):
    if not res.ok:
        raise RuntimeError(f"{label} HTTP {res.status_code}: {res.text[:600]}")


def publish_youtube(video_path: Path, title: str, description: str) -> str:
    client_id = os.environ.get("YT_CLIENT_ID", "").strip()
    client_secret = os.environ.get("YT_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("YT_REFRESH_TOKEN", "").strip()
    privacy = (os.environ.get("YT_PRIVACY", "public") or "public").strip()

    if not (client_id and client_secret and refresh_token):
        raise RuntimeError("Missing YT_CLIENT_ID, YT_CLIENT_SECRET, or YT_REFRESH_TOKEN.")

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
    _raise_with_body(tok_res, "YouTube OAuth")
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
    _raise_with_body(init_res, "YouTube Init")
    upload_url = init_res.headers["Location"]

    with open(video_path, "rb") as f:
        up_res = requests.put(
            upload_url,
            headers={"Content-Type": "video/mp4"},
            data=f,
            timeout=180,
        )
    _raise_with_body(up_res, "YouTube Upload")
    vid_id = up_res.json()["id"]
    url = f"https://youtube.com/shorts/{vid_id}"
    print(f"[YouTube] Published -> {url}")
    return url


def publish_facebook(video_path: Path, caption: str) -> str:
    """Publish vertical video natively as a Facebook Page Reel via resumable binary upload."""
    token = os.environ.get("META_ACCESS_TOKEN", "").strip()
    page_id = os.environ.get("META_PAGE_ID", "").strip()
    if not (token and page_id):
        raise RuntimeError("Missing META_ACCESS_TOKEN or META_PAGE_ID.")

    # Step 1: Start Facebook Reels upload session
    start_res = requests.post(
        f"https://graph.facebook.com/v21.0/{page_id}/video_reels",
        data={"upload_phase": "start", "access_token": token},
        timeout=30,
    )
    if start_res.ok:
        start_data = start_res.json()
        video_id = start_data["video_id"]
        upload_url = start_data.get("upload_url", f"https://rupload.facebook.com/video-upload/v21.0/{video_id}")
        file_size = video_path.stat().st_size

        with open(video_path, "rb") as f:
            bin_res = requests.post(
                upload_url,
                headers={
                    "Authorization": f"OAuth {token}",
                    "offset": "0",
                    "file_size": str(file_size),
                    "Content-Type": "application/octet-stream",
                },
                data=f,
                timeout=180,
            )
        _raise_with_body(bin_res, "Facebook Reel Binary Upload")

        fin_res = requests.post(
            f"https://graph.facebook.com/v21.0/{page_id}/video_reels",
            data={
                "upload_phase": "finish",
                "video_id": video_id,
                "video_state": "PUBLISHED",
                "description": caption[:2000],
                "access_token": token,
            },
            timeout=30,
        )
        _raise_with_body(fin_res, "Facebook Reel Publish")
        print(f"[Facebook] Published Reel ID -> {video_id}")
        return str(video_id)

    # Fallback to standard Page videos endpoint if Reels endpoint isn't enabled on Page
    with open(video_path, "rb") as f:
        vid_res = requests.post(
            f"https://graph.facebook.com/v21.0/{page_id}/videos",
            data={"access_token": token, "description": caption[:2000]},
            files={"source": (video_path.name, f, "video/mp4")},
            timeout=180,
        )
    _raise_with_body(vid_res, f"Facebook Video (Reels start said: {start_res.text[:250]})")
    fb_id = vid_res.json().get("id", "")
    print(f"[Facebook] Published Video ID -> {fb_id}")
    return str(fb_id)


def publish_instagram(video_path: Path, caption: str) -> str:
    """Publish Instagram Reel using Meta's direct resumable binary upload (works with private repos)."""
    token = os.environ.get("META_ACCESS_TOKEN", "").strip()
    ig_user_id = os.environ.get("IG_USER_ID", "").strip()
    if not (token and ig_user_id):
        raise RuntimeError("Missing META_ACCESS_TOKEN or IG_USER_ID.")

    # Step 1: Initialize resumable REELS media container
    create_res = requests.post(
        f"https://graph.facebook.com/v21.0/{ig_user_id}/media",
        data={
            "media_type": "REELS",
            "upload_type": "resumable",
            "caption": caption[:2100],
            "share_to_feed": "true",
            "access_token": token,
        },
        timeout=30,
    )
    _raise_with_body(create_res, "Instagram Container Init")
    cdata = create_res.json()
    creation_id = cdata["id"]
    upload_uri = cdata.get("uri", f"https://rupload.facebook.com/ig-api-upload/v21.0/{creation_id}")

    # Step 2: Upload MP4 bytes directly to Meta rupload endpoint
    file_size = video_path.stat().st_size
    with open(video_path, "rb") as f:
        up_res = requests.post(
            upload_uri,
            headers={
                "Authorization": f"OAuth {token}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Type": "application/octet-stream",
            },
            data=f,
            timeout=180,
        )
    _raise_with_body(up_res, "Instagram Binary Upload")

    # Step 3: Poll processing status
    for _ in range(24):
        time.sleep(5)
        st_res = requests.get(
            f"https://graph.facebook.com/v21.0/{creation_id}",
            params={"fields": "status_code,status", "access_token": token},
            timeout=15,
        )
        _raise_with_body(st_res, "Instagram Status Poll")
        sdata = st_res.json()
        status = sdata.get("status_code")
        if status == "FINISHED":
            break
        if status == "ERROR":
            raise RuntimeError(f"Instagram container processing failed: {sdata}")

    # Step 4: Publish container
    pub_res = requests.post(
        f"https://graph.facebook.com/v21.0/{ig_user_id}/media_publish",
        data={"creation_id": creation_id, "access_token": token},
        timeout=30,
    )
    _raise_with_body(pub_res, "Instagram Media Publish")
    ig_media_id = pub_res.json().get("id", "")
    print(f"[Instagram] Published Reel ID -> {ig_media_id}")
    return str(ig_media_id)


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
        print(f"[YouTube ERROR] {e}")
        errors.append(f"YouTube: {e}")

    try:
        results["facebook"] = publish_facebook(video_path, fb_cap)
    except Exception as e:
        print(f"[Facebook ERROR] {e}")
        errors.append(f"Facebook: {e}")

    try:
        results["instagram"] = publish_instagram(video_path, ig_cap)
    except Exception as e:
        print(f"[Instagram ERROR] {e}")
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
        summary.append(f"• Facebook Reel ID: {results['facebook']}")
    if errors:
        summary.append("\n⚠️ Partial warnings:\n" + "\n".join(errors))

    send_telegram("\n".join(summary))


if __name__ == "__main__":
    main()

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
GRAPH_VERSION = "v21.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"


def _require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


def _refresh_youtube_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(f"YouTube OAuth HTTP {resp.status_code}: {resp.text}")
    token = resp.json().get("access_token")
    if not token:
        raise RuntimeError(f"YouTube OAuth response missing access_token: {resp.text}")
    return token


def _build_yt_description(data: dict) -> str:
    desc = (data.get("yt_description") or data.get("description") or "").strip()
    tags = data.get("yt_tags") or []
    hashtag_str = " ".join(
        "#" + re.sub(r"[^A-Za-z0-9_]", "", str(t).lstrip("#"))
        for t in tags
        if re.sub(r"[^A-Za-z0-9_]", "", str(t).lstrip("#"))
    )
    if hashtag_str and hashtag_str.lower() not in desc.lower():
        desc = f"{desc}\n\n{hashtag_str}".strip()
    return desc[:4900]


def publish_youtube(video_path: Path, data: dict) -> str:
    client_id = _require_env("YT_CLIENT_ID")
    client_secret = _require_env("YT_CLIENT_SECRET")
    refresh_token = _require_env("YT_REFRESH_TOKEN")
    privacy = (os.environ.get("YT_PRIVACY") or "public").strip().lower()
    if privacy not in {"public", "unlisted", "private"}:
        privacy = "public"

    access_token = _refresh_youtube_token(client_id, client_secret, refresh_token)
    title = (data.get("yt_title") or data.get("title") or data.get("topic") or "Science Short")[:100]
    description = _build_yt_description(data)
    raw_tags = data.get("yt_tags") or []
    clean_tags = [
        re.sub(r"[^A-Za-z0-9_ ]", "", str(t).lstrip("#")).strip()[:30]
        for t in raw_tags
        if re.sub(r"[^A-Za-z0-9_ ]", "", str(t).lstrip("#")).strip()
    ][:25]

    metadata = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": clean_tags,
            "categoryId": "28",  # Science & Technology
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }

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
        json=metadata,
        timeout=30,
    )
    if not init_resp.ok:
        raise RuntimeError(f"YouTube Upload Init HTTP {init_resp.status_code}: {init_resp.text}")

    upload_url = init_resp.headers.get("Location")
    if not upload_url:
        raise RuntimeError("YouTube resumable upload missing Location header.")

    with open(video_path, "rb") as vf:
        up_resp = requests.put(
            upload_url,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Length": str(file_size),
                "Content-Type": "video/mp4",
            },
            data=vf,
            timeout=240,
        )
    if not up_resp.ok:
        raise RuntimeError(f"YouTube Video Upload HTTP {up_resp.status_code}: {up_resp.text}")

    video_id = up_resp.json().get("id")
    if not video_id:
        raise RuntimeError(f"YouTube upload response missing video id: {up_resp.text}")
    return f"https://youtube.com/shorts/{video_id}"


def publish_facebook_reel(video_path: Path, data: dict) -> str:
    access_token = _require_env("META_ACCESS_TOKEN")
    page_id = _require_env("META_PAGE_ID")
    caption = (data.get("fb_caption") or data.get("description") or data.get("title") or "").strip()[:2200]

    file_size = video_path.stat().st_size
    init_resp = requests.post(
        f"{GRAPH_BASE}/{page_id}/video_reels",
        params={"access_token": access_token},
        json={"upload_phase": "start"},
        timeout=30,
    )
    if not init_resp.ok:
        raise RuntimeError(f"Facebook Video (Reels start) HTTP {init_resp.status_code}: {init_resp.text}")

    init_json = init_resp.json()
    video_id = init_json.get("video_id")
    upload_url = init_json.get("upload_url") or f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{video_id}"
    if not video_id:
        raise RuntimeError(f"Facebook Reels start missing video_id: {init_resp.text}")

    with open(video_path, "rb") as vf:
        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {access_token}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Type": "application/octet-stream",
            },
            data=vf,
            timeout=240,
        )
    if not up_resp.ok:
        raise RuntimeError(f"Facebook Reels Binary Upload HTTP {up_resp.status_code}: {up_resp.text}")

    fin_resp = requests.post(
        f"{GRAPH_BASE}/{page_id}/video_reels",
        params={"access_token": access_token},
        json={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": caption,
        },
        timeout=30,
    )
    if not fin_resp.ok:
        raise RuntimeError(f"Facebook Reels Finish HTTP {fin_resp.status_code}: {fin_resp.text}")

    return str(video_id)


def _prepare_ig_compatible_mp4(src_mp4: Path, dst_mp4: Path) -> Path:
    cmd = [
        "ffmpeg", "-y", "-i", str(src_mp4),
        "-vf", "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p",
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.0",
        "-preset", "fast", "-crf", "22", "-r", "30",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
        "-movflags", "+faststart",
        str(dst_mp4),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0 or not dst_mp4.exists() or dst_mp4.stat().st_size < 50_000:
        print(f"[Instagram Debug] FFmpeg normalize fallback ({res.stderr[-400:]})")
        return src_mp4
    return dst_mp4


def publish_instagram_reel(video_path: Path, data: dict) -> str:
    access_token = _require_env("META_ACCESS_TOKEN")
    ig_user_id = _require_env("IG_USER_ID")
    caption = (data.get("ig_caption") or data.get("description") or data.get("title") or "").strip()[:2200]

    acct_resp = requests.get(
        f"{GRAPH_BASE}/{ig_user_id}",
        params={"fields": "id,username", "access_token": access_token},
        timeout=20,
    )
    print(f"[Instagram Debug] Account check ({acct_resp.status_code}): {acct_resp.text[:300]}")

    ig_mp4 = _prepare_ig_compatible_mp4(video_path, Path("/tmp/ig_reel_upload.mp4"))
    video_bytes = ig_mp4.read_bytes()
    file_size = len(video_bytes)
    print(f"[Instagram Debug] Uploading {ig_mp4.name} ({file_size} bytes)")

    init_resp = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media",
        params={
            "media_type": "REELS",
            "upload_type": "resumable",
            "caption": caption,
            "share_to_feed": "true",
            "access_token": access_token,
        },
        timeout=30,
    )
    print(f"[Instagram Debug] Init ({init_resp.status_code}): {init_resp.text}")
    if not init_resp.ok:
        raise RuntimeError(f"Instagram Container Init HTTP {init_resp.status_code}: {init_resp.text}")

    init_json = init_resp.json()
    creation_id = init_json.get("id")
    upload_url = init_json.get("uri")
    if not creation_id or not upload_url:
        raise RuntimeError(f"Instagram container response missing id/uri: {init_resp.text}")

    up_resp = requests.post(
        upload_url,
        headers={
            "Authorization": f"OAuth {access_token}",
            "offset": "0",
            "file_size": str(file_size),
            "Content-Type": "application/octet-stream",
            "Content-Length": str(file_size),
        },
        data=video_bytes,
        timeout=240,
    )
    print(f"[Instagram Debug] Upload ({up_resp.status_code}): {up_resp.text}")
    if not up_resp.ok:
        raise RuntimeError(f"Instagram Binary Upload HTTP {up_resp.status_code}: {up_resp.text}")

    status_code = ""
    for _ in range(24):
        st_resp = requests.get(
            f"{GRAPH_BASE}/{creation_id}",
            params={"fields": "status_code,status", "access_token": access_token},
            timeout=20,
        )
        if st_resp.ok:
            st_json = st_resp.json()
            status_code = (st_json.get("status_code") or "").upper()
            if status_code == "FINISHED":
                break
            if status_code in {"ERROR", "EXPIRED"}:
                raise RuntimeError(f"Instagram Container Processing Failed: {st_json}")
        time.sleep(5)

    if status_code != "FINISHED":
        raise RuntimeError(f"Instagram Container timed out with status_code={status_code or 'UNKNOWN'}")

    pub_resp = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media_publish",
        params={"creation_id": creation_id, "access_token": access_token},
        timeout=30,
    )
    if not pub_resp.ok:
        raise RuntimeError(f"Instagram Media Publish HTTP {pub_resp.status_code}: {pub_resp.text}")

    return str(pub_resp.json().get("id") or creation_id)


def _notify_telegram(text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"},
            timeout=20,
        )
    except Exception as e:
        print(f"[TG] Notification warning: {e}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    args = parser.parse_args()

    meta_path = OUT_DIR / f"day{args.day}.json"
    video_path = OUT_DIR / f"day{args.day}.mp4"
    if not meta_path.exists():
        raise FileNotFoundError(f"Missing {meta_path}")
    if not video_path.exists():
        raise FileNotFoundError(f"Missing {video_path}")

    data = json.load(open(meta_path, encoding="utf-8"))
    title = data.get("yt_title") or data.get("title") or f"Day {args.day}"

    successes: list[str] = []
    errors: list[str] = []

    try:
        yt_url = publish_youtube(video_path, data)
        data["yt_url"] = yt_url
        successes.append(f"• YouTube Shorts: {yt_url}")
        print(f"[YouTube] Published -> {yt_url}")
    except Exception as e:
        err = f"YouTube: {e}"
        errors.append(err)
        print(f"[YouTube ERROR] {e}")

    try:
        fb_id = publish_facebook_reel(video_path, data)
        data["fb_reel_id"] = fb_id
        successes.append(f"• Facebook Reel ID: {fb_id}")
        print(f"[Facebook] Published -> {fb_id}")
    except Exception as e:
        err = f"Facebook: {e}"
        errors.append(err)
        print(f"[Facebook ERROR] {e}")

    try:
        ig_id = publish_instagram_reel(video_path, data)
        data["ig_media_id"] = ig_id
        successes.append(f"• Instagram Reel ID: {ig_id}")
        print(f"[Instagram] Published -> {ig_id}")
    except Exception as e:
        err = f"Instagram: {e}"
        errors.append(err)
        print(f"[Instagram ERROR] {e}")

    if successes:
        data["_published"] = True
        data["_published_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    if not successes:
        msg = f"❌ Day {args.day} failed on all platforms:\n" + "\n".join(errors)
        _notify_telegram(msg)
        raise RuntimeError(msg)

    report = f"✅ Day {args.day} Published ({title})\n" + "\n".join(successes)
    if errors:
        report += "\n\n⚠️ Partial warnings:\n" + "\n".join(errors)

    _notify_telegram(report)
    print(report)


if __name__ == "__main__":
    main()
a = json.load(open(meta_path, encoding="utf-8"))
    title = data.get("yt_title") or data.get("title") or f"Day {args.day}"

    successes: list[str] = []
    errors: list[str] = []

    try:
        yt_url = publish_youtube(video_path, data)
        data["yt_url"] = yt_url
        successes.append(f"• YouTube Shorts: {yt_url}")
        print(f"[YouTube] Published -> {yt_url}")
    except Exception as e:
        err = f"YouTube: {e}"
        errors.append(err)
        print(f"[YouTube ERROR] {e}")

    try:
        fb_id = publish_facebook_reel(video_path, data)
        data["fb_reel_id"] = fb_id
        successes.append(f"• Facebook Reel ID: {fb_id}")
        print(f"[Facebook] Published -> {fb_id}")
    except Exception as e:
        err = f"Facebook: {e}"
        errors.append(err)
        print(f"[Facebook ERROR] {e}")

    try:
        ig_id = publish_instagram_reel(video_path, data)
        data["ig_media_id"] = ig_id
        successes.append(f"• Instagram Reel ID: {ig_id}")
        print(f"[Instagram] Published -> {ig_id}")
    except Exception as e:
        err = f"Instagram: {e}"
        errors.append(err)
        print(f"[Instagram ERROR] {e}")

    if successes:
        data["_published"] = True
        data["_published_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    if not successes:
        msg = f"❌ Day {args.day} failed on all platforms:\n" + "\n".join(errors)
        _notify_telegram(msg)
        raise RuntimeError(msg)

    report = f"✅ Day {args.day} Published ({title})\n" + "\n".join(successes)
    if errors:
        report += "\n\n⚠️ Partial warnings:\n" + "\n".join(errors)

    _notify_telegram(report)
    print(report)


if __name__ == "__main__":
    main()

import argparse
import json
import os
import re
import subprocess
import sys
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
        raise RuntimeError(f"Missing env var: {name}")
    return val


def _refresh_yt_token(cid: str, csec: str, rtok: str) -> str:
    resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": cid,
            "client_secret": csec,
            "refresh_token": rtok,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(f"YT OAuth HTTP {resp.status_code}: {resp.text}")
    token = resp.json().get("access_token")
    if not token:
        raise RuntimeError(f"YT OAuth missing token: {resp.text}")
    return token


def _resolve_fb_page_token(user_token: str, page_id: str) -> str:
    try:
        resp = requests.get(
            f"{GRAPH_BASE}/{page_id}",
            params={"fields": "access_token", "access_token": user_token},
            timeout=20,
        )
        if resp.ok:
            pt = (resp.json().get("access_token") or "").strip()
            if pt:
                return pt
    except Exception as exc:
        print(f"[FB] Page token warning: {exc}")
    return user_token


def _ensure_video_rendered(
    meta_path: Path, video_path: Path, day: int, lang: str
) -> None:
    if video_path.exists() and video_path.stat().st_size > 50_000:
        return

    pre = json.loads(meta_path.read_text(encoding="utf-8"))
    keys = (
        "yt_video_id",
        "yt_url",
        "fb_reel_id",
        "ig_media_id",
        "_published_at",
    )
    saved = {k: pre[k] for k in keys if pre.get(k)}

    cmd = [sys.executable, str(ROOT / "make_video.py"), "--day", str(day)]
    if lang:
        cmd.extend(["--lang", lang])

    print(f"[Render] Building {video_path.name} -> {' '.join(cmd)}")
    subprocess.run(cmd, check=True)

    if saved and meta_path.exists():
        post = json.loads(meta_path.read_text(encoding="utf-8"))
        dirty = False
        for k, v in saved.items():
            if not post.get(k):
                post[k] = v
                dirty = True
        if dirty:
            meta_path.write_text(
                json.dumps(post, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

    if not video_path.exists():
        raise FileNotFoundError(f"Missing video after render: {video_path}")


def _build_yt_description(data: dict) -> str:
    raw = data.get("yt_description") or data.get("description") or ""
    desc = raw.strip()
    clean_tags = []
    for t in data.get("yt_tags") or []:
        tag = re.sub(r"[^A-Za-z0-9_]", "", str(t).lstrip("#"))
        if tag:
            clean_tags.append("#" + tag)
    hashtags = " ".join(clean_tags)
    if hashtags and hashtags.lower() not in desc.lower():
        desc = f"{desc}\n\n{hashtags}".strip()
    return desc[:4900]


def publish_youtube(video_path: Path, data: dict) -> tuple[str, str]:
    cid = _require_env("YT_CLIENT_ID")
    csec = _require_env("YT_CLIENT_SECRET")
    rtok = _require_env("YT_REFRESH_TOKEN")
    privacy = (os.environ.get("YT_PRIVACY") or "public").strip().lower()
    if privacy not in {"public", "unlisted", "private"}:
        privacy = "public"

    token = _refresh_yt_token(cid, csec, rtok)
    raw_t = data.get("yt_title") or data.get("title") or data.get("topic")
    title = (raw_t or "Science Short")[:100]
    description = _build_yt_description(data)
    tags = []
    for t in data.get("yt_tags") or []:
        clean = re.sub(r"[^A-Za-z0-9_ ]", "", str(t).lstrip("#")).strip()[:30]
        if clean:
            tags.append(clean)

    payload = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags[:25],
            "categoryId": "28",
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }

    size = video_path.stat().st_size
    init_resp = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos",
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(size),
            "X-Upload-Content-Type": "video/mp4",
        },
        json=payload,
        timeout=30,
    )
    if not init_resp.ok:
        raise RuntimeError(f"YT Init {init_resp.status_code}: {init_resp.text}")

    upload_url = init_resp.headers.get("Location")
    if not upload_url:
        raise RuntimeError("YT upload missing Location header.")

    with video_path.open("rb") as vf:
        up_resp = requests.put(
            upload_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Length": str(size),
                "Content-Type": "video/mp4",
            },
            data=vf,
            timeout=240,
        )
    if not up_resp.ok:
        raise RuntimeError(f"YT Upload {up_resp.status_code}: {up_resp.text}")

    vid = up_resp.json().get("id")
    if not vid:
        raise RuntimeError(f"YT response missing id: {up_resp.text}")
    return str(vid), f"https://youtube.com/shorts/{vid}"


def publish_facebook_reel(video_path: Path, data: dict) -> str:
    raw_token = _require_env("META_ACCESS_TOKEN")
    page_id = _require_env("META_PAGE_ID")
    page_token = _resolve_fb_page_token(raw_token, page_id)
    raw_cap = (
        data.get("fb_caption")
        or data.get("description")
        or data.get("title")
    )
    caption = (raw_cap or "").strip()[:2200]

    size = video_path.stat().st_size
    init_resp = requests.post(
        f"{GRAPH_BASE}/{page_id}/video_reels",
        params={"access_token": page_token},
        json={"upload_phase": "start"},
        timeout=30,
    )
    if not init_resp.ok:
        raise RuntimeError(
            f"FB Start {init_resp.status_code}: {init_resp.text}"
        )

    init_data = init_resp.json()
    vid = init_data.get("video_id")
    default_url = (
        f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{vid}"
    )
    upload_url = init_data.get("upload_url") or default_url
    if not vid:
        raise RuntimeError(f"FB start missing video_id: {init_resp.text}")

    with video_path.open("rb") as vf:
        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {page_token}",
                "offset": "0",
                "file_size": str(size),
                "Content-Type": "application/octet-stream",
            },
            data=vf,
            timeout=240,
        )
    if not up_resp.ok:
        raise RuntimeError(
            f"FB Upload {up_resp.status_code}: {up_resp.text}"
        )

    fin_resp = requests.post(
        f"{GRAPH_BASE}/{page_id}/video_reels",
        params={"access_token": page_token},
        json={
            "upload_phase": "finish",
            "video_id": vid,
            "video_state": "PUBLISHED",
            "description": caption,
        },
        timeout=30,
    )
    if not fin_resp.ok:
        raise RuntimeError(
            f"FB Finish {fin_resp.status_code}: {fin_resp.text}"
        )

    return str(vid)


def _prepare_ig_mp4(src_mp4: Path, dst_mp4: Path) -> Path:
    vf = (
        "scale=1080:1920:force_original_aspect_ratio=decrease,"
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src_mp4),
        "-t",
        "89.5",
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-profile:v",
        "high",
        "-level",
        "4.0",
        "-g",
        "60",
        "-keyint_min",
        "60",
        "-sc_threshold",
        "0",
        "-b:v",
        "3500k",
        "-maxrate",
        "4000k",
        "-bufsize",
        "8000k",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-b:a",
        "128k",
        "-shortest",
        "-movflags",
        "+faststart",
        str(dst_mp4),
    ]
    res = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    if (
        res.returncode != 0
        or not dst_mp4.exists()
        or dst_mp4.stat().st_size < 50_000
    ):
        print(f"[IG] FFmpeg fallback: {res.stderr[-250:]}")
        return src_mp4
    return dst_mp4


def publish_instagram_reel(video_path: Path, data: dict) -> str:
    token = _require_env("META_ACCESS_TOKEN")
    ig_id = _require_env("IG_USER_ID")
    raw_cap = (
        data.get("ig_caption")
        or data.get("description")
        or data.get("title")
    )
    caption = (raw_cap or "").strip()[:2200]

    acct = requests.get(
        f"{GRAPH_BASE}/{ig_id}",
        params={"fields": "id,username", "access_token": token},
        timeout=20,
    )
    if not acct.ok:
        raise RuntimeError(f"IG Account {acct.status_code}: {acct.text}")

    tmp_mp4 = Path(f"/tmp/ig_{video_path.stem}.mp4")
    ig_mp4 = _prepare_ig_mp4(video_path, tmp_mp4)
    video_bytes = ig_mp4.read_bytes()
    size = len(video_bytes)

    creation_id = ""
    last_err = ""
    for attempt in range(1, 4):
        init_resp = requests.post(
            f"{GRAPH_BASE}/{ig_id}/media",
            params={
                "media_type": "REELS",
                "upload_type": "resumable",
                "caption": caption,
                "share_to_feed": "true",
                "access_token": token,
            },
            timeout=30,
        )
        if not init_resp.ok:
            raise RuntimeError(
                f"IG Init {init_resp.status_code}: {init_resp.text}"
            )

        init_data = init_resp.json()
        creation_id = str(init_data.get("id") or "")
        upload_url = init_data.get("uri")
        if not creation_id or not upload_url:
            raise RuntimeError(f"IG init missing id/uri: {init_resp.text}")

        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {token}",
                "offset": "0",
                "file_size": str(size),
                "Content-Type": "application/octet-stream",
            },
            data=video_bytes,
            timeout=240,
        )
        if up_resp.ok:
            last_err = ""
            break

        last_err = (
            f"Instagram Binary Upload HTTP {up_resp.status_code}: "
            f"{up_resp.text}"
        )
        if attempt < 3:
            time.sleep(5 * attempt)

    if last_err:
        raise RuntimeError(last_err)

    status = ""
    for _ in range(30):
        st_resp = requests.get(
            f"{GRAPH_BASE}/{creation_id}",
            params={"fields": "status_code,status", "access_token": token},
            timeout=20,
        )
        if st_resp.ok:
            st_data = st_resp.json()
            status = (st_data.get("status_code") or "").upper()
            if status == "FINISHED":
                break
            if status in {"ERROR", "EXPIRED"}:
                raise RuntimeError(f"IG Processing Failed: {st_data}")
        time.sleep(5)

    if status != "FINISHED":
        raise RuntimeError(f"IG timeout status={status or 'UNKNOWN'}")

    pub_resp = requests.post(
        f"{GRAPH_BASE}/{ig_id}/media_publish",
        params={"creation_id": creation_id, "access_token": token},
        timeout=30,
    )
    if not pub_resp.ok:
        raise RuntimeError(
            f"IG Publish {pub_resp.status_code}: {pub_resp.text}"
        )

    return str(pub_resp.json().get("id") or creation_id)


def _notify_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": "true",
            },
            timeout=20,
        )
    except Exception as exc:
        print(f"[TG] Warning: {exc}")


def _publish_target(
    meta_path: Path,
    video_path: Path,
    label: str,
    day: int,
    lang: str,
    force: bool = False,
) -> None:
    _ensure_video_rendered(meta_path, video_path, day, lang)

    data = json.loads(meta_path.read_text(encoding="utf-8"))
    title = data.get("yt_title") or data.get("title") or label

    done: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    def _save() -> None:
        meta_path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    if data.get("yt_video_id") and not force:
        yt_url = (
            data.get("yt_url")
            or f"https://youtube.com/shorts/{data['yt_video_id']}"
        )
        skipped.append(f"• YouTube Shorts (already live): {yt_url}")
    else:
        try:
            yt_id, yt_url = publish_youtube(video_path, data)
            data["yt_video_id"] = yt_id
            data["yt_url"] = yt_url
            _save()
            done.append(f"• YouTube Shorts: {yt_url}")
        except Exception as exc:
            errors.append(f"YouTube: {exc}")

    if data.get("fb_reel_id") and not force:
        skipped.append(f"• Facebook Reel (already live): {data['fb_reel_id']}")
    else:
        try:
            fb_id = publish_facebook_reel(video_path, data)
            data["fb_reel_id"] = fb_id
            _save()
            done.append(f"• Facebook Reel ID: {fb_id}")
        except Exception as exc:
            errors.append(f"Facebook: {exc}")

    if data.get("ig_media_id") and not force:
        skipped.append(f"• Instagram Reel (already live): {data['ig_media_id']}")
    else:
        try:
            ig_id = publish_instagram_reel(video_path, data)
            data["ig_media_id"] = ig_id
            _save()
            done.append(f"• Instagram Reel ID: {ig_id}")
        except Exception as exc:
            errors.append(f"Instagram: {exc}")

    if done or skipped:
        data["_published"] = True
        if not data.get("_published_at"):
            data["_published_at"] = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
            )
        _save()

    if not done and not skipped:
        msg = f"❌ {label} failed on all platforms:\n" + "\n".join(errors)
        _notify_telegram(msg)
        raise RuntimeError(msg)

    lines = [f"✅ {label} Published ({title})"]
    lines.extend(done)
    lines.extend(skipped)
    if errors:
        lines.append("\n⚠️ Partial warnings:")
        lines.extend(errors)

    report = "\n".join(lines)
    _notify_telegram(report)
    print(report)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    parser.add_argument("--lang", type=str, default="")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    targets: list[tuple[Path, Path, str, str]] = []
    if args.lang:
        lang = args.lang.strip().lower()
        targets.append((
            OUT_DIR / f"day{args.day}_{lang}.json",
            OUT_DIR / f"day{args.day}_{lang}.mp4",
            f"Day {args.day} [{lang.upper()}]",
            lang,
        ))
    else:
        variants = sorted(OUT_DIR.glob(f"day{args.day}_*.json"))
        if variants:
            for mp in variants:
                lang = mp.stem.split("_", 1)[1]
                targets.append((
                    mp,
                    OUT_DIR / f"{mp.stem}.mp4",
                    f"Day {args.day} [{lang.upper()}]",
                    lang,
                ))
        else:
            targets.append((
                OUT_DIR / f"day{args.day}.json",
                OUT_DIR / f"day{args.day}.mp4",
                f"Day {args.day}",
                "",
            ))

    for idx, (meta_path, video_path, label, lang) in enumerate(targets):
        if not meta_path.exists():
            raise FileNotFoundError(f"Missing {meta_path}")
        if idx > 0:
            time.sleep(5)
        _publish_target(
            meta_path, video_path, label, args.day, lang, force=args.force
        )


if __name__ == "__main__":
    main()
PH_BASE}/{ig_user_id}",
        params={"fields": "id,username", "access_token": access_token},
        timeout=20,
    )
    print(f"[IG Debug] Account ({acct_resp.status_code}): {acct_resp.text[:200]}")
    if not acct_resp.ok:
        raise RuntimeError(
            f"IG Account HTTP {acct_resp.status_code}: {acct_resp.text}"
        )

    tmp_path = Path(f"/tmp/ig_reel_{video_path.stem}.mp4")
    ig_mp4 = _prepare_ig_compatible_mp4(video_path, tmp_path)
    video_bytes = ig_mp4.read_bytes()
    file_size = len(video_bytes)
    print(f"[IG Debug] File {ig_mp4.name} size={file_size}")

    creation_id = ""
    last_err = ""
    for attempt in range(1, 4):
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
        print(
            f"[IG Debug] Init {attempt} ({init_resp.status_code}): "
            f"{init_resp.text[:250]}"
        )
        if not init_resp.ok:
            raise RuntimeError(
                f"IG Init HTTP {init_resp.status_code}: {init_resp.text}"
            )

        init_json = init_resp.json()
        creation_id = str(init_json.get("id") or "")
        upload_url = init_json.get("uri")
        if not creation_id or not upload_url:
            raise RuntimeError(
                f"IG init missing id/uri: {init_resp.text}"
            )

        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {access_token}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Type": "application/octet-stream",
            },
            data=video_bytes,
            timeout=240,
        )
        print(
            f"[IG Debug] Upload {attempt} ({up_resp.status_code}): "
            f"{up_resp.text[:250]}"
        )
        if up_resp.ok:
            last_err = ""
            break

        last_err = (
            f"Instagram Binary Upload HTTP {up_resp.status_code}: "
            f"{up_resp.text}"
        )
        if attempt < 3:
            time.sleep(5 * attempt)

    if last_err:
        raise RuntimeError(last_err)

    status_code = ""
    for _ in range(30):
        st_resp = requests.get(
            f"{GRAPH_BASE}/{creation_id}",
            params={
                "fields": "status_code,status",
                "access_token": access_token,
            },
            timeout=20,
        )
        if st_resp.ok:
            st_json = st_resp.json()
            status_code = (st_json.get("status_code") or "").upper()
            if status_code == "FINISHED":
                break
            if status_code in {"ERROR", "EXPIRED"}:
                raise RuntimeError(f"IG Processing Failed: {st_json}")
        time.sleep(5)

    if status_code != "FINISHED":
        raise RuntimeError(
            f"IG timed out with status={status_code or 'UNKNOWN'}"
        )

    pub_resp = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media_publish",
        params={"creation_id": creation_id, "access_token": access_token},
        timeout=30,
    )
    if not pub_resp.ok:
        raise RuntimeError(
            f"IG Publish HTTP {pub_resp.status_code}: {pub_resp.text}"
        )

    return str(pub_resp.json().get("id") or creation_id)


def _notify_telegram(text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": "true",
            },
            timeout=20,
        )
    except Exception as e:
        print(f"[TG] Notification warning: {e}")


def _publish_single_target(
    meta_path: Path,
    video_path: Path,
    label: str,
    day: int,
    lang: str,
    force: bool = False,
):
    _ensure_video_rendered(meta_path, video_path, day, lang)

    data = json.load(open(meta_path, encoding="utf-8"))
    title = data.get("yt_title") or data.get("title") or label

    successes: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    def _save():
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    if data.get("yt_video_id") and not force:
        yt_url = (
            data.get("yt_url")
            or f"https://youtube.com/shorts/{data['yt_video_id']}"
        )
        skipped.append(f"• YouTube Shorts (already live): {yt_url}")
    else:
        try:
            yt_id, yt_url = publish_youtube(video_path, data)
            data["yt_video_id"] = yt_id
            data["yt_url"] = yt_url
            _save()
            successes.append(f"• YouTube Shorts: {yt_url}")
        except Exception as e:
            errors.append(f"YouTube: {e}")

    if data.get("fb_reel_id") and not force:
        skipped.append(f"• Facebook Reel (already live): {data['fb_reel_id']}")
    else:
        try:
            fb_id = publish_facebook_reel(video_path, data)
            data["fb_reel_id"] = fb_id
            _save()
            successes.append(f"• Facebook Reel ID: {fb_id}")
        except Exception as e:
            errors.append(f"Facebook: {e}")

    if data.get("ig_media_id") and not force:
        skipped.append(f"• Instagram Reel (already live): {data['ig_media_id']}")
    else:
        try:
            ig_id = publish_instagram_reel(video_path, data)
            data["ig_media_id"] = ig_id
            _save()
            successes.append(f"• Instagram Reel ID: {ig_id}")
        except Exception as e:
            errors.append(f"Instagram: {e}")

    if successes or skipped:
        data["_published"] = True
        if not data.get("_published_at"):
            data["_published_at"] = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
            )
        _save()

    if not successes and not skipped:
        msg = f"❌ {label} failed on all platforms:\n" + "\n".join(errors)
        _notify_telegram(msg)
        raise RuntimeError(msg)

    lines = [f"✅ {label} Published ({title})"]
    if successes:
        lines.extend(successes)
    if skipped:
        lines.extend(skipped)
    if errors:
        lines.append("\n⚠️ Partial warnings:")
        lines.extend(errors)

    report = "\n".join(lines)
    _notify_telegram(report)
    print(report)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    parser.add_argument("--lang", type=str, default="")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    targets: list[tuple[Path, Path, str, str]] = []
    if args.lang:
        lang = args.lang.strip().lower()
        targets.append((
            OUT_DIR / f"day{args.day}_{lang}.json",
            OUT_DIR / f"day{args.day}_{lang}.mp4",
            f"Day {args.day} [{lang.upper()}]",
            lang,
        ))
    else:
        variant_jsons = sorted(OUT_DIR.glob(f"day{args.day}_*.json"))
        if variant_jsons:
            for mp in variant_jsons:
                lang = mp.stem.split("_", 1)[1]
                targets.append((
                    mp,
                    OUT_DIR / f"{mp.stem}.mp4",
                    f"Day {args.day} [{lang.upper()}]",
                    lang,
                ))
        else:
            targets.append((
                OUT_DIR / f"day{args.day}.json",
                OUT_DIR / f"day{args.day}.mp4",
                f"Day {args.day}",
                "",
            ))

    for idx, (meta_path, video_path, label, lang) in enumerate(targets):
        if not meta_path.exists():
            raise FileNotFoundError(f"Missing {meta_path}")
        if idx > 0:
            time.sleep(5)
        _publish_single_target(
            meta_path, video_path, label, args.day, lang, force=args.force
        )


if __name__ == "__main__":
    main()
      raise RuntimeError(f"Instagram Account HTTP {acct_resp.status_code}: {acct_resp.text}")

    tmp_path = Path(f"/tmp/ig_reel_{video_path.stem}.mp4")
    ig_mp4 = _prepare_ig_compatible_mp4(video_path, tmp_path)
    video_bytes = ig_mp4.read_bytes()
    file_size = len(video_bytes)
    print(f"[Instagram Debug] File {ig_mp4.name} size={file_size}")

    creation_id = ""
    last_upload_err = ""
    for attempt in range(1, 4):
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
        print(f"[Instagram Debug] Init {attempt} ({init_resp.status_code}): {init_resp.text[:250]}")
        if not init_resp.ok:
            raise RuntimeError(f"Instagram Init HTTP {init_resp.status_code}: {init_resp.text}")

        init_json = init_resp.json()
        creation_id = str(init_json.get("id") or "")
        upload_url = init_json.get("uri")
        if not creation_id or not upload_url:
            raise RuntimeError(f"Instagram init missing id/uri: {init_resp.text}")

        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {access_token}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Type": "application/octet-stream",
            },
            data=video_bytes,
            timeout=240,
        )
        print(f"[Instagram Debug] Upload {attempt} ({up_resp.status_code}): {up_resp.text[:250]}")
        if up_resp.ok:
            last_upload_err = ""
            break

        last_upload_err = f"Instagram Binary Upload HTTP {up_resp.status_code}: {up_resp.text}"
        if attempt < 3:
            time.sleep(5 * attempt)

    if last_upload_err:
        raise RuntimeError(last_upload_err)

    status_code = ""
    for _ in range(30):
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
                raise RuntimeError(f"Instagram Processing Failed: {st_json}")
        time.sleep(5)

    if status_code != "FINISHED":
        raise RuntimeError(f"Instagram timed out with status={status_code or 'UNKNOWN'}")

    pub_resp = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media_publish",
        params={"creation_id": creation_id, "access_token": access_token},
        timeout=30,
    )
    if not pub_resp.ok:
        raise RuntimeError(f"Instagram Publish HTTP {pub_resp.status_code}: {pub_resp.text}")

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


def _publish_single_target(
    meta_path: Path,
    video_path: Path,
    label: str,
    day: int,
    lang: str,
    force: bool = False,
):
    _ensure_video_rendered(meta_path, video_path, day, lang)

    data = json.load(open(meta_path, encoding="utf-8"))
    title = data.get("yt_title") or data.get("title") or label

    successes: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    def _save():
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    if data.get("yt_video_id") and not force:
        yt_url = data.get("yt_url") or f"https://youtube.com/shorts/{data['yt_video_id']}"
        skipped.append(f"• YouTube Shorts (already live): {yt_url}")
    else:
        try:
            yt_id, yt_url = publish_youtube(video_path, data)
            data["yt_video_id"] = yt_id
            data["yt_url"] = yt_url
            _save()
            successes.append(f"• YouTube Shorts: {yt_url}")
        except Exception as e:
            errors.append(f"YouTube: {e}")

    if data.get("fb_reel_id") and not force:
        skipped.append(f"• Facebook Reel (already live): {data['fb_reel_id']}")
    else:
        try:
            fb_id = publish_facebook_reel(video_path, data)
            data["fb_reel_id"] = fb_id
            _save()
            successes.append(f"• Facebook Reel ID: {fb_id}")
        except Exception as e:
            errors.append(f"Facebook: {e}")

    if data.get("ig_media_id") and not force:
        skipped.append(f"• Instagram Reel (already live): {data['ig_media_id']}")
    else:
        try:
            ig_id = publish_instagram_reel(video_path, data)
            data["ig_media_id"] = ig_id
            _save()
            successes.append(f"• Instagram Reel ID: {ig_id}")
        except Exception as e:
            errors.append(f"Instagram: {e}")

    if successes or skipped:
        data["_published"] = True
        if not data.get("_published_at"):
            data["_published_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _save()

    if not successes and not skipped:
        msg = f"❌ {label} failed on all platforms:\n" + "\n".join(errors)
        _notify_telegram(msg)
        raise RuntimeError(msg)

    lines = [f"✅ {label} Published ({title})"]
    if successes:
        lines.extend(successes)
    if skipped:
        lines.extend(skipped)
    if errors:
        lines.append("\n⚠️ Partial warnings:")
        lines.extend(errors)

    report = "\n".join(lines)
    _notify_telegram(report)
    print(report)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    parser.add_argument("--lang", type=str, default="")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    targets: list[tuple[Path, Path, str, str]] = []
    if args.lang:
        lang = args.lang.strip().lower()
        targets.append((
            OUT_DIR / f"day{args.day}_{lang}.json",
            OUT_DIR / f"day{args.day}_{lang}.mp4",
            f"Day {args.day} [{lang.upper()}]",
            lang,
        ))
    else:
        variant_jsons = sorted(OUT_DIR.glob(f"day{args.day}_*.json"))
        if variant_jsons:
            for mp in variant_jsons:
                lang = mp.stem.split("_", 1)[1]
                targets.append((
                    mp,
                    OUT_DIR / f"{mp.stem}.mp4",
                    f"Day {args.day} [{lang.upper()}]",
                    lang,
                ))
        else:
            targets.append((
                OUT_DIR / f"day{args.day}.json",
                OUT_DIR / f"day{args.day}.mp4",
                f"Day {args.day}",
                "",
            ))

    for idx, (meta_path, video_path, label, lang) in enumerate(targets):
        if not meta_path.exists():
            raise FileNotFoundError(f"Missing {meta_path}")
        if idx > 0:
            time.sleep(5)
        _publish_single_target(
            meta_path, video_path, label, args.day, lang, force=args.force
        )


if __name__ == "__main__":
    main()
,username", "access_token": access_token},
        timeout=20,
    )
    print(f"[Instagram Debug] Account check ({acct_resp.status_code}): {acct_resp.text[:300]}")
    if not acct_resp.ok:
        raise RuntimeError(f"Instagram Account Check HTTP {acct_resp.status_code}: {acct_resp.text}")

    ig_mp4 = _prepare_ig_compatible_mp4(video_path, Path(f"/tmp/ig_reel_{video_path.stem}.mp4"))
    video_bytes = ig_mp4.read_bytes()
    file_size = len(video_bytes)
    print(f"[Instagram Debug] Uploading {ig_mp4.name} ({file_size} bytes)")

    creation_id = ""
    last_upload_err = ""
    for attempt in range(1, 4):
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
        print(f"[Instagram Debug] Init attempt {attempt} ({init_resp.status_code}): {init_resp.text}")
        if not init_resp.ok:
            raise RuntimeError(f"Instagram Container Init HTTP {init_resp.status_code}: {init_resp.text}")

        init_json = init_resp.json()
        creation_id = str(init_json.get("id") or "")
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
            },
            data=video_bytes,
            timeout=240,
        )
        print(f"[Instagram Debug] Upload attempt {attempt} ({up_resp.status_code}): {up_resp.text}")
        if up_resp.ok:
            last_upload_err = ""
            break

        last_upload_err = f"Instagram Binary Upload HTTP {up_resp.status_code}: {up_resp.text}"
        if attempt < 3:
            time.sleep(5 * attempt)

    if last_upload_err:
        raise RuntimeError(last_upload_err)

    status_code = ""
    for _ in range(30):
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


def _publish_single_target(meta_path: Path, video_path: Path, label: str, day: int, lang: str, force: bool = False):
    _ensure_video_rendered(meta_path, video_path, day, lang)

    data = json.load(open(meta_path, encoding="utf-8"))
    title = data.get("yt_title") or data.get("title") or label

    successes: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    def _save():
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    # 1. YouTube Shorts (skip if already uploaded unless --force)
    if data.get("yt_video_id") and not force:
        yt_url = data.get("yt_url") or f"https://youtube.com/shorts/{data['yt_video_id']}"
        skipped.append(f"• YouTube Shorts (already live): {yt_url}")
        print(f"[YouTube] Skipped (already published) -> {yt_url}")
    else:
        try:
            yt_id, yt_url = publish_youtube(video_path, data)
            data["yt_video_id"] = yt_id
            data["yt_url"] = yt_url
            _save()
            successes.append(f"• YouTube Shorts: {yt_url}")
            print(f"[YouTube] Published -> {yt_url}")
        except Exception as e:
            errors.append(f"YouTube: {e}")
            print(f"[YouTube ERROR] {e}")

    # 2. Facebook Reels (skip if already uploaded unless --force)
    if data.get("fb_reel_id") and not force:
        skipped.append(f"• Facebook Reel (already live): {data['fb_reel_id']}")
        print(f"[Facebook] Skipped (already published) -> {data['fb_reel_id']}")
    else:
        try:
            fb_id = publish_facebook_reel(video_path, data)
            data["fb_reel_id"] = fb_id
            _save()
            successes.append(f"• Facebook Reel ID: {fb_id}")
            print(f"[Facebook] Published -> {fb_id}")
        except Exception as e:
            errors.append(f"Facebook: {e}")
            print(f"[Facebook ERROR] {e}")

    # 3. Instagram Reels (skip if already uploaded unless --force)
    if data.get("ig_media_id") and not force:
        skipped.append(f"• Instagram Reel (already live): {data['ig_media_id']}")
        print(f"[Instagram] Skipped (already published) -> {data['ig_media_id']}")
    else:
        try:
            ig_id = publish_instagram_reel(video_path, data)
            data["ig_media_id"] = ig_id
            _save()
            successes.append(f"• Instagram Reel ID: {ig_id}")
            print(f"[Instagram] Published -> {ig_id}")
        except Exception as e:
            errors.append(f"Instagram: {e}")
            print(f"[Instagram ERROR] {e}")

    if successes or skipped:
        data["_published"] = True
        if not data.get("_published_at"):
            data["_published_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _save()

    if not successes and not skipped:
        msg = f"❌ {label} failed on all platforms:\n" + "\n".join(errors)
        _notify_telegram(msg)
        raise RuntimeError(msg)

    lines = [f"✅ {label} Published ({title})"]
    if successes:
        lines.extend(successes)
    if skipped:
        lines.extend(skipped)
    if errors:
        lines.append("\n⚠️ Partial warnings:")
        lines.extend(errors)

    report = "\n".join(lines)
    _notify_telegram(report)
    print(report)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    parser.add_argument("--lang", type=str, default="")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    targets: list[tuple[Path, Path, str, str]] = []
    if args.lang:
        lang = args.lang.strip().lower()
        targets.append((
            OUT_DIR / f"day{args.day}_{lang}.json",
            OUT_DIR / f"day{args.day}_{lang}.mp4",
            f"Day {args.day} [{lang.upper()}]",
            lang,
        ))
    else:
        variant_jsons = sorted(OUT_DIR.glob(f"day{args.day}_*.json"))
        if variant_jsons:
            for mp in variant_jsons:
                lang = mp.stem.split("_", 1)[1]
                targets.append((
                    mp,
                    OUT_DIR / f"{mp.stem}.mp4",
                    f"Day {args.day} [{lang.upper()}]",
                    lang,
                ))
        else:
            targets.append((
                OUT_DIR / f"day{args.day}.json",
                OUT_DIR / f"day{args.day}.mp4",
                f"Day {args.day}",
                "",
            ))

    for idx, (meta_path, video_path, label, lang) in enumerate(targets):
        if not meta_path.exists():
            raise FileNotFoundError(f"Missing {meta_path}")
        if idx > 0:
            time.sleep(5)
        _publish_single_target(meta_path, video_path, label, args.day, lang, force=args.force)


if __name__ == "__main__":
    main()
{file_size} bytes)")

    creation_id = ""
    last_upload_err = ""
    for attempt in range(1, 4):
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
        print(f"[Instagram Debug] Init attempt {attempt} ({init_resp.status_code}): {init_resp.text}")
        if not init_resp.ok:
            raise RuntimeError(f"Instagram Container Init HTTP {init_resp.status_code}: {init_resp.text}")

        init_json = init_resp.json()
        creation_id = str(init_json.get("id") or "")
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
            },
            data=video_bytes,
            timeout=240,
        )
        print(f"[Instagram Debug] Upload attempt {attempt} ({up_resp.status_code}): {up_resp.text}")
        if up_resp.ok:
            last_upload_err = ""
            break

        last_upload_err = f"Instagram Binary Upload HTTP {up_resp.status_code}: {up_resp.text}"
        if attempt < 3:
            time.sleep(4 * attempt)

    if last_upload_err:
        raise RuntimeError(last_upload_err)

    status_code = ""
    for _ in range(30):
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


def _publish_single_target(meta_path: Path, video_path: Path, label: str, day: int, lang: str, force: bool = False):
    _ensure_video_rendered(meta_path, video_path, day, lang)

    data = json.load(open(meta_path, encoding="utf-8"))
    title = data.get("yt_title") or data.get("title") or label

    successes: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    def _save():
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    # 1. YouTube Shorts (skip if already uploaded unless --force)
    if data.get("yt_video_id") and not force:
        yt_url = data.get("yt_url") or f"https://youtube.com/shorts/{data['yt_video_id']}"
        skipped.append(f"• YouTube Shorts (already live): {yt_url}")
        print(f"[YouTube] Skipped (already published) -> {yt_url}")
    else:
        try:
            yt_id, yt_url = publish_youtube(video_path, data)
            data["yt_video_id"] = yt_id
            data["yt_url"] = yt_url
            _save()
            successes.append(f"• YouTube Shorts: {yt_url}")
            print(f"[YouTube] Published -> {yt_url}")
        except Exception as e:
            errors.append(f"YouTube: {e}")
            print(f"[YouTube ERROR] {e}")

    # 2. Facebook Reels (skip if already uploaded unless --force)
    if data.get("fb_reel_id") and not force:
        skipped.append(f"• Facebook Reel (already live): {data['fb_reel_id']}")
        print(f"[Facebook] Skipped (already published) -> {data['fb_reel_id']}")
    else:
        try:
            fb_id = publish_facebook_reel(video_path, data)
            data["fb_reel_id"] = fb_id
            _save()
            successes.append(f"• Facebook Reel ID: {fb_id}")
            print(f"[Facebook] Published -> {fb_id}")
        except Exception as e:
            errors.append(f"Facebook: {e}")
            print(f"[Facebook ERROR] {e}")

    # 3. Instagram Reels (skip if already uploaded unless --force)
    if data.get("ig_media_id") and not force:
        skipped.append(f"• Instagram Reel (already live): {data['ig_media_id']}")
        print(f"[Instagram] Skipped (already published) -> {data['ig_media_id']}")
    else:
        try:
            ig_id = publish_instagram_reel(video_path, data)
            data["ig_media_id"] = ig_id
            _save()
            successes.append(f"• Instagram Reel ID: {ig_id}")
            print(f"[Instagram] Published -> {ig_id}")
        except Exception as e:
            errors.append(f"Instagram: {e}")
            print(f"[Instagram ERROR] {e}")

    if successes or skipped:
        data["_published"] = True
        if not data.get("_published_at"):
            data["_published_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _save()

    if not successes and not skipped:
        msg = f"❌ {label} failed on all platforms:\n" + "\n".join(errors)
        _notify_telegram(msg)
        raise RuntimeError(msg)

    lines = [f"✅ {label} Published ({title})"]
    if successes:
        lines.extend(successes)
    if skipped:
        lines.extend(skipped)
    if errors:
        lines.append("\n⚠️ Partial warnings:")
        lines.extend(errors)

    report = "\n".join(lines)
    _notify_telegram(report)
    print(report)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    parser.add_argument("--lang", type=str, default="")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    targets: list[tuple[Path, Path, str, str]] = []
    if args.lang:
        lang = args.lang.strip().lower()
        targets.append((
            OUT_DIR / f"day{args.day}_{lang}.json",
            OUT_DIR / f"day{args.day}_{lang}.mp4",
            f"Day {args.day} [{lang.upper()}]",
            lang,
        ))
    else:
        variant_jsons = sorted(OUT_DIR.glob(f"day{args.day}_*.json"))
        if variant_jsons:
            for mp in variant_jsons:
                lang = mp.stem.split("_", 1)[1]
                targets.append((
                    mp,
                    OUT_DIR / f"{mp.stem}.mp4",
                    f"Day {args.day} [{lang.upper()}]",
                    lang,
                ))
        else:
            targets.append((
                OUT_DIR / f"day{args.day}.json",
                OUT_DIR / f"day{args.day}.mp4",
                f"Day {args.day}",
                "",
            ))

    for meta_path, video_path, label, lang in targets:
        if not meta_path.exists():
            raise FileNotFoundError(f"Missing {meta_path}")
        _publish_single_target(meta_path, video_path, label, args.day, lang, force=args.force)


if __name__ == "__main__":
    main()

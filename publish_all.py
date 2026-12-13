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
GRAPH_VER = "v21.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VER}"


def _env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing env var: {name}")
    return val


def _yt_token() -> str:
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": _env("YT_CLIENT_ID"),
            "client_secret": _env("YT_CLIENT_SECRET"),
            "refresh_token": _env("YT_REFRESH_TOKEN"),
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if not r.ok:
        raise RuntimeError(f"YT OAuth {r.status_code}: {r.text}")
    tok = r.json().get("access_token")
    if not tok:
        raise RuntimeError(f"YT OAuth missing token: {r.text}")
    return tok


def _fb_page_token(user_tok: str, page_id: str) -> str:
    try:
        r = requests.get(
            f"{GRAPH_BASE}/{page_id}",
            params={"fields": "access_token", "access_token": user_tok},
            timeout=20,
        )
        if r.ok:
            pt = (r.json().get("access_token") or "").strip()
            if pt:
                return pt
    except Exception as exc:
        print(f"[FB] Page token note: {exc}")
    return user_tok


def _ensure_mp4(meta_path: Path, mp4_path: Path, day: int, lang: str):
    if mp4_path.exists() and mp4_path.stat().st_size > 50_000:
        return
    pre = json.loads(meta_path.read_text(encoding="utf-8"))
    keep = ("yt_video_id", "yt_url", "fb_reel_id", "ig_media_id", "_published_at")
    saved = {k: pre[k] for k in keep if pre.get(k)}

    cmd = [sys.executable, str(ROOT / "make_video.py"), "--day", str(day)]
    if lang:
        cmd.extend(["--lang", lang])
    print(f"[Render] Building {mp4_path.name}...")
    subprocess.run(cmd, check=True)

    if saved and meta_path.exists():
        post = json.loads(meta_path.read_text(encoding="utf-8"))
        for k, v in saved.items():
            if not post.get(k):
                post[k] = v
        meta_path.write_text(
            json.dumps(post, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    if not mp4_path.exists():
        raise FileNotFoundError(f"Missing video after render: {mp4_path}")


def publish_youtube(mp4_path: Path, data: dict) -> tuple[str, str]:
    tok = _yt_token()
    privacy = (os.environ.get("YT_PRIVACY") or "public").strip().lower()
    if privacy not in {"public", "unlisted", "private"}:
        privacy = "public"

    raw_t = data.get("yt_title") or data.get("title") or data.get("topic")
    title = (raw_t or "Science Short")[:100]
    desc = (data.get("yt_description") or data.get("description") or "").strip()
    htags = [
        "#" + re.sub(r"[^A-Za-z0-9_]", "", str(t).lstrip("#"))
        for t in (data.get("yt_tags") or [])
        if re.sub(r"[^A-Za-z0-9_]", "", str(t).lstrip("#"))
    ]
    hstr = " ".join(htags)
    if hstr and hstr.lower() not in desc.lower():
        desc = f"{desc}\n\n{hstr}".strip()

    tags = [
        re.sub(r"[^A-Za-z0-9_ ]", "", str(t).lstrip("#")).strip()[:30]
        for t in (data.get("yt_tags") or [])
        if re.sub(r"[^A-Za-z0-9_ ]", "", str(t).lstrip("#")).strip()
    ][:25]

    size = mp4_path.stat().st_size
    init = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos",
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(size),
            "X-Upload-Content-Type": "video/mp4",
        },
        json={
            "snippet": {
                "title": title,
                "description": desc[:4900],
                "tags": tags,
                "categoryId": "28",
            },
            "status": {
                "privacyStatus": privacy,
                "selfDeclaredMadeForKids": False,
            },
        },
        timeout=30,
    )
    if not init.ok:
        raise RuntimeError(f"YT Init {init.status_code}: {init.text}")

    up_url = init.headers.get("Location")
    if not up_url:
        raise RuntimeError("YT missing Location header")

    with mp4_path.open("rb") as vf:
        up = requests.put(
            up_url,
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Length": str(size),
                "Content-Type": "video/mp4",
            },
            data=vf,
            timeout=240,
        )
    if not up.ok:
        raise RuntimeError(f"YT Upload {up.status_code}: {up.text}")

    vid = up.json().get("id")
    if not vid:
        raise RuntimeError(f"YT missing id: {up.text}")
    return str(vid), f"https://youtube.com/shorts/{vid}"


def publish_facebook_reel(mp4_path: Path, data: dict) -> str:
    page_id = _env("META_PAGE_ID")
    ptok = _fb_page_token(_env("META_ACCESS_TOKEN"), page_id)
    cap = (
        data.get("fb_caption") or data.get("description") or data.get("title") or ""
    ).strip()[:2200]

    size = mp4_path.stat().st_size
    init = requests.post(
        f"{GRAPH_BASE}/{page_id}/video_reels",
        params={"access_token": ptok},
        json={"upload_phase": "start"},
        timeout=30,
    )
    if not init.ok:
        raise RuntimeError(f"FB Start {init.status_code}: {init.text}")

    idata = init.json()
    vid = idata.get("video_id")
    if not vid:
        raise RuntimeError(f"FB missing video_id: {init.text}")
    up_url = idata.get("upload_url") or (
        f"https://rupload.facebook.com/video-upload/{GRAPH_VER}/{vid}"
    )

    with mp4_path.open("rb") as vf:
        up = requests.post(
            up_url,
            headers={
                "Authorization": f"OAuth {ptok}",
                "offset": "0",
                "file_size": str(size),
                "Content-Type": "application/octet-stream",
            },
            data=vf,
            timeout=240,
        )
    if not up.ok:
        raise RuntimeError(f"FB Upload {up.status_code}: {up.text}")

    fin = requests.post(
        f"{GRAPH_BASE}/{page_id}/video_reels",
        params={"access_token": ptok},
        json={
            "upload_phase": "finish",
            "video_id": vid,
            "video_state": "PUBLISHED",
            "description": cap,
        },
        timeout=30,
    )
    if not fin.ok:
        raise RuntimeError(f"FB Finish {fin.status_code}: {fin.text}")
    return str(vid)


def _prep_ig_mp4(src: Path, dst: Path) -> Path:
    vf = (
        "scale=1080:1920:force_original_aspect_ratio=decrease,"
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p"
    )
    cmd = [
        "ffmpeg", "-y", "-i", str(src), "-t", "89.0", "-vf", vf,
        "-fps_mode", "cfr",
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.0",
        "-g", "30", "-keyint_min", "30", "-sc_threshold", "0",
        "-b:v", "2000k", "-maxrate", "2400k", "-bufsize", "4800k",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
        "-shortest", "-movflags", "+faststart", str(dst),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0 or not dst.exists() or dst.stat().st_size < 50_000:
        return src
    print(f"[IG] Normalized {dst.name}: {dst.stat().st_size} bytes")
    return dst


def _upload_chunked(up_url: str, tok: str, vbytes: bytes, chunk_sz: int = 4194304):
    total = len(vbytes)
    offset = 0
    resp = None
    while offset < total:
        part = vbytes[offset : offset + chunk_sz]
        resp = requests.post(
            up_url,
            headers={
                "Authorization": f"OAuth {tok}",
                "offset": str(offset),
                "file_size": str(total),
                "Content-Type": "application/octet-stream",
            },
            data=part,
            timeout=240,
        )
        if not resp.ok:
            return resp
        offset += len(part)
    return resp


def _stage_catbox(mp4_path: Path) -> str:
    try:
        with mp4_path.open("rb") as f:
            r = requests.post(
                "https://catbox.moe/user/api.php",
                data={"reqtype": "fileupload"},
                files={"fileToUpload": (mp4_path.name, f, "video/mp4")},
                timeout=120,
            )
        url = r.text.strip()
        if r.ok and url.startswith("https://files.catbox.moe/"):
            print(f"[IG] Staged on Catbox: {url}")
            return url
    except Exception as exc:
        print(f"[IG] Catbox staging note: {exc}")
    return ""


def publish_instagram_reel(mp4_path: Path, data: dict) -> str:
    tok = _env("META_ACCESS_TOKEN")
    ig_id = _env("IG_USER_ID")
    cap = (
        data.get("ig_caption") or data.get("description") or data.get("title") or ""
    ).strip()[:2200]

    ig_mp4 = _prep_ig_mp4(mp4_path, Path(f"/tmp/ig_{mp4_path.stem}.mp4"))
    vbytes = ig_mp4.read_bytes()
    size = len(vbytes)

    cid = ""
    last_err = ""

    # Attempt 1 & 2: Direct resumable upload (single-shot, then 4 MB chunks)
    for attempt in (1, 2):
        init = requests.post(
            f"{GRAPH_BASE}/{ig_id}/media",
            params={
                "media_type": "REELS",
                "upload_type": "resumable",
                "caption": cap,
                "share_to_feed": "true",
                "access_token": tok,
            },
            timeout=30,
        )
        if not init.ok:
            raise RuntimeError(f"IG Init {init.status_code}: {init.text}")
        idata = init.json()
        cid = str(idata.get("id") or "")
        up_url = idata.get("uri")
        if not cid or not up_url:
            raise RuntimeError(f"IG missing id/uri: {init.text}")

        if attempt == 1 and size <= 18_000_000:
            up = requests.post(
                up_url,
                headers={
                    "Authorization": f"OAuth {tok}",
                    "offset": "0",
                    "file_size": str(size),
                    "Content-Type": "application/octet-stream",
                },
                data=vbytes,
                timeout=240,
            )
        else:
            up = _upload_chunked(up_url, tok, vbytes)

        if up is not None and up.ok:
            last_err = ""
            break
        code = up.status_code if up is not None else 0
        body = up.text if up is not None else "no-response"
        last_err = f"IG Binary Upload {code} (size={size}): {body}"
        time.sleep(4)

    # Attempt 3: Fallback via files.catbox.moe video_url
    if last_err:
        pub_url = _stage_catbox(ig_mp4)
        if not pub_url:
            raise RuntimeError(last_err)
        init = requests.post(
            f"{GRAPH_BASE}/{ig_id}/media",
            params={
                "media_type": "REELS",
                "video_url": pub_url,
                "caption": cap,
                "share_to_feed": "true",
                "access_token": tok,
            },
            timeout=30,
        )
        if not init.ok:
            raise RuntimeError(f"{last_err} | URL Init {init.status_code}: {init.text}")
        cid = str(init.json().get("id") or "")

    status = ""
    for _ in range(60):
        st = requests.get(
            f"{GRAPH_BASE}/{cid}",
            params={"fields": "status_code,status", "access_token": tok},
            timeout=20,
        )
        if st.ok:
            sdata = st.json()
            status = (sdata.get("status_code") or "").upper()
            if status == "FINISHED":
                break
            if status in {"ERROR", "EXPIRED"}:
                raise RuntimeError(f"IG Processing Failed: {sdata}")
        time.sleep(5)

    if status != "FINISHED":
        raise RuntimeError(f"IG timeout status={status or 'UNKNOWN'}")

    pub = requests.post(
        f"{GRAPH_BASE}/{ig_id}/media_publish",
        params={"creation_id": cid, "access_token": tok},
        timeout=30,
    )
    if not pub.ok:
        raise RuntimeError(f"IG Publish {pub.status_code}: {pub.text}")
    return str(pub.json().get("id") or cid)


def _tg(text: str):
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if tok and cid:
        try:
            requests.post(
                f"https://api.telegram.org/bot{tok}/sendMessage",
                data={"chat_id": cid, "text": text, "disable_web_page_preview": "true"},
                timeout=20,
            )
        except Exception as exc:
            print(f"[TG] Warning: {exc}")


def _publish_one(meta_path: Path, mp4_path: Path, label: str, day: int, lang: str, force: bool):
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    if data.get("_published") is True and not force:
        print(f"[Skip] {label} already marked _published=True")
        return

    _ensure_mp4(meta_path, mp4_path, day, lang)
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    title = data.get("yt_title") or data.get("title") or label
    done, skipped, errs = [], [], []

    def _save():
        meta_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    if data.get("yt_video_id") and not force:
        url = data.get("yt_url") or f"https://youtube.com/shorts/{data['yt_video_id']}"
        skipped.append(f"• YouTube Shorts (already live): {url}")
    else:
        try:
            yid, url = publish_youtube(mp4_path, data)
            data["yt_video_id"], data["yt_url"] = yid, url
            _save()
            done.append(f"• YouTube Shorts: {url}")
        except Exception as exc:
            errs.append(f"YouTube: {exc}")

    if data.get("fb_reel_id") and not force:
        skipped.append(f"• Facebook Reel (already live): {data['fb_reel_id']}")
    else:
        try:
            fid = publish_facebook_reel(mp4_path, data)
            data["fb_reel_id"] = fid
            _save()
            done.append(f"• Facebook Reel ID: {fid}")
        except Exception as exc:
            errs.append(f"Facebook: {exc}")

    if data.get("ig_media_id") and not force:
        skipped.append(f"• Instagram Reel (already live): {data['ig_media_id']}")
    else:
        try:
            iid = publish_instagram_reel(mp4_path, data)
            data["ig_media_id"] = iid
            _save()
            done.append(f"• Instagram Reel ID: {iid}")
        except Exception as exc:
            errs.append(f"Instagram: {exc}")

    all_live = bool(
        data.get("yt_video_id") and data.get("fb_reel_id") and data.get("ig_media_id")
    )
    if all_live:
        data["_published"] = True
        if not data.get("_published_at"):
            data["_published_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _save()

    if not done and not skipped:
        msg = f"❌ {label} failed on all platforms:\n" + "\n".join(errs)
        _tg(msg)
        raise RuntimeError(msg)

    lines = [f"✅ {label} Published ({title})", *done, *skipped]
    if errs:
        lines.extend(["\n⚠️ Partial warnings:", *errs])
    report = "\n".join(lines)
    _tg(report)
    print(report)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--day", type=int, required=True)
    p.add_argument("--lang", type=str, default="")
    p.add_argument("--force", action="store_true")
    args = p.parse_args()

    targets = []
    if args.lang:
        lang = args.lang.strip().lower()
        targets.append((OUT_DIR / f"day{args.day}_{lang}.json", OUT_DIR / f"day{args.day}_{lang}.mp4", f"Day {args.day} [{lang.upper()}]", lang))
    else:
        variants = sorted(OUT_DIR.glob(f"day{args.day}_*.json"))
        if variants:
            for mp in variants:
                lang = mp.stem.split("_", 1)[1]
                targets.append((mp, OUT_DIR / f"{mp.stem}.mp4", f"Day {args.day} [{lang.upper()}]", lang))
        else:
            targets.append((OUT_DIR / f"day{args.day}.json", OUT_DIR / f"day{args.day}.mp4", f"Day {args.day}", ""))

    for idx, (meta_path, mp4_path, label, lang) in enumerate(targets):
        if not meta_path.exists():
            raise FileNotFoundError(f"Missing {meta_path}")
        if idx > 0:
            time.sleep(5)
        _publish_one(meta_path, mp4_path, label, args.day, lang, args.force)


if __name__ == "__main__":
    main()
    

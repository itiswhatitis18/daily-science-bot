import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
GRAPH_VER = os.environ.get("META_GRAPH_VER", "v22.0").strip() or "v22.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VER}"


def _env(name: str, lang: str = "") -> str:
    channel_mode = (os.environ.get("CHANNEL_MODE") or "rotated_cluster").strip().lower()
    if lang and channel_mode == "multi_account_map":
        scoped = os.environ.get(f"{lang.upper()}_{name}", "").strip()
        if scoped:
            return scoped
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing env var: {name}")
    return val


def _opt_env(name: str, lang: str = "", default: str = "") -> str:
    channel_mode = (os.environ.get("CHANNEL_MODE") or "rotated_cluster").strip().lower()
    if lang and channel_mode == "multi_account_map":
        scoped = os.environ.get(f"{lang.upper()}_{name}", "").strip()
        if scoped:
            return scoped
    return (os.environ.get(name) or default).strip()


def _yt_token(lang: str = "") -> str:
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": _env("YT_CLIENT_ID", lang),
            "client_secret": _env("YT_CLIENT_SECRET", lang),
            "refresh_token": _env("YT_REFRESH_TOKEN", lang),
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
    keep = ("yt_video_id", "yt_url", "fb_reel_id", "ig_media_id", "ig_trial_media_id", "_published_at")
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
        meta_path.write_text(json.dumps(post, indent=2, ensure_ascii=False), encoding="utf-8")
    if not mp4_path.exists():
        raise FileNotFoundError(f"Missing video after render: {mp4_path}")


def _probe_duration(path: Path) -> float:
    res = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        return float(res.stdout.strip())
    except ValueError:
        return 0.0


def _prep_meta_mp4(src: Path, dst: Path) -> Path:
    """Normalize and compress MP4 (<18 MB, <=58s, 1080x1920 30fps) for FB & IG Reels."""
    if dst.exists() and dst.stat().st_size > 50_000:
        return dst

    dur = _probe_duration(src)
    speed = min(1.45, dur / 58.0) if dur > 58.5 else 1.0

    vf_parts = []
    if speed > 1.0:
        vf_parts.append(f"setpts=PTS/{speed:.4f}")
    vf_parts.extend([
        "scale=1080:1920:force_original_aspect_ratio=decrease",
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2",
        "setsar=1",
        "fps=30",
        "format=yuv420p",
    ])

    cmd = ["ffmpeg", "-y", "-i", str(src), "-t", "59.0", "-vf", ",".join(vf_parts)]
    if speed > 1.0:
        cmd.extend(["-af", f"atempo={speed:.4f}"])

    cmd.extend([
        "-fps_mode", "cfr",
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.0",
        "-g", "30", "-keyint_min", "30", "-sc_threshold", "0",
        "-b:v", "2000k", "-maxrate", "2400k", "-bufsize", "4800k",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
        "-map_metadata", "-1", "-shortest", "-movflags", "+faststart",
        str(dst),
    ])
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0 or not dst.exists() or dst.stat().st_size < 50_000:
        return src
    print(f"[Meta] Normalized {dst.name}: size={dst.stat().st_size} speed={speed:.2f}x")
    return dst


def _resolve_cover_path(mp4_path: Path, data: dict) -> Path | None:
    qa = data.get("qa_report") or {}
    if qa.get("cover_path"):
        cand = OUT_DIR / str(qa["cover_path"])
        if cand.exists():
            return cand
    cand2 = mp4_path.with_name(f"{mp4_path.stem}_cover.jpg")
    if cand2.exists():
        return cand2
    return None


def _build_yt_payload(data: dict, lang: str) -> dict:
    privacy = (_opt_env("YT_PRIVACY", lang, "public") or "public").lower()
    if privacy not in {"public", "unlisted", "private"}:
        privacy = "public"

    raw_t = data.get("yt_title") or data.get("title") or data.get("topic")
    title = (raw_t or "Science Short")[:100]
    desc = (data.get("yt_description") or data.get("description") or "").strip()

    related_id = (data.get("yt_related_video_id") or os.environ.get("YT_RELATED_VIDEO_ID", "")).strip()
    if related_id and related_id not in desc:
        desc = f"{desc}\n\nWatch next: https://youtube.com/shorts/{related_id}".strip()

    htags = [
        "#" + re.sub(r"[^\w]", "", str(t).lstrip("#"))
        for t in (data.get("yt_hashtags") or ["#Shorts"])
        if re.sub(r"[^\w]", "", str(t).lstrip("#"))
    ][:5]
    hstr = " ".join(htags)
    if hstr and "#" not in desc:
        desc = f"{desc}\n\n{hstr}".strip()

    tags = [
        re.sub(r"[^\w ]", "", str(t).lstrip("#")).strip()[:30]
        for t in (data.get("yt_tags") or [])
        if re.sub(r"[^\w ]", "", str(t).lstrip("#")).strip()
    ][:18]

    status_obj = {
        "privacyStatus": privacy,
        "selfDeclaredMadeForKids": False,
    }
    # Only declare synthetic media when photorealistic synthetic scenes were generated
    if data.get("_contains_synthetic_media") is True:
        status_obj["containsSyntheticMedia"] = True
    elif "_contains_synthetic_media" in data:
        status_obj["containsSyntheticMedia"] = bool(data["_contains_synthetic_media"])

    return {
        "snippet": {
            "title": title,
            "description": desc[:4900],
            "tags": tags,
            "categoryId": "28",
        },
        "status": status_obj,
    }


def publish_youtube(mp4_path: Path, data: dict, lang: str = "", dry_run: bool = False) -> tuple[str, str]:
    payload = _build_yt_payload(data, lang)
    if dry_run:
        print(f"[DryRun:YouTube] Would upload {mp4_path.name} -> title='{payload['snippet']['title']}' status={payload['status']}")
        return "dryrun_yt_id", "https://youtube.com/shorts/dryrun_yt_id"

    tok = _yt_token(lang)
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
        json=payload,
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

    vid = str(up.json().get("id") or "")
    if not vid:
        raise RuntimeError(f"YT missing id: {up.text}")

    cover_path = _resolve_cover_path(mp4_path, data)
    if cover_path and os.environ.get("YT_UPLOAD_THUMBNAIL", "1").strip() != "0":
        try:
            thumb_resp = requests.post(
                "https://www.googleapis.com/upload/youtube/v3/thumbnails/set",
                params={"videoId": vid, "uploadType": "media"},
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "image/jpeg"},
                data=cover_path.read_bytes(),
                timeout=30,
            )
            if thumb_resp.ok:
                print(f"[YouTube] Custom cover thumbnail set for {vid}")
            else:
                print(f"[YouTube] Thumbnail note ({thumb_resp.status_code}): {thumb_resp.text[:140]}")
        except Exception as exc:
            print(f"[YouTube] Thumbnail warning: {exc}")

    return vid, f"https://youtube.com/shorts/{vid}"


def publish_facebook_reel(mp4_path: Path, data: dict, lang: str = "", dry_run: bool = False) -> str:
    cap = (data.get("fb_caption") or data.get("description") or data.get("title") or "").strip()[:2200]
    if dry_run:
        print(f"[DryRun:Facebook] Would upload {mp4_path.name} -> cap_len={len(cap)}")
        return "dryrun_fb_id"

    page_id = _env("META_PAGE_ID", lang)
    ptok = _fb_page_token(_env("META_ACCESS_TOKEN", lang), page_id)
    tmp_dst = Path(tempfile.gettempdir()) / f"meta_{mp4_path.stem}.mp4"
    meta_mp4 = _prep_meta_mp4(mp4_path, tmp_dst)
    size = meta_mp4.stat().st_size
    last_err = ""

    for attempt in (1, 2):
        init = requests.post(
            f"{GRAPH_BASE}/{page_id}/video_reels",
            params={"access_token": ptok},
            json={"upload_phase": "start"},
            timeout=30,
        )
        if not init.ok:
            last_err = f"FB Start {init.status_code}: {init.text}"
            time.sleep(5 * attempt)
            continue

        idata = init.json()
        vid = idata.get("video_id")
        if not vid:
            raise RuntimeError(f"FB missing video_id: {init.text}")
        up_url = idata.get("upload_url") or f"https://rupload.facebook.com/video-upload/{GRAPH_VER}/{vid}"

        with meta_mp4.open("rb") as vf:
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
            last_err = f"FB Upload {up.status_code} (size={size}): {up.text}"
            time.sleep(5 * attempt)
            continue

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

    raise RuntimeError(last_err)


def _normalize_ig_trial_strategy(raw: str) -> str:
    val = (raw or "AUTO").strip().upper()
    if val in {"AUTO", "SS_PERFORMANCE"}:
        return "SS_PERFORMANCE"
    return "MANUAL"


def publish_instagram_reel(
    mp4_path: Path,
    data: dict,
    lang: str = "",
    use_trial: bool | None = None,
    dry_run: bool = False,
) -> str:
    raw_cap = (data.get("ig_caption") or data.get("description") or data.get("title") or "").strip()[:2200]
    trial_enabled = (
        use_trial
        if use_trial is not None
        else (os.environ.get("IG_USE_TRIAL_REELS", "false").strip().lower() in {"1", "true", "yes"})
    )
    trial_strategy = _normalize_ig_trial_strategy(os.environ.get("IG_TRIAL_STRATEGY", "AUTO"))

    if dry_run:
        print(
            f"[DryRun:Instagram] Would upload {mp4_path.name} -> trial={trial_enabled} "
            f"(strategy={trial_strategy}), cap_len={len(raw_cap)}"
        )
        return "dryrun_ig_id"

    tok = _env("META_ACCESS_TOKEN", lang)
    ig_id = _env("IG_USER_ID", lang)

    tmp_dst = Path(tempfile.gettempdir()) / f"meta_{mp4_path.stem}.mp4"
    meta_mp4 = _prep_meta_mp4(mp4_path, tmp_dst)
    vbytes = meta_mp4.read_bytes()
    size = len(vbytes)

    cover_url = (data.get("cover_url") or "").strip()
    if not cover_url and os.environ.get("COVER_BASE_URL"):
        cover_path = _resolve_cover_path(mp4_path, data)
        if cover_path:
            cover_url = f"{os.environ['COVER_BASE_URL'].rstrip('/')}/{cover_path.name}"

    cid = ""
    last_err = ""
    active_trial = trial_enabled

    for attempt in range(1, 4):
        cap = raw_cap if attempt == 1 else re.sub(r"[^\w\s.,!?#:;()\-/\n]", "", raw_cap)[:1000]
        params = {
            "media_type": "REELS",
            "upload_type": "resumable",
            "caption": cap,
            "access_token": tok,
        }
        if cover_url:
            params["cover_url"] = cover_url
        else:
            params["thumb_offset"] = "500"

        if active_trial:
            params["trial_params"] = json.dumps({"graduation_strategy": trial_strategy})
        else:
            params["share_to_feed"] = "true"

        init = requests.post(f"{GRAPH_BASE}/{ig_id}/media", params=params, timeout=30)
        if not init.ok:
            last_err = f"IG Init {init.status_code}: {init.text}"
            if active_trial:
                print(f"[IG] Trial Reels rejected ({init.status_code}); falling back to regular Reel...")
                active_trial = False
                continue
            if attempt < 3:
                time.sleep(6 * attempt)
            continue

        idata = init.json()
        cid = str(idata.get("id") or "")
        up_url = idata.get("uri")
        if not cid or not up_url:
            raise RuntimeError(f"IG missing id/uri: {init.text}")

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
        if up.ok:
            last_err = ""
            break
        last_err = f"IG Binary Upload {up.status_code} (size={size}): {up.text}"
        if attempt < 3:
            time.sleep(6 * attempt)

    if last_err:
        raise RuntimeError(last_err)

    status = ""
    for _ in range(36):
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


def _publish_one(
    meta_path: Path,
    mp4_path: Path,
    label: str,
    day: int,
    lang: str,
    force: bool,
    ig_trial_only: bool = False,
    dry_run: bool = False,
):
    data = json.loads(meta_path.read_text(encoding="utf-8"))

    if ig_trial_only:
        hook_b_mp4 = OUT_DIR / f"day{day}_{lang or 'en'}_hookB.mp4"
        src_mp4 = hook_b_mp4 if hook_b_mp4.exists() else mp4_path
        alt_data = dict(data)
        if data.get("alt_hook_narration"):
            alt_data["ig_caption"] = f"{data.get('alt_hook_narration')}\n\n{data.get('ig_caption', '')}"[:2200]
        iid = publish_instagram_reel(src_mp4, alt_data, lang=lang, use_trial=True, dry_run=dry_run)
        if not dry_run:
            data["ig_trial_media_id"] = iid
            meta_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        msg = f"🧪 {label} Hook B published as IG Trial Reel: {iid}"
        if not dry_run:
            _tg(msg)
        print(msg)
        return

    if data.get("_published") is True and not force:
        print(f"[Skip] {label} already marked _published=True")
        return

    if not dry_run:
        _ensure_mp4(meta_path, mp4_path, day, lang)
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    title = data.get("yt_title") or data.get("title") or label
    done, skipped, errs = [], [], []

    def _save():
        if not dry_run:
            meta_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    if data.get("yt_video_id") and not force:
        url = data.get("yt_url") or f"https://youtube.com/shorts/{data['yt_video_id']}"
        skipped.append(f"• YouTube Shorts (already live): {url}")
    else:
        try:
            yid, url = publish_youtube(mp4_path, data, lang=lang, dry_run=dry_run)
            if not dry_run:
                data["yt_video_id"], data["yt_url"] = yid, url
                _save()
            done.append(f"• YouTube Shorts: {url}")
        except Exception as exc:
            errs.append(f"YouTube: {exc}")

    if data.get("fb_reel_id") and not force:
        skipped.append(f"• Facebook Reel (already live): {data['fb_reel_id']}")
    else:
        try:
            fid = publish_facebook_reel(mp4_path, data, lang=lang, dry_run=dry_run)
            if not dry_run:
                data["fb_reel_id"] = fid
                _save()
            done.append(f"• Facebook Reel ID: {fid}")
        except Exception as exc:
            errs.append(f"Facebook: {exc}")

    if not dry_run:
        time.sleep(3)

    if data.get("ig_media_id") and not force:
        skipped.append(f"• Instagram Reel (already live): {data['ig_media_id']}")
    else:
        try:
            iid = publish_instagram_reel(mp4_path, data, lang=lang, dry_run=dry_run)
            if not dry_run:
                data["ig_media_id"] = iid
                _save()
            done.append(f"• Instagram Reel ID: {iid}")
        except Exception as exc:
            errs.append(f"Instagram: {exc}")

    if not dry_run:
        all_live = bool(data.get("yt_video_id") and data.get("fb_reel_id") and data.get("ig_media_id"))
        if all_live:
            data["_published"] = True
            if not data.get("_published_at"):
                data["_published_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            _save()

    if not done and not skipped:
        msg = f"❌ {label} failed on all platforms:\n" + "\n".join(errs)
        if not dry_run:
            _tg(msg)
        raise RuntimeError(msg)

    lines = [f"✅ {label} Published ({title})", *done, *skipped]
    if errs:
        lines.extend(["\n⚠️ Partial warnings:", *errs])
    report = "\n".join(lines)
    if not dry_run:
        _tg(report)
    print(report)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--day", type=int, required=True)
    p.add_argument("--lang", type=str, default="")
    p.add_argument("--force", action="store_true")
    p.add_argument("--ig-trial", action="store_true", help="Publish Hook B / cut to Instagram Trial Reels only")
    p.add_argument("--dry-run", action="store_true", help="Validate payloads & idempotency without uploading")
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
        if idx > 0 and not args.dry_run:
            time.sleep(5)
        _publish_one(
            meta_path, mp4_path, label, args.day, lang, args.force,
            ig_trial_only=args.ig_trial, dry_run=args.dry_run,
        )


if __name__ == "__main__":
    main()

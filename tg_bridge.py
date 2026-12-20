import argparse
import datetime
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
STATE_PATH = OUT_DIR / "tg_state.json"
OUT_DIR.mkdir(parents=True, exist_ok=True)

APPROVE_WORDS = {"ok", "okay", "k", "approve", "approved", "yes", "y", "publish", "post", "go"}
STATS_WORDS = {"stats", "stat", "views", "analytics", "report", "metrics"}
UPGRADE_WORDS = {"upgrade", "optimize", "strategy", "audience", "best"}
ALT_WORDS = {"alt", "hookb", "hook b", "b", "swap", "althook"}
AB_WORDS = {"ab", "trial", "a/b", "test"}
COMMENTS_WORDS = {"comments", "comment", "replies", "reply"}

GRAPH_VERSION = os.environ.get("META_GRAPH_VERSION", "v22.0").strip() or "v22.0"
DAY_JSON_RE = re.compile(r"^day(\d+)(?:_([a-z]{2,3}(?:-[a-z]{2,4})?))?\.json$", re.IGNORECASE)
MAX_TG_CAPTION = 1020
MAX_TG_MSG = 4000
MAX_TG_VIDEO_BYTES = 42_000_000
MIN_VALID_MP4_BYTES = 10_000
DAILY_PREVIEW_CRONS = {"0 12 * * *", "5 12 * * *", "35 12 * * *"}


def _read_json(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _write_json(path: Path, payload: dict):
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _is_variant_settled(data: dict) -> bool:
    return bool(data.get("_published") or data.get("_render_failed"))


def _day_variant_files(day: int) -> list[Path]:
    pat = re.compile(rf"^day{day}_[a-z]{{2,3}}(?:-[a-z]{{2,4}})?\.json$", re.IGNORECASE)
    variants = sorted(p for p in OUT_DIR.glob(f"day{day}_*.json") if pat.match(p.name))
    if not variants and (OUT_DIR / f"day{day}.json").exists():
        variants = [OUT_DIR / f"day{day}.json"]
    return variants


def _is_day_published(day: int) -> bool:
    variants = _day_variant_files(day)
    if not variants:
        return False
    return all(_is_variant_settled(_read_json(p)) for p in variants)


def _load_state() -> dict:
    data = _read_json(STATE_PATH) if STATE_PATH.exists() else {}
    return {
        "last_update_id": int(data.get("last_update_id") or 0),
        "pending_day": data.get("pending_day"),
        "preview_sent_at": data.get("preview_sent_at"),
        "seen_comment_ids": list(data.get("seen_comment_ids") or [])[-250:],
        "use_alt_hook": bool(data.get("use_alt_hook", False)),
    }


def _save_state(state: dict):
    state["seen_comment_ids"] = list(state.get("seen_comment_ids") or [])[-250:]
    _write_json(STATE_PATH, state)


def _auto_publish_hours() -> float:
    try:
        return float(os.environ.get("AUTO_PUBLISH_HOURS", "1.5") or "1.5")
    except ValueError:
        return 1.5


def _env_for_lang(name: str, lang_code: str) -> str:
    mode = (os.environ.get("CHANNEL_MODE") or "rotated_cluster").strip().lower()
    if mode == "multi_account_map" and lang_code:
        override = os.environ.get(f"{lang_code.upper()}_{name}", "").strip()
        if override:
            return override
    return os.environ.get(name, "").strip()


def resolve_workflow():
    event_name = (os.getenv("EVENT_NAME") or "").strip()
    manual_mode = (os.getenv("MANUAL_MODE") or "").strip()
    manual_day = (os.getenv("MANUAL_DAY") or "").strip()
    schedule_cron = (os.getenv("SCHEDULE_CRON") or "").strip()
    is_daily_preview_cron = schedule_cron in DAILY_PREVIEW_CRONS

    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    now_ist = datetime.datetime.now(ist)
    today_str = now_ist.strftime("%Y-%m-%d")
    past_peak_trigger = (now_ist.hour > 17) or (now_ist.hour == 17 and now_ist.minute >= 25)

    variant_days: set[int] = set()
    parsed_files: list[tuple[int, str | None, Path]] = []
    for p_str in glob.glob(str(OUT_DIR / "day*.json")):
        p = Path(p_str)
        m = DAY_JSON_RE.match(p.name)
        if not m:
            continue
        d = int(m.group(1))
        lang_tag = m.group(2)
        if lang_tag:
            variant_days.add(d)
        parsed_files.append((d, lang_tag, p))

    days: dict[int, bool] = {}
    generated_today = False
    today_day = None
    for d, lang_tag, p in parsed_files:
        if lang_tag is None and d in variant_days:
            continue
        data = _read_json(p)
        settled = _is_variant_settled(data)
        days[d] = (days[d] and settled) if d in days else settled
        if data.get("_generated_date") == today_str or (data.get("_published_at") or "").startswith(today_str):
            generated_today = True
            today_day = d

    next_new_day = (max(days) + 1) if days else 1
    state = _load_state()
    pending_raw = state.get("pending_day")
    pending_day = int(pending_raw) if pending_raw else None
    if pending_day is not None and _is_day_published(pending_day):
        pending_day = None

    if manual_day:
        day = int(manual_day)
    elif event_name == "workflow_dispatch":
        if manual_mode in {"publish", "revise"} and pending_day is not None:
            day = pending_day
        elif generated_today and today_day and not days.get(today_day, False):
            day = today_day
        else:
            day = next_new_day
    elif is_daily_preview_cron:
        day = today_day if (generated_today and today_day) else next_new_day
    elif past_peak_trigger and not generated_today:
        day = next_new_day
    elif pending_day is not None:
        day = pending_day
    elif generated_today and today_day:
        day = today_day
    else:
        day = next_new_day

    if event_name == "workflow_dispatch":
        mode = manual_mode or "preview"
    elif is_daily_preview_cron:
        mode = "poll_tg" if generated_today else "preview"
    else:
        mode = "poll_tg"

    print(f"day={day}")
    print(f"mode={mode}")


def _tg_base() -> str:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN.")
    return f"https://api.telegram.org/bot{token}"


def _chat_id() -> str:
    cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not cid:
        raise RuntimeError("Missing TELEGRAM_CHAT_ID.")
    return cid


def send_message(text: str):
    import requests
    clean = (text or "").replace("*", "")
    chunks = [clean[i:i + MAX_TG_MSG] for i in range(0, len(clean), MAX_TG_MSG)] or [""]
    for chunk in chunks:
        try:
            r = requests.post(
                f"{_tg_base()}/sendMessage",
                data={"chat_id": _chat_id(), "text": chunk, "disable_web_page_preview": "true"},
                timeout=20,
            )
            if not r.ok:
                print(f"[TG] sendMessage failed ({r.status_code}): {r.text[:250]}")
        except Exception as e:
            print(f"[TG] sendMessage warning: {e}")


def _prepare_tg_preview_mp4(video_path: Path, force_smaller: bool = False) -> tuple[Path, bool]:
    """Compress preview MP4 safely under Telegram's 50 MB Bot API limit using OS temp dir."""
    if not force_smaller and video_path.stat().st_size <= MAX_TG_VIDEO_BYTES:
        return video_path, False

    crf = "30" if force_smaller else "26"
    suffix = "small" if force_smaller else "std"
    compact = Path(tempfile.gettempdir()) / f"tg_{suffix}_{video_path.name}"
    res = subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(video_path),
            "-vf", "scale=720:1280:force_original_aspect_ratio=decrease,fps=30,format=yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", crf,
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
            str(compact),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if res.returncode == 0 and compact.exists() and compact.stat().st_size > 50_000:
        return compact, True
    return video_path, False


def _pick(data: dict, *keys, default=None):
    for src in (data, data.get("scorecard") or {}, data.get("qa") or {}, data.get("video_qa") or {}):
        if not isinstance(src, dict):
            continue
        for k in keys:
            val = src.get(k)
            if val is not None and val != "":
                return val
    return default


def _estimate_word_count(data: dict, narration: str, lang_code: str) -> int:
    wc = _pick(data, "word_count")
    if wc is not None:
        try:
            return int(wc)
        except (TypeError, ValueError):
            pass
    if lang_code in {"ja", "zh"} and " " not in narration:
        return max(1, len(narration) // 2)
    return len(narration.split())


def _has_alt_hook(data: dict) -> bool:
    if data.get("alt_hook_narration"):
        return True
    alt = data.get("alt_hook")
    return isinstance(alt, dict) and bool(alt.get("narration"))


def _build_scorecard_caption(
    data: dict,
    day: int,
    lang_code: str,
    lang_name: str,
    idx: int,
    total_variants: int,
    mins_limit: int,
    use_alt: bool = False,
) -> str:
    title = data.get("yt_title") or data.get("title") or f"Day {day}"
    narration = " ".join(b.get("narration", "").strip() for b in data.get("beats", []) if b.get("narration"))
    wc = _estimate_word_count(data, narration, lang_code)

    hook = str(_pick(data, "hook_archetype", "hook", default="legacy"))
    if use_alt and _has_alt_hook(data):
        hook = f"{hook} [Hook B]"

    dur = _pick(data, "runtime_sec", "duration_sec", "actual_duration", "est_duration")
    dur_str = f"{float(dur):.2f}s" if dur is not None else "?"

    qa_status = _pick(data, "qa_status")
    qa_passed = _pick(data, "qa_passed")
    if not qa_status:
        qa_status = "PASS" if qa_passed is True else ("FAIL" if qa_passed is False else "OK")
    mean_db = _pick(data, "qa_mean_db", "mean_volume_db", "mean_db")
    qa_str = f"{qa_status} ({float(mean_db):.1f}dB)" if mean_db is not None else str(qa_status)

    sfx_cues = _pick(data, "sfx_cues", "sfx_count")
    sfx_active = _pick(data, "sfx_active", default=bool(sfx_cues))
    sfx_str = f"Active ({sfx_cues} cues)" if sfx_cues is not None else ("Active" if sfx_active else "Off")

    broll_score = _pick(data, "broll_score", "avg_broll_score", "broll_match_score")
    broll_str = f"{float(broll_score):.1f}/10" if broll_score is not None else "n/a"

    sync_mode = str(_pick(data, "sync_mode", "caption_sync", default="proportional"))
    cta_type = str(_pick(data, "cta_type", default="standard"))

    ig_tags = data.get("ig_hashtags")
    if not isinstance(ig_tags, list) or not ig_tags:
        ig_tags = [t for t in (data.get("researched_hashtags") or []) if str(t).lower() != "#shorts"][:5]
    ig_tags_line = " ".join(str(t) for t in ig_tags[:5])

    label = f"{total_variants} video" if total_variants == 1 else f"{total_variants} videos"
    footer = (
        f"\n\nReply ok to publish ALL {label} (auto in {mins_limit}m), "
        f"alt (Hook B), ab (IG Trial), stats, comments, or edit text."
        if idx == total_variants - 1
        else ""
    )

    body = (
        f"🎬 Day {day} [{lang_name}] — {title}\n"
        f"Hook: {hook} | Runtime: {dur_str} ({wc}w)\n"
        f"QA: {qa_str} | SFX: {sfx_str} | B-Roll: {broll_str}\n"
        f"Sync: {sync_mode} | CTA: {cta_type}\n"
        f"IG Tags ({len(ig_tags[:5])}): {ig_tags_line}\n\n"
    )
    budget = max(80, MAX_TG_CAPTION - len(body) - len(footer))
    return (body + narration[:budget] + footer).replace("*", "")[:MAX_TG_CAPTION]


def _cleanup_bad_outputs(day: int, lang_code: str):
    for suffix in (f"day{day}_{lang_code}.mp4", f"day{day}_{lang_code}_cover.jpg"):
        p = OUT_DIR / suffix
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def _render_variants_isolated(day: int, use_alt: bool = False) -> tuple[int, list[str]]:
    variants = _day_variant_files(day)
    ok_count = 0
    failed: list[str] = []

    for meta_path in variants:
        data = _read_json(meta_path)
        lang_code = str(data.get("lang") or "en").lower()
        if use_alt and not _has_alt_hook(data):
            continue
        cmd = [sys.executable, "make_video.py", "--day", str(day), "--lang", lang_code]
        if use_alt:
            cmd.append("--use-alt-hook")
        try:
            subprocess.run(cmd, check=True)
            mp4 = OUT_DIR / f"day{day}_{lang_code}.mp4"
            if not mp4.exists() or mp4.stat().st_size < MIN_VALID_MP4_BYTES:
                raise RuntimeError(f"Output MP4 missing or too small for {lang_code}")
            if data.pop("_render_failed", None) is not None:
                _write_json(meta_path, data)
            ok_count += 1
        except Exception as e:
            print(f"[TG] Render/QA failed for Day {day} [{lang_code}]: {e}")
            if not use_alt:
                _cleanup_bad_outputs(day, lang_code)
                data["_render_failed"] = True
                _write_json(meta_path, data)
            failed.append(lang_code.upper())

    return ok_count, failed


def send_video_for_approval(day: int, use_alt: bool = False):
    import requests
    variants = _day_variant_files(day)
    if not variants:
        raise FileNotFoundError(f"No metadata files found for Day {day}")

    ready_entries: list[tuple[dict, str, str, Path]] = []
    skipped_langs: list[str] = []

    for meta_path in variants:
        data = _read_json(meta_path)
        lang_code = str(data.get("lang") or "en").lower()
        lang_name = data.get("lang_name") or ("English" if lang_code == "en" else lang_code.upper())
        if data.get("_render_failed") and not use_alt:
            skipped_langs.append(lang_code.upper())
            continue

        candidates = []
        if use_alt:
            candidates.append(OUT_DIR / f"day{day}_{lang_code}_alt.mp4")
        candidates.extend([OUT_DIR / f"day{day}_{lang_code}.mp4", OUT_DIR / f"day{day}.mp4"])
        video_path = next(
            (p for p in candidates if p.exists() and p.stat().st_size >= MIN_VALID_MP4_BYTES),
            None,
        )
        if not video_path:
            skipped_langs.append(lang_code.upper())
            continue
        ready_entries.append((data, lang_code, lang_name, video_path))

    if not ready_entries:
        raise FileNotFoundError(
            f"No valid rendered MP4 files found for Day {day} (skipped: {', '.join(skipped_langs) or 'none'})"
        )

    mins_limit = int(round(_auto_publish_hours() * 60))

    for idx, (data, lang_code, lang_name, video_path) in enumerate(ready_entries):
        caption = _build_scorecard_caption(
            data, day, lang_code, lang_name, idx, len(ready_entries), mins_limit, use_alt=use_alt
        )

        last_err = ""
        uploaded = False
        for force_small in (False, True):
            send_path, is_tmp = _prepare_tg_preview_mp4(video_path, force_smaller=force_small)
            try:
                with open(send_path, "rb") as vf:
                    res = requests.post(
                        f"{_tg_base()}/sendVideo",
                        data={
                            "chat_id": _chat_id(),
                            "caption": caption,
                            "supports_streaming": "true",
                        },
                        files={"video": (video_path.name, vf, "video/mp4")},
                        timeout=180,
                    )
                if res.ok:
                    print(f"[TG] Sent video preview: {video_path.name} ({send_path.stat().st_size // 1024} KB)")
                    uploaded = True
                    break
                last_err = f"HTTP {res.status_code}: {res.text[:250]}"
                print(f"[TG] sendVideo failed ({last_err})")
                if res.status_code != 413:
                    break
            except Exception as e:
                last_err = str(e)[:250]
                print(f"[TG] sendVideo exception: {last_err}")
                break
            finally:
                if is_tmp and send_path.exists():
                    try:
                        send_path.unlink()
                    except OSError:
                        pass

        if not uploaded:
            send_message(f"⚠️ Video attachment error ({video_path.name}): {last_err}\n\n{caption}")

    if skipped_langs:
        send_message(
            f"⚠️ Day {day}: Skipped {', '.join(skipped_langs)} (render/QA failed — broken clip blocked). "
            f"Passing preview(s) above are ready and will publish normally."
        )


def _find_pending_day(state: dict) -> int | None:
    if state.get("pending_day"):
        d_num = int(state["pending_day"])
        if _day_variant_files(d_num) and not _is_day_published(d_num):
            return d_num

    candidates = []
    for p in sorted(OUT_DIR.glob("day*.json")):
        m = DAY_JSON_RE.match(p.name)
        if not m:
            continue
        d = _read_json(p)
        if "day" in d and not _is_variant_settled(d):
            candidates.append(int(d["day"]))
    return max(candidates) if candidates else None


def _publish_all_variants(
    day: int, ig_trial: bool = False, use_alt: bool = False
) -> tuple[int, list[str], list[str]]:
    variants = _day_variant_files(day)
    ok_count = 0
    errors: list[str] = []
    skipped: list[str] = []

    for meta_path in variants:
        data = _read_json(meta_path)
        lang_code = str(data.get("lang") or "en").lower()
        if not ig_trial and data.get("_published"):
            continue
        if data.get("_render_failed"):
            print(f"[TG] Skipping Day {day} [{lang_code}] (marked _render_failed).")
            skipped.append(lang_code.upper())
            continue

        video_path = OUT_DIR / f"day{day}_{lang_code}.mp4"
        try:
            if use_alt and _has_alt_hook(data):
                subprocess.run(
                    [sys.executable, "make_video.py", "--day", str(day), "--lang", lang_code, "--use-alt-hook"],
                    check=True,
                )
            elif not video_path.exists() or video_path.stat().st_size < MIN_VALID_MP4_BYTES:
                subprocess.run(
                    [sys.executable, "make_video.py", "--day", str(day), "--lang", lang_code],
                    check=True,
                )
            if not video_path.exists() or video_path.stat().st_size < MIN_VALID_MP4_BYTES:
                raise RuntimeError(f"Missing valid MP4 for Day {day} [{lang_code}]")
        except Exception as e:
            err = f"Day {day} [{lang_code}] render/QA failed — skipped ({str(e)[:120]})"
            print(f"[TG] {err}")
            _cleanup_bad_outputs(day, lang_code)
            data["_render_failed"] = True
            _write_json(meta_path, data)
            skipped.append(lang_code.upper())
            continue

        try:
            cmd = [sys.executable, "publish_all.py", "--day", str(day), "--lang", lang_code]
            if ig_trial:
                cmd.append("--ig-trial")
            subprocess.run(cmd, check=True)
            ok_count += 1
        except subprocess.CalledProcessError as e:
            err = f"Day {day} [{lang_code}] publish failed (exit {e.returncode})"
            print(f"[TG] {err}")
            errors.append(err)

    return ok_count, errors, skipped


def _should_auto_publish(state: dict) -> bool:
    hours_limit = _auto_publish_hours()
    sent_ts = state.get("preview_sent_at")
    if not sent_ts:
        return False
    try:
        dt = datetime.datetime.fromisoformat(str(sent_ts).replace("Z", "+00:00"))
        elapsed_h = (datetime.datetime.now(datetime.timezone.utc) - dt).total_seconds() / 3600.0
        return elapsed_h >= hours_limit
    except Exception:
        return False


def _fetch_recent_comments(
    state: dict,
    hours_lookback: float = 2.5,
    max_per_video: int = 3,
    only_unseen: bool = True,
) -> list[str]:
    import requests

    seen = set(state.get("seen_comment_ids") or [])
    new_ids: list[str] = []
    alerts: list[str] = []
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    metas = []
    for p in sorted(OUT_DIR.glob("day*.json"), reverse=True):
        m = DAY_JSON_RE.match(p.name)
        if not m or m.group(2) is None:
            continue
        data = _read_json(p)
        pub_at = data.get("_published_at")
        if not pub_at:
            continue
        try:
            dt = datetime.datetime.fromisoformat(str(pub_at).replace("Z", "+00:00"))
        except Exception:
            continue
        age_h = (now_utc - dt).total_seconds() / 3600.0
        if 0.0 <= age_h <= hours_lookback:
            metas.append((age_h, data))
        if len(metas) >= 6:
            break

    for age_h, data in metas:
        day = data.get("day", "?")
        lang = str(data.get("lang") or "en").lower()
        tag = f"D{day}[{lang.upper()}] ({age_h:.1f}h)"

        yt_id = str(data.get("yt_video_id") or "").strip()
        yt_key = _env_for_lang("YOUTUBE_API_KEY", lang)
        if yt_id and yt_key:
            try:
                r = requests.get(
                    "https://www.googleapis.com/youtube/v3/commentThreads",
                    params={
                        "part": "snippet",
                        "videoId": yt_id,
                        "order": "time",
                        "maxResults": max_per_video,
                        "key": yt_key,
                    },
                    timeout=12,
                )
                if r.ok:
                    for item in r.json().get("items") or []:
                        cid = f"yt:{item.get('id', '')}"
                        if only_unseen and cid in seen:
                            continue
                        sn = (item.get("snippet") or {}).get("topLevelComment", {}).get("snippet", {})
                        author = sn.get("authorDisplayName", "viewer")
                        txt = (sn.get("textOriginal") or sn.get("textDisplay") or "").replace("\n", " ").strip()[:160]
                        if txt:
                            alerts.append(f"• {tag} YT — {author}: {txt}")
                            new_ids.append(cid)
            except Exception as e:
                print(f"[Comments] YT error {yt_id}: {e}")

        token = _env_for_lang("META_ACCESS_TOKEN", lang)
        ig_id = str(data.get("ig_media_id") or "").strip()
        if ig_id and token:
            try:
                r = requests.get(
                    f"https://graph.facebook.com/{GRAPH_VERSION}/{ig_id}/comments",
                    params={"fields": "id,text,username,timestamp", "limit": max_per_video, "access_token": token},
                    timeout=12,
                )
                if r.ok:
                    for item in r.json().get("data") or []:
                        cid = f"ig:{item.get('id', '')}"
                        if only_unseen and cid in seen:
                            continue
                        author = item.get("username") or "viewer"
                        txt = (item.get("text") or "").replace("\n", " ").strip()[:160]
                        if txt:
                            alerts.append(f"• {tag} IG — @{author}: {txt}")
                            new_ids.append(cid)
            except Exception as e:
                print(f"[Comments] IG error {ig_id}: {e}")

        fb_id = str(data.get("fb_reel_id") or "").strip()
        if fb_id and token:
            try:
                r = requests.get(
                    f"https://graph.facebook.com/{GRAPH_VERSION}/{fb_id}/comments",
                    params={"fields": "id,message,from,created_time", "limit": max_per_video, "access_token": token},
                    timeout=12,
                )
                if r.ok:
                    for item in r.json().get("data") or []:
                        cid = f"fb:{item.get('id', '')}"
                        if only_unseen and cid in seen:
                            continue
                        author = (item.get("from") or {}).get("name") or "viewer"
                        txt = (item.get("message") or "").replace("\n", " ").strip()[:160]
                        if txt:
                            alerts.append(f"• {tag} FB — {author}: {txt}")
                            new_ids.append(cid)
            except Exception as e:
                print(f"[Comments] FB error {fb_id}: {e}")

    if new_ids:
        combined = list(state.get("seen_comment_ids") or [])
        for cid in new_ids:
            if cid not in seen:
                combined.append(cid)
                seen.add(cid)
        state["seen_comment_ids"] = combined[-250:]
        _save_state(state)

    return alerts[:9]


def set_pending_day(day: int, use_alt: bool | None = None):
    state = _load_state()
    state["pending_day"] = day
    state["preview_sent_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if use_alt is not None:
        state["use_alt_hook"] = bool(use_alt)
    _save_state(state)


def poll_updates():
    import requests

    state = _load_state()
    offset = int(state.get("last_update_id", 0)) + 1
    expected_chat = str(_chat_id())

    updates = []
    try:
        r = requests.get(
            f"{_tg_base()}/getUpdates",
            params={"offset": offset, "timeout": 5, "allowed_updates": json.dumps(["message"])},
            timeout=20,
        )
        r.raise_for_status()
        updates = r.json().get("result", [])
    except Exception as e:
        print(f"[TG] getUpdates error: {e}")

    latest_cmd = None
    for upd in updates:
        uid = int(upd.get("update_id", 0))
        if uid >= offset:
            state["last_update_id"] = uid
        msg = upd.get("message") or {}
        chat = msg.get("chat") or {}
        if str(chat.get("id", "")) != expected_chat:
            continue
        text = (msg.get("text") or "").strip()
        if text:
            latest_cmd = text

    _save_state(state)

    if not latest_cmd:
        if os.environ.get("EARLY_COMMENT_ALERTS", "1").strip() != "0":
            alerts = _fetch_recent_comments(state, hours_lookback=2.5, max_per_video=3, only_unseen=True)
            if alerts:
                send_message("💬 Fresh Early Comments (reply fast!):\n" + "\n".join(alerts))

        day = _find_pending_day(state)
        if day is not None and _should_auto_publish(state):
            mins_limit = int(round(_auto_publish_hours() * 60))
            use_alt = bool(state.get("use_alt_hook", False))
            state["preview_sent_at"] = None
            _save_state(state)

            print(f"[TG] Auto-publishing Day {day} after {mins_limit}m timeout.")
            send_message(f"🚀 Peak Hour Auto-Publish ({mins_limit}m elapsed): Publishing Day {day} now!")
            ok_count, errors, skipped = _publish_all_variants(day, ig_trial=False, use_alt=use_alt)
            skip_note = f" (skipped QA-failed: {', '.join(skipped)})" if skipped else ""
            if errors:
                send_message(
                    f"⚠️ Day {day} auto-publish finished with errors ({ok_count} ok{skip_note}):\n"
                    + "\n".join(errors)
                )
            else:
                if skipped:
                    send_message(f"✅ Published Day {day}: {ok_count} ok{skip_note}.")
                state["pending_day"] = None
                state["use_alt_hook"] = False
                _save_state(state)
        else:
            print("[TG] No new Telegram replies.")
        return

    clean_word = latest_cmd.lower().strip(".,!?/ ")

    if clean_word in STATS_WORDS:
        print("[TG] Analytics status requested via Telegram.")
        subprocess.run([sys.executable, "analytics_feedback.py", "--mode", "status"], check=True)
        return

    if clean_word in UPGRADE_WORDS:
        print("[TG] Strategy upgrade forced via Telegram.")
        subprocess.run([sys.executable, "analytics_feedback.py", "--mode", "force"], check=True)
        return

    if clean_word in COMMENTS_WORDS:
        alerts = _fetch_recent_comments(state, hours_lookback=168.0, max_per_video=3, only_unseen=False)
        if alerts:
            send_message("💬 Recent Comments (last 7 days):\n" + "\n".join(alerts))
        else:
            send_message("💬 No recent comments found across your latest published videos yet.")
        return

    day = _find_pending_day(state)
    if day is None:
        send_message(f"ℹ️ Received '{latest_cmd}', but no unpublished day is waiting for approval.")
        return

    if clean_word in ALT_WORDS:
        variants = _day_variant_files(day)
        if not any(_has_alt_hook(_read_json(p)) for p in variants):
            send_message(f"ℹ️ Day {day} does not have an alternate Hook B saved. Send custom edit text instead.")
            return
        send_message(f"🔄 Swapping Day {day} to Hook B and re-rendering previews...")
        ok_alt, failed_alt = _render_variants_isolated(day, use_alt=True)
        if ok_alt == 0:
            send_message(
                f"⚠️ Hook B render failed for Day {day} ({', '.join(failed_alt) or 'no output'}); keeping previous preview."
            )
            return
        send_video_for_approval(day, use_alt=True)
        set_pending_day(day, use_alt=True)
        return

    if clean_word in AB_WORDS:
        send_message(f"🧪 Publishing Day {day} Hook B as an Instagram Trial Reel A/B test...")
        ok_count, errors, skipped = _publish_all_variants(day, ig_trial=True, use_alt=True)
        skip_note = f" (skipped: {', '.join(skipped)})" if skipped else ""
        if errors:
            send_message(
                f"⚠️ Hook B Trial publish finished with errors ({ok_count} ok{skip_note}):\n" + "\n".join(errors)
            )
        else:
            send_message(f"✅ Published {ok_count} Day {day} Hook B Trial variant(s){skip_note}.")
            state["pending_day"] = None
            state["preview_sent_at"] = None
            state["use_alt_hook"] = False
            _save_state(state)
        return

    if clean_word in APPROVE_WORDS:
        use_alt = bool(state.get("use_alt_hook", False))
        send_message(f"🚀 Approved Day {day}! Publishing all ready language variants now...")
        ok_count, errors, skipped = _publish_all_variants(day, ig_trial=False, use_alt=use_alt)
        skip_note = f" (skipped QA-failed: {', '.join(skipped)})" if skipped else ""
        if errors:
            send_message(
                f"⚠️ Day {day} publish finished with errors ({ok_count} ok{skip_note}):\n" + "\n".join(errors)
            )
        else:
            if skipped:
                send_message(f"✅ Published Day {day}: {ok_count} ok{skip_note}.")
            state["pending_day"] = None
            state["preview_sent_at"] = None
            state["use_alt_hook"] = False
            _save_state(state)
        return

    print(f"[TG] Revision requested for Day {day}: {latest_cmd}")
    for meta_path in _day_variant_files(day):
        data = _read_json(meta_path)
        data["_feedback"] = latest_cmd
        data["_revised"] = True
        data.pop("_render_failed", None)
        _write_json(meta_path, data)

    send_message(f"✏️ Got your edit for Day {day}: \"{latest_cmd}\"\nRegenerating scripts and videos now...")
    subprocess.run([sys.executable, "make_script.py", "--day", str(day), "--revise"], check=True)
    ok_rev, failed_rev = _render_variants_isolated(day, use_alt=False)
    if ok_rev == 0:
        send_message(f"⚠️ Revised render failed for all variants of Day {day} ({', '.join(failed_rev)}).")
        return
    send_video_for_approval(day, use_alt=False)
    set_pending_day(day, use_alt=False)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=["resolve_workflow", "send_video_for_approval", "poll_updates", "set_pending"],
    )
    parser.add_argument("day", type=int, nargs="?")
    parser.add_argument("--use-alt-hook", action="store_true")
    args = parser.parse_args()

    if args.action == "resolve_workflow":
        resolve_workflow()
    elif args.action == "send_video_for_approval":
        if args.day is None:
            raise ValueError("Day argument required for send_video_for_approval")
        send_video_for_approval(args.day, use_alt=args.use_alt_hook)
        set_pending_day(args.day, use_alt=args.use_alt_hook)
    elif args.action == "set_pending":
        if args.day is None:
            raise ValueError("Day argument required for set_pending")
        set_pending_day(args.day, use_alt=args.use_alt_hook if args.use_alt_hook else None)
    elif args.action == "poll_updates":
        poll_updates()


if __name__ == "__main__":
    main()

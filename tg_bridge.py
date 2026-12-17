import argparse
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
STATE_PATH = OUT_DIR / "tg_state.json"
OUT_DIR.mkdir(parents=True, exist_ok=True)

APPROVE_WORDS = {"ok", "okay", "k", "approve", "approved", "yes", "y", "publish", "post", "go"}
STATS_WORDS = {"stats", "stat", "views", "analytics", "report", "metrics"}
UPGRADE_WORDS = {"upgrade", "optimize", "strategy", "audience", "best"}
ALT_WORDS = {"alt", "hookb", "swap"}
AB_WORDS = {"ab", "trial"}
COMMENTS_WORDS = {"comments", "comment", "replies"}
GRAPH_VER = os.environ.get("META_GRAPH_VER", "v22.0").strip() or "v22.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VER}"


def _day_variant_files(day: int) -> list[Path]:
    variants = sorted(OUT_DIR.glob(f"day{day}_*.json"))
    if not variants and (OUT_DIR / f"day{day}.json").exists():
        variants = [OUT_DIR / f"day{day}.json"]
    return variants


def resolve_workflow():
    event_name = (os.getenv("EVENT_NAME") or "").strip()
    manual_mode = (os.getenv("MANUAL_MODE") or "").strip()
    manual_day = (os.getenv("MANUAL_DAY") or "").strip()

    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    now_ist = datetime.datetime.now(ist)
    today_str = now_ist.strftime("%Y-%m-%d")

    days = {}
    generated_today = False
    today_day = None
    for p in glob.glob(str(OUT_DIR / "day*.json")):
        m = re.search(r"day(\d+)(?:_[a-z]+)?\.json$", p)
        if m:
            d = int(m.group(1))
            try:
                data = json.load(open(p, encoding="utf-8"))
            except Exception:
                data = {}
            pub = bool(data.get("_published"))
            days[d] = days.get(d, True) and pub if d in days else pub
            if data.get("_generated_date") == today_str or (data.get("_published_at") or "").startswith(today_str):
                generated_today = True
                today_day = d

    next_new_day = (max(days) + 1) if days else 1
    state = _load_state()
    pending_day = state.get("pending_day")

    if manual_day:
        day = int(manual_day)
    elif event_name == "workflow_dispatch":
        if manual_mode in {"publish", "revise"} and pending_day:
            day = int(pending_day)
        elif generated_today and today_day and not days.get(today_day, False):
            day = today_day
        else:
            day = next_new_day
    else:
        past_peak_trigger = (now_ist.hour > 17) or (now_ist.hour == 17 and now_ist.minute >= 25)
        if past_peak_trigger and not generated_today:
            day = next_new_day
        elif pending_day:
            day = int(pending_day)
        elif generated_today and today_day:
            day = today_day
        else:
            day = next_new_day

    if event_name == "workflow_dispatch":
        mode = manual_mode or "preview"
    else:
        past_peak_trigger = (now_ist.hour > 17) or (now_ist.hour == 17 and now_ist.minute >= 25)
        has_pending_preview = bool(_day_variant_files(day)) and not days.get(day, False)
        if past_peak_trigger and not generated_today and not has_pending_preview:
            mode = "preview"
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
    try:
        requests.post(
            f"{_tg_base()}/sendMessage",
            data={"chat_id": _chat_id(), "text": text[:4000], "disable_web_page_preview": "true"},
            timeout=20,
        )
    except Exception as e:
        print(f"[TG] sendMessage warning: {e}")


def _prepare_tg_preview_mp4(video_path: Path) -> Path:
    """Ensure preview video is safely under Telegram's 50 MB limit."""
    if video_path.stat().st_size <= 42_000_000:
        return video_path
    compact = Path(tempfile.gettempdir()) / f"tg_{video_path.name}"
    res = subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(video_path),
            "-vf", "scale=720:1280:force_original_aspect_ratio=decrease,fps=30,format=yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
            str(compact),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if res.returncode == 0 and compact.exists() and compact.stat().st_size > 50_000:
        return compact
    return video_path


def format_scorecard(data: dict) -> str:
    qa = data.get("qa_report") or {}
    hook_arch = data.get("hook_archetype") or "classic"
    runtime_s = data.get("actual_duration_sec") or data.get("est_runtime_sec") or "?"
    word_cnt = data.get("word_count") or sum(len(b.get("narration", "").split()) for b in (data.get("beats") or []))
    qa_status = "PASS" if qa.get("passed", True) else "FAIL"
    sfx_txt = f"Active ({qa.get('sfx_cues', 0)} cues)" if qa.get("sfx_active") else "Off"
    broll_score = qa.get("broll_match_score", "?")
    cta_type = data.get("cta_type") or "standard"
    sync_mode = qa.get("word_sync_mode") or "standard"
    return (
        f"Hook: {hook_arch} | Runtime: {runtime_s}s ({word_cnt}w)\n"
        f"QA: {qa_status} ({qa.get('mean_volume_db', '?')}dB) | SFX: {sfx_txt} | B-Roll: {broll_score}/10\n"
        f"Sync: {sync_mode} | CTA: {cta_type}"
    )


def send_video_for_approval(day: int):
    variants = _day_variant_files(day)
    if not variants:
        raise FileNotFoundError(f"No metadata files found for Day {day}")

    hours_limit = float(os.environ.get("AUTO_PUBLISH_HOURS", "1.5") or "1.5")
    mins_limit = int(round(hours_limit * 60))

    for idx, meta_path in enumerate(variants):
        data = json.load(open(meta_path, encoding="utf-8"))
        lang_code = str(data.get("lang") or "en").lower()
        lang_name = data.get("lang_name") or ("English" if lang_code == "en" else lang_code.upper())
        video_path = OUT_DIR / f"day{day}_{lang_code}.mp4"
        if not video_path.exists():
            video_path = OUT_DIR / f"day{day}.mp4"
        if not video_path.exists():
            raise FileNotFoundError(f"Missing video file {video_path}")

        send_path = _prepare_tg_preview_mp4(video_path)
        title = data.get("yt_title") or data.get("title") or f"Day {day}"
        ig_tags = data.get("ig_hashtags") or data.get("researched_hashtags") or []
        tags_preview = " ".join(ig_tags[:5])
        narration = " ".join(b.get("narration", "").strip() for b in data.get("beats", []) if b.get("narration"))
        scorecard = format_scorecard(data)
        has_alt = bool(data.get("alt_hook_narration") or (data.get("alt_hook") or {}).get("narration"))

        alt_hint = ", *alt* (Hook B), *ab* (IG Trial)" if has_alt else ""
        footer = (
            f"\n\nReply *ok* to publish ALL {len(variants)} videos (auto in {mins_limit}m){alt_hint}, *stats*, or edit text."
            if idx == len(variants) - 1
            else ""
        )

        caption = (
            f"🎬 *Day {day} [{lang_name}]* — {title}\n"
            f"{scorecard}\n"
            f"IG Tags ({len(ig_tags)}): {tags_preview}\n\n"
            f"{narration[:360]}{footer}"
        )[:1020]

        with open(send_path, "rb") as vf:
            res = requests.post(
                f"{_tg_base()}/sendVideo",
                data={"chat_id": _chat_id(), "caption": caption, "parse_mode": "Markdown"},
                files={"video": (video_path.name, vf, "video/mp4")},
                timeout=180,
            )
        if not res.ok:
            print(f"[TG] sendVideo failed ({res.status_code}): {res.text[:300]} — falling back to text.")
            send_message(caption.replace("*", ""))


def _load_state() -> dict:
    if STATE_PATH.exists():
        try:
            st = json.load(open(STATE_PATH, encoding="utf-8"))
            st.setdefault("notified_comment_ids", [])
            return st
        except Exception:
            pass
    return {"last_update_id": 0, "pending_day": None, "preview_sent_at": None, "notified_comment_ids": []}


def _save_state(state: dict):
    if len(state.get("notified_comment_ids") or []) > 150:
        state["notified_comment_ids"] = state["notified_comment_ids"][-100:]
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _find_pending_day(state: dict) -> int | None:
    if state.get("pending_day"):
        d_num = int(state["pending_day"])
        for p in _day_variant_files(d_num):
            d = json.load(open(p, encoding="utf-8"))
            if not d.get("_published"):
                return d_num

    candidates = []
    for p in sorted(OUT_DIR.glob("day*.json")):
        try:
            d = json.load(open(p, encoding="utf-8"))
            if "day" in d and not d.get("_published"):
                candidates.append(int(d["day"]))
        except Exception:
            continue
    return max(candidates) if candidates else None


def _publish_all_variants(day: int):
    variants = _day_variant_files(day)
    for meta_path in variants:
        data = json.load(open(meta_path, encoding="utf-8"))
        if data.get("_published"):
            continue
        lang_code = str(data.get("lang") or "en").lower()
        video_path = OUT_DIR / f"day{day}_{lang_code}.mp4"
        if not video_path.exists():
            subprocess.run([sys.executable, "make_video.py", "--day", str(day), "--lang", lang_code], check=True)

        if "_" in meta_path.stem:
            subprocess.run([sys.executable, "publish_all.py", "--day", str(day), "--lang", lang_code], check=True)
        else:
            subprocess.run([sys.executable, "publish_all.py", "--day", str(day)], check=True)


def _swap_to_alt_hook(day: int) -> bool:
    swapped_any = False
    for meta_path in _day_variant_files(day):
        data = json.load(open(meta_path, encoding="utf-8"))
        alt = data.get("alt_hook") or {}
        alt_narr = (alt.get("narration") or data.get("alt_hook_narration") or "").strip()
        beats = data.get("beats") or []
        if not alt_narr or not beats:
            continue
        if not data.get("_primary_hook_backup"):
            data["_primary_hook_backup"] = {
                "narration": beats[0].get("narration", ""),
                "pov_badge": data.get("pov_badge", ""),
                "stock_query": beats[0].get("stock_query", ""),
                "hook_archetype": data.get("hook_archetype", ""),
            }
        beats[0]["narration"] = alt_narr
        if alt.get("stock_query") or data.get("alt_stock_query"):
            beats[0]["stock_query"] = alt.get("stock_query") or data.get("alt_stock_query")
        if alt.get("pov_badge") or data.get("alt_pov_badge"):
            data["pov_badge"] = alt.get("pov_badge") or data.get("alt_pov_badge")
        if alt.get("hook_archetype"):
            data["hook_archetype"] = alt["hook_archetype"]
        data["_using_alt_hook"] = True
        meta_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        swapped_any = True
    return swapped_any


def _poll_early_comments(state: dict, manual_trigger: bool = False):
    """Forward up to 3 fresh comments on posts published within the last 2.5 hours."""
    if os.environ.get("EARLY_COMMENT_ALERTS", "1").strip() == "0" and not manual_trigger:
        return
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    seen_ids = set(state.get("notified_comment_ids") or [])
    alerts = []

    yt_key = (os.environ.get("YOUTUBE_API_KEY") or os.environ.get("GEMINI_API_KEY") or "").strip()
    meta_tok = os.environ.get("META_ACCESS_TOKEN", "").strip()

    for p in sorted(OUT_DIR.glob("day*.json"), reverse=True):
        try:
            d = json.load(open(p, encoding="utf-8"))
            pub_ts = d.get("_published_at")
            if not pub_ts:
                continue
            dt = datetime.datetime.fromisoformat(str(pub_ts).replace("Z", "+00:00"))
            age_h = (now_utc - dt).total_seconds() / 3600.0
            if not manual_trigger and (age_h < 0 or age_h > 2.5):
                continue
            label = f"Day {d.get('day')} [{str(d.get('lang', 'en')).upper()}]"

            yt_id = d.get("yt_video_id")
            if yt_id and yt_key:
                r = requests.get(
                    "https://www.googleapis.com/youtube/v3/commentThreads",
                    params={"part": "snippet", "videoId": yt_id, "maxResults": 3, "order": "time", "key": yt_key},
                    timeout=10,
                )
                if r.ok:
                    for it in r.json().get("items") or []:
                        cid = f"yt_{it.get('id')}"
                        if cid in seen_ids:
                            continue
                        sn = ((it.get("snippet") or {}).get("topLevelComment") or {}).get("snippet") or {}
                        alerts.append((cid, f"💬 YT {label} — {sn.get('authorDisplayName', 'Viewer')}: {sn.get('textOriginal', '')[:160]}"))

            ig_id = d.get("ig_media_id")
            if ig_id and meta_tok:
                r = requests.get(
                    f"{GRAPH_BASE}/{ig_id}/comments",
                    params={"fields": "id,text,username", "limit": 3, "access_token": meta_tok},
                    timeout=10,
                )
                if r.ok:
                    for it in r.json().get("data") or []:
                        cid = f"ig_{it.get('id')}"
                        if cid in seen_ids:
                            continue
                        alerts.append((cid, f"💬 IG {label} — @{it.get('username', 'user')}: {it.get('text', '')[:160]}"))

            fb_id = d.get("fb_reel_id")
            if fb_id and meta_tok:
                r = requests.get(
                    f"{GRAPH_BASE}/{fb_id}/comments",
                    params={"fields": "id,message,from", "limit": 3, "access_token": meta_tok},
                    timeout=10,
                )
                if r.ok:
                    for it in r.json().get("data") or []:
                        cid = f"fb_{it.get('id')}"
                        if cid in seen_ids:
                            continue
                        who = ((it.get("from") or {}).get("name")) or "Viewer"
                        alerts.append((cid, f"💬 FB {label} — {who}: {it.get('message', '')[:160]}"))
        except Exception:
            continue

    if alerts:
        top3 = alerts[:3]
        for cid, _ in top3:
            state.setdefault("notified_comment_ids", []).append(cid)
        _save_state(state)
        send_message("⚡ Early Comment Alert (reply fast to boost 2h window):\n\n" + "\n".join(txt for _, txt in top3))
    elif manual_trigger:
        send_message("💬 No new comments found on recent posts.")


def _should_auto_publish(state: dict) -> bool:
    hours_limit = float(os.environ.get("AUTO_PUBLISH_HOURS", "1.5") or "1.5")
    sent_ts = state.get("preview_sent_at")
    if not sent_ts:
        return False
    try:
        dt = datetime.datetime.fromisoformat(str(sent_ts).replace("Z", "+00:00"))
        elapsed_h = (datetime.datetime.now(datetime.timezone.utc) - dt).total_seconds() / 3600.0
        return elapsed_h >= hours_limit
    except Exception:
        return False


def poll_updates():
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
        uid = upd.get("update_id", 0)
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
        _poll_early_comments(state, manual_trigger=False)
        day = _find_pending_day(state)
        if day is not None and _should_auto_publish(state):
            print(f"[TG] Auto-publishing Day {day} at peak hour.")
            send_message(f"🚀 Peak Hour Auto-Publish: Publishing Day {day} videos now!")
            _publish_all_variants(day)
            state["pending_day"] = None
            state["preview_sent_at"] = None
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
        _poll_early_comments(state, manual_trigger=True)
        return

    day = _find_pending_day(state)
    if day is None:
        print(f"[TG] Received '{latest_cmd}', but no unpublished day is waiting for approval.")
        return

    if clean_word in ALT_WORDS:
        if _swap_to_alt_hook(day):
            send_message(f"🔀 Swapped Day {day} to Hook B! Re-rendering preview...")
            subprocess.run([sys.executable, "make_video.py", "--day", str(day), "--lang", "all"], check=True)
            send_video_for_approval(day)
            set_pending_day(day)
        else:
            send_message(f"⚠️ No alternate Hook B found for Day {day}.")
        return

    if clean_word in AB_WORDS:
        send_message(f"🧪 Rendering Day {day} Hook B & publishing as Instagram Trial Reel...")
        subprocess.run([sys.executable, "make_video.py", "--day", str(day), "--lang", "en", "--use-alt-hook"], check=True)
        subprocess.run([sys.executable, "publish_all.py", "--day", str(day), "--lang", "en", "--ig-trial"], check=True)
        return

    if clean_word in APPROVE_WORDS:
        print(f"[TG] Approved Day {day} via '{latest_cmd}'. Publishing...")
        send_message(f"🚀 Approved Day {day}! Publishing to YouTube, Instagram, and Facebook...")
        _publish_all_variants(day)
        state["pending_day"] = None
        state["preview_sent_at"] = None
        _save_state(state)
    else:
        print(f"[TG] Revision requested for Day {day}: {latest_cmd}")
        for meta_path in _day_variant_files(day):
            data = json.load(open(meta_path, encoding="utf-8"))
            data["_feedback"] = latest_cmd
            data["_revised"] = True
            meta_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

        send_message(f"✏️ Got your edit for Day {day}: \"{latest_cmd}\"\nRegenerating scripts and videos now...")
        subprocess.run([sys.executable, "make_script.py", "--day", str(day), "--revise"], check=True)
        subprocess.run([sys.executable, "make_video.py", "--day", str(day), "--lang", "all"], check=True)
        send_video_for_approval(day)
        set_pending_day(day)


def set_pending_day(day: int):
    state = _load_state()
    state["pending_day"] = day
    state["preview_sent_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _save_state(state)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=["resolve_workflow", "send_video_for_approval", "poll_updates", "set_pending"],
    )
    parser.add_argument("day", type=int, nargs="?")
    args = parser.parse_args()

    if args.action == "resolve_workflow":
        resolve_workflow()
    elif args.action == "send_video_for_approval":
        if args.day is None:
            raise ValueError("Day argument required for send_video_for_approval")
        set_pending_day(args.day)
        send_video_for_approval(args.day)
    elif args.action == "set_pending":
        if args.day is None:
            raise ValueError("Day argument required for set_pending")
        set_pending_day(args.day)
    elif args.action == "poll_updates":
        poll_updates()


if __name__ == "__main__":
    main()

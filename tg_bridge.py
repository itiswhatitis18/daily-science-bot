import argparse
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
STATE_PATH = OUT_DIR / "tg_state.json"
OUT_DIR.mkdir(parents=True, exist_ok=True)

APPROVE_WORDS = {"ok", "okay", "k", "approve", "approved", "yes", "y", "publish", "post", "go"}
STATS_WORDS = {"stats", "stat", "views", "analytics", "report", "metrics"}
UPGRADE_WORDS = {"upgrade", "optimize", "strategy", "audience", "best"}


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
        # Scheduled cron: trigger peak preview at 17:25 IST (5:25 PM IST)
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
    import requests
    try:
        requests.post(
            f"{_tg_base()}/sendMessage",
            data={"chat_id": _chat_id(), "text": text, "disable_web_page_preview": "true"},
            timeout=20,
        )
    except Exception as e:
        print(f"[TG] sendMessage warning: {e}")


def _prepare_tg_preview_mp4(video_path: Path) -> Path:
    """Ensure preview video is safely under Telegram's 50 MB limit."""
    if video_path.stat().st_size <= 42_000_000:
        return video_path
    compact = Path(f"/tmp/tg_{video_path.name}")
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


def send_video_for_approval(day: int):
    import requests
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
        topic = data.get("topic", "")
        rationale = data.get("viewership_rationale", "")
        tags_preview = " ".join((data.get("researched_hashtags") or [])[:8])
        narration = " ".join(b.get("narration", "").strip() for b in data.get("beats", []) if b.get("narration"))

        footer = (
            f"\n\nReply *ok* to publish ALL {len(variants)} videos now (auto-publishes at peak hour in {mins_limit}m), *stats* for leaderboard, or send *edit instructions*."
            if idx == len(variants) - 1
            else ""
        )

        caption = (
            f"🎬 *Day {day} [{lang_name}]* — {title}\n"
            f"Topic: {topic}"
            + (f"\nAudience Match: {rationale}" if rationale else "")
            + f"\nTags ({len(data.get('researched_hashtags') or [])}): {tags_preview}\n\n"
            f"{narration[:460]}{footer}"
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
            return json.load(open(STATE_PATH, encoding="utf-8"))
        except Exception:
            pass
    return {"last_update_id": 0, "pending_day": None, "preview_sent_at": None}


def _save_state(state: dict):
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

        legacy_json = OUT_DIR / f"day{day}.json"
        legacy_mp4 = OUT_DIR / f"day{day}.mp4"
        shutil.copy2(meta_path, legacy_json)
        shutil.copy2(video_path, legacy_mp4)

        subprocess.run([sys.executable, "publish_all.py", "--day", str(day)], check=True)
        shutil.copy2(legacy_json, meta_path)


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
        day = _find_pending_day(state)
        if day is not None and _should_auto_publish(state):
            print(f"[TG] Auto-publishing Day {day} at peak hour.")
            send_message(f"🚀 Peak Hour Auto-Publish: Publishing Day {day} multilingual videos now!")
            _publish_all_variants(day)
            state["pending_day"] = None
            state["preview_sent_at"] = None
            _save_state(state)
        else:
            print("[TG] No new Telegram replies.")
        return

    clean_word = latest_cmd.lower().strip(".,!?/ ")
    if clean_word in STATS_WORDS:
        print("[TG] 1-week stats status requested via Telegram.")
        subprocess.run([sys.executable, "analytics_feedback.py", "--mode", "status"], check=True)
        return

    if clean_word in UPGRADE_WORDS:
        print("[TG] 1-week strategy upgrade forced via Telegram.")
        subprocess.run([sys.executable, "analytics_feedback.py", "--mode", "force"], check=True)
        return

    day = _find_pending_day(state)
    if day is None:
        print(f"[TG] Received '{latest_cmd}', but no unpublished day is waiting for approval.")
        return

    if clean_word in APPROVE_WORDS:
        print(f"[TG] Approved Day {day} via '{latest_cmd}'. Publishing all language variants...")
        send_message(f"🚀 Approved Day {day}! Publishing all language variants to YouTube, Instagram, and Facebook...")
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
    

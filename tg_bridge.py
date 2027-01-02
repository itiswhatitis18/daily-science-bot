"""Slot-aware Telegram bridge, approval queue, artifact reuse, and pure-stdlib workflow gate for Mr.bot v3."""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

from mrbot_utils import (
    IST,
    extract_canonical_scorecard,
    find_today_finance_day,
    find_today_science_day,
    iter_all_item_jsons,
    next_finance_day,
    next_science_day,
    now_ist,
    now_utc,
    parse_iso_utc,
    read_json,
    today_ist_str,
    write_json,
)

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

# Exact 14 peak-hour UTC crons for 3 videos/day + afternoon TG polls
CRON_MORNING_PREVIEW = "5 3 * * *"      # 08:35 IST
CRON_MORNING_POLL_1 = "25 3 * * *"      # 08:55 IST
CRON_MORNING_POLL_2 = "40 3 * * *"      # 09:10 IST
CRON_MORNING_AUTOPUB = "50 3 * * *"     # 09:20 IST
CRON_MORNING_FOLLOWUP = "20 4 * * *"    # 09:50 IST
CRON_MIDDAY_PREVIEW = "5 7 * * *"       # 12:35 IST
CRON_MIDDAY_AUTOPUB = "50 7 * * *"      # 13:20 IST
CRON_AFTERNOON_POLL_1 = "35 8 * * *"    # 14:05 IST
CRON_AFTERNOON_POLL_2 = "5 10 * * *"    # 15:35 IST
CRON_SERIES_PREVIEW = "5 13 * * *"      # 18:35 IST
CRON_SERIES_RETRY = "35 13 * * *"       # 19:05 IST
CRON_SERIES_POLL = "5 14 * * *"         # 19:35 IST
CRON_SERIES_AUTOPUB = "35 14 * * *"     # 20:05 IST
CRON_SERIES_FOLLOWUP = "5 15 * * *"     # 20:35 IST
CRON_SCIENCE_EVENING = "30 11 * * *"    # 17:00 IST
CRON_MUSIC_DROP = "5 14 * * *"          # 19:35 IST
CRON_DAILY_DIGEST = "0 16 * * *"        # 21:30 IST
CRON_WEEKLY_ANALYSIS = "30 16 * * *"    # 22:00 IST Daily (+ Sunday tags)

# Legacy crons kept for anti-deadlock compatibility
DAILY_PREVIEW_CRONS = {
    CRON_MORNING_PREVIEW,
    CRON_MIDDAY_PREVIEW,
    CRON_SERIES_PREVIEW,
    "0 12 * * *",
    "5 12 * * *",
    "35 12 * * *",
}


def _read_json(path: Path) -> dict:
    return read_json(path)


def _write_json(path: Path, payload: dict):
    write_json(path, payload)


def _is_variant_settled(data: dict) -> bool:
    return bool(data.get("_published") or data.get("_render_failed"))


def _slot_auto_publish_hours(slot: str) -> float:
    if slot == "finance_midday":
        raw = os.environ.get("FINANCE_AUTO_PUBLISH_HOURS", "0.75")
        fallback = 0.75
    elif slot in {"science_morning", "science_midday"}:
        raw = os.environ.get("SCIENCE_AUTO_PUBLISH_HOURS", "0.75")
        fallback = 0.75
    else:
        raw = os.environ.get("AUTO_PUBLISH_HOURS", "1.5")
        fallback = 1.5
    try:
        return float(raw or fallback)
    except ValueError:
        return fallback


def _auto_publish_hours() -> float:
    return _slot_auto_publish_hours("night_series")


def _flag_enabled(name: str, default: bool = True) -> bool:
    val = os.environ.get(name, "true" if default else "false").strip().lower()
    return val not in {"0", "false", "no", "off"}


def _load_state() -> dict:
    data = _read_json(STATE_PATH) if STATE_PATH.exists() else {}
    pq = data.get("pending_queue")
    if not isinstance(pq, dict):
        pq = {}
    return {
        "last_update_id": int(data.get("last_update_id") or 0),
        "pending_day": data.get("pending_day"),
        "preview_sent_at": data.get("preview_sent_at"),
        "seen_comment_ids": list(data.get("seen_comment_ids") or [])[-250:],
        "use_alt_hook": bool(data.get("use_alt_hook", False)),
        "pending_queue": pq,
    }


def _save_state(state: dict):
    state["seen_comment_ids"] = list(state.get("seen_comment_ids") or [])[-250:]
    _write_json(STATE_PATH, state)


def _day_variant_files(day: int, out_dir: Path | None = None) -> list[Path]:
    target = out_dir or OUT_DIR
    sci = sorted(target.glob(f"sci_day{day}_*.json"))
    if sci:
        return sci
    pat = re.compile(rf"^day{day}_[a-z]{{2,3}}(?:-[a-z]{{2,4}})?\.json$", re.IGNORECASE)
    variants = sorted(p for p in target.glob(f"day{day}_*.json") if pat.match(p.name))
    if not variants and (target / f"day{day}.json").exists():
        variants = [target / f"day{day}.json"]
    return variants


def _is_day_published(day: int) -> bool:
    variants = _day_variant_files(day)
    if not variants:
        return False
    return all(_is_variant_settled(_read_json(p)) for p in variants)


def _has_series_preview_today(state: dict, today_str: str, month_key: str = "", ep: int = 0) -> bool:
    """Retry safety for 35 13 * * *: skip ONLY if today's night_series item already has preview_sent_at in pending_queue."""
    pq = state.get("pending_queue") or {}
    for item_id, entry in pq.items():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("slot") or "") != "night_series":
            continue
        sent_at = str(entry.get("preview_sent_at") or "").strip()
        if not sent_at:
            continue
        if month_key and ep > 0 and f"series_{month_key}_ep{ep:02d}" not in item_id:
            continue
        dt = parse_iso_utc(sent_at)
        if dt and dt.astimezone(IST).strftime("%Y-%m-%d") == today_str:
            return True
    return False


def _has_unread_tg_updates_stdlib(last_update_id: int) -> bool:
    """Pure stdlib read-only Telegram getUpdates probe (timeout=0) for Job 1 check."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    expected_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not (token and expected_chat):
        return False
    try:
        offset = int(last_update_id) + 1
        params = urllib.parse.urlencode({"offset": offset, "timeout": 0, "limit": 5})
        url = f"https://api.telegram.org/bot{token}/getUpdates?{params}"
        with urllib.request.urlopen(url, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        for upd in body.get("result") or []:
            msg = upd.get("message") or {}
            if str((msg.get("chat") or {}).get("id") or "") == expected_chat and (msg.get("text") or "").strip():
                return True
    except Exception as exc:
        print(f"[Check] Telegram stdlib probe warning: {exc}")
    return False


def _has_due_pending_items(state: dict, now_dt: datetime.datetime | None = None, slot_filter: str = "") -> bool:
    ref = now_dt or now_utc()
    series_manual = _flag_enabled("SERIES_REQUIRE_MANUAL_APPROVAL", True)
    pq = state.get("pending_queue") or {}
    for entry in pq.values():
        if not isinstance(entry, dict):
            continue
        entry_slot = str(entry.get("slot") or "")
        if slot_filter and entry_slot != slot_filter:
            continue
        if entry.get("status") in {"published", "blocked", "skipped", "blocked_review"}:
            continue
        if entry_slot == "night_series" and (series_manual or entry.get("auto_publish_enabled") is False):
            continue
        if entry.get("auto_publish_enabled") is False:
            continue
        if entry.get("waiting_for_quota"):
            return True
        pub_after = parse_iso_utc(entry.get("publish_after"))
        if pub_after and ref >= pub_after:
            return True
        if entry.get("publish_after") is None and entry_slot == "night_series":
            continue
        sent_at = parse_iso_utc(entry.get("preview_sent_at"))
        hrs = float(entry.get("auto_publish_hours") or _slot_auto_publish_hours(entry_slot))
        if sent_at and (ref - sent_at).total_seconds() / 3600.0 >= hrs:
            return True
    return False


def resolve_workflow_dict(env: dict | None = None) -> dict:
    """Compute slot, mode, day, needs_heavy, needs_render purely via stdlib (safe for Job 1 check)."""
    e = env if env is not None else os.environ
    event_name = str(e.get("EVENT_NAME") or "").strip()
    manual_mode = str(e.get("MANUAL_MODE") or "").strip().lower()
    manual_slot = str(e.get("MANUAL_SLOT") or "").strip().lower()
    manual_day = str(e.get("MANUAL_DAY") or "").strip()
    schedule_cron = str(e.get("SCHEDULE_CRON") or "").strip()
    season_override = str(e.get("SEASON_MONTH_OVERRIDE") or "").strip()
    ep_override = str(e.get("EPISODE_OVERRIDE") or "").strip()

    today_str = today_ist_str()
    state = _load_state()

    # Determine slot + mode
    slot = ""
    mode = "poll_tg"
    needs_heavy = False
    needs_render = False

    if event_name == "workflow_dispatch":
        chosen = manual_slot or manual_mode or "science_morning"
        if chosen in {"science_morning", "science_midday", "finance_midday", "night_series"}:
            slot = chosen
            mode = "preview"
            needs_heavy = True
            needs_render = True
        elif chosen == "music_drop":
            slot = "music_drop"
            mode = "music_drop"
            needs_heavy = True
            needs_render = True
        elif chosen in {"metrics_snapshot", "token_health"}:
            slot = chosen
            mode = chosen
            needs_heavy = True
            needs_render = True
        elif chosen == "dry_run_test":
            # Never pass empty --slot: default to science_morning unless season_month_override is set.
            slot = "night_series" if season_override else "science_morning"
            mode = "dry_run_test"
            needs_heavy = True
            needs_render = True
        elif chosen == "weekly_analysis":
            slot = "weekly_analysis"
            mode = "weekly_analysis"
            needs_heavy = True
            needs_render = False
        elif chosen == "week1_upgrade":
            slot = "week1_upgrade"
            mode = "week1_upgrade"
            needs_heavy = True
            needs_render = False
        elif chosen == "publish":
            slot = manual_slot if manual_slot in {"science_morning", "science_midday", "finance_midday", "night_series"} else "science_morning"
            mode = "publish"
            needs_heavy = True
            needs_render = False
        elif chosen == "revise":
            slot = manual_slot if manual_slot in {"science_morning", "science_midday", "finance_midday", "night_series"} else "science_morning"
            mode = "revise"
            needs_heavy = True
            needs_render = True
        else:
            slot = "poll_tg"
            mode = "poll_tg"
            needs_heavy = _has_unread_tg_updates_stdlib(state["last_update_id"]) or _has_due_pending_items(state)
            needs_render = False
    else:
        fin_enabled = str(e.get("DAILY_FINANCE_MIDDAY") if "DAILY_FINANCE_MIDDAY" in e else os.environ.get("DAILY_FINANCE_MIDDAY", "true")).strip().lower() not in {"0", "false", "no", "off"}
        sci_mid_enabled = str(e.get("DAILY_SCIENCE_MIDDAY") if "DAILY_SCIENCE_MIDDAY" in e else os.environ.get("DAILY_SCIENCE_MIDDAY", "true")).strip().lower() not in {"0", "false", "no", "off"}
        if schedule_cron == CRON_MORNING_PREVIEW:
            slot = "science_morning"
            if _flag_enabled("DAILY_SCIENCE_MORNING", True):
                mode = "preview"
                needs_heavy = True
                needs_render = True
            else:
                mode = "skip"
        elif schedule_cron == CRON_MIDDAY_PREVIEW:
            if fin_enabled:
                slot = "finance_midday"
                mode = "preview"
                needs_heavy = True
                needs_render = True
            elif sci_mid_enabled:
                slot = "science_midday"
                mode = "preview"
                needs_heavy = True
                needs_render = True
            else:
                slot = "finance_midday"
                mode = "skip"
        elif schedule_cron == CRON_SERIES_PREVIEW:
            slot = "night_series"
            if _flag_enabled("SERIES_MODE", True):
                mode = "preview"
                needs_heavy = True
                needs_render = True
            else:
                mode = "skip"
        elif schedule_cron == CRON_SERIES_RETRY:
            slot = "night_series"
            if _flag_enabled("SERIES_MODE", True) and not _has_series_preview_today(state, today_str):
                mode = "preview"
                needs_heavy = True
                needs_render = True
            else:
                mode = "poll_tg"
                needs_heavy = _has_unread_tg_updates_stdlib(state["last_update_id"]) or _has_due_pending_items(state)
        elif schedule_cron == CRON_MORNING_AUTOPUB:
            slot = "science_morning"
            mode = "publish_due"
            needs_heavy = _has_unread_tg_updates_stdlib(state["last_update_id"]) or _has_due_pending_items(state, slot_filter="science_morning")
        elif schedule_cron == CRON_MIDDAY_AUTOPUB:
            slot = "finance_midday" if fin_enabled else "science_midday"
            mode = "publish_due"
            needs_heavy = _has_unread_tg_updates_stdlib(state["last_update_id"]) or _has_due_pending_items(state, slot_filter=slot)
        elif schedule_cron == CRON_SERIES_AUTOPUB:
            slot = "night_series"
            mode = "publish_due"
            needs_heavy = _has_unread_tg_updates_stdlib(state["last_update_id"]) or _has_due_pending_items(state, slot_filter="night_series")
        elif schedule_cron == CRON_SCIENCE_EVENING:
            slot = "science_evening"
            mode = "preview"
            needs_heavy = True
            needs_render = True
        elif schedule_cron == CRON_MUSIC_DROP:
            slot = "music_drop"
            mode = "music_drop"
            needs_heavy = True
            needs_render = True
        elif schedule_cron == CRON_DAILY_DIGEST:
            slot = "digest"
            mode = "digest"
            needs_heavy = True
            needs_render = False
        elif schedule_cron in {CRON_WEEKLY_ANALYSIS, "30 16 * * 0"}:
            slot = "weekly_analysis"
            mode = "weekly_analysis"
            needs_heavy = True
            needs_render = False
        elif schedule_cron in {
            CRON_MORNING_POLL_1, CRON_MORNING_POLL_2, CRON_MORNING_FOLLOWUP,
            CRON_AFTERNOON_POLL_1, CRON_AFTERNOON_POLL_2,
            CRON_SERIES_POLL, CRON_SERIES_FOLLOWUP,
        }:
            slot = "poll_tg"
            mode = "poll_tg"
            needs_heavy = _has_unread_tg_updates_stdlib(state["last_update_id"]) or _has_due_pending_items(state)
        else:
            slot = "poll_tg"
            mode = "poll_tg"
            needs_heavy = _has_unread_tg_updates_stdlib(state["last_update_id"]) or _has_due_pending_items(state)

    if manual_day:
        day = int(manual_day)
    elif slot == "finance_midday":
        day = find_today_finance_day(OUT_DIR, today_str) or next_finance_day(OUT_DIR, today_str, reuse_today=True)
    elif slot == "science_midday":
        day = find_today_science_day(OUT_DIR, today_str) or next_science_day(OUT_DIR, today_str, reuse_today=True)
    else:
        day = next_science_day(OUT_DIR, today_str, reuse_today=True)

    return {
        "slot": slot or "science_morning",
        "mode": mode,
        "day": day,
        "needs_heavy": "GO" if needs_heavy else "SKIP",
        "needs_render": "GO" if needs_render else "SKIP",
        "season_month_override": season_override,
        "episode_override": ep_override,
    }


def resolve_workflow():
    res = resolve_workflow_dict()
    for k, v in res.items():
        print(f"{k}={v}")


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


def build_persistent_keyboard() -> dict:
    """Always-visible bottom ReplyKeyboardMarkup for owner Telegram chat (no parse_mode)."""
    return {
        "keyboard": [
            [{"text": "Edit Science AM"}, {"text": "Edit Science PM"}],
            [{"text": "Edit Finance"}, {"text": "Edit Music"}],
            [{"text": "Edit Night"}, {"text": "Edit All"}],
            [{"text": "Views"}, {"text": "Status"}, {"text": "Undo"}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
        "one_time_keyboard": False,
    }


def sync_tg_menu_commands() -> bool:
    """Non-fatal helper registering Telegram slash commands via setMyCommands."""
    import requests
    commands = [
        {"command": "change", "description": "Edit channel overrides"},
        {"command": "views", "description": "Daily 5-video views scoreboard"},
        {"command": "status", "description": "Channel token & pause status"},
        {"command": "music", "description": "Music queue status"},
        {"command": "undo", "description": "Undo last channel override"},
    ]
    try:
        r = requests.post(
            f"{_tg_base()}/setMyCommands",
            json={"commands": commands},
            timeout=15,
        )
        return bool(r.ok)
    except Exception as exc:
        print(f"[TG] setMyCommands warning: {exc}")
        return False


def format_status_summary(env: dict | None = None) -> str:
    """Plain-text status showing boolean set/missing ONLY (never secret values)."""
    e = env if env is not None else os.environ

    def _state(key: str) -> str:
        return "set" if str(e.get(key) or "").strip() else "missing"

    lines = [
        "Mr.bot Status (booleans only)",
        f"FINANCE_YT_REFRESH_TOKEN: {_state('FINANCE_YT_REFRESH_TOKEN')}",
        f"FINANCE_YT_CHANNEL_ID: {_state('FINANCE_YT_CHANNEL_ID')}",
        f"SERIES_YT_REFRESH_TOKEN: {_state('SERIES_YT_REFRESH_TOKEN')}",
        f"SERIES_YT_CHANNEL_ID: {_state('SERIES_YT_CHANNEL_ID')}",
        f"MUSIC_YT_REFRESH_TOKEN: {_state('MUSIC_YT_REFRESH_TOKEN')}",
        f"MUSIC_IG_USER_ID: {_state('MUSIC_IG_USER_ID')}",
        f"MUSIC_META_PAGE_ID: {_state('MUSIC_META_PAGE_ID')}",
        f"MUSIC_META_ACCESS_TOKEN: {_state('MUSIC_META_ACCESS_TOKEN')}",
    ]
    try:
        import channel_config
        paused_parts = []
        for ch in ("science", "science_evening", "finance", "music", "night"):
            ov = channel_config.get_effective_overrides(ch)
            paused_parts.append(f"{ch}={'paused' if ov.get('paused') else 'active'}")
        lines.append("Channels: " + ", ".join(paused_parts))
    except Exception as exc:
        lines.append(f"Channels: unavailable ({str(exc)[:40]})")
    return "\n".join(lines)[:3900]


def handle_persistent_button_text(
    text: str,
    chat_id: str,
    expected_chat: str | None = None,
    state_path: Path | None = None,
) -> tuple[bool, str]:
    """Handle always-visible bottom keyboard button taps with owner chat_id verification."""
    exp = str(expected_chat if expected_chat is not None else _chat_id()).strip()
    if str(chat_id).strip() != exp:
        print(f"[TG] Rejected unauthorized button tap from chat_id={chat_id}")
        return False, "unauthorized"

    t = (text or "").strip()
    edit_map = {
        "Edit Science AM": ("science", "Science AM (EN)"),
        "Edit Science PM": ("science_evening", "Science PM (Regional)"),
        "Edit Finance": ("finance", "Finance (YT-only)"),
        "Edit Music": ("music", "Music (fun_with_music)"),
        "Edit Night": ("night", "Night Series"),
        "Edit All": ("all", "All Channels"),
    }
    if t in edit_map:
        ch_key, ch_label = edit_map[t]
        import channel_config
        channel_config.save_tg_change_state(chat_id=chat_id, selected_channel=ch_key, path=state_path)
        send_message(
            f"Selected: {ch_label}. Send your change command now "
            "(I'll research it, apply safe overrides, and report the exact diff). "
            "Tap Undo anytime to revert."
        )
        return True, f"selected:{ch_key}"
    if t == "Undo":
        import channel_config
        ok, msg, _ = channel_config.revert_last_change()
        send_message(msg)
        return True, "undo" if ok else "undo_empty"
    if t in {"Views", "views", "digest"}:
        import analytics_feedback as af
        res = af.send_daily_5video_digest(send_tg=False)
        send_message(res.get("text") or "No digest data.")
        return True, "views"
    if t in {"Status", "status"}:
        send_message(format_status_summary())
        return True, "status"
    return False, "unhandled"


def send_message(text: str, reply_markup: dict | None = None):
    """Plain-text Telegram message (NO parse_mode so underscores/regional tags are always safe)."""
    import requests
    clean = (text or "").replace("*", "")
    chunks = [clean[i:i + MAX_TG_MSG] for i in range(0, len(clean), MAX_TG_MSG)] or [""]
    effective_markup = reply_markup if reply_markup is not None else build_persistent_keyboard()
    for idx, chunk in enumerate(chunks):
        try:
            data = {"chat_id": _chat_id(), "text": chunk, "disable_web_page_preview": "true"}
            if effective_markup and idx == len(chunks) - 1:
                data["reply_markup"] = json.dumps(effective_markup)
            r = requests.post(
                f"{_tg_base()}/sendMessage",
                data=data,
                timeout=20,
            )
            if not r.ok:
                print(f"[TG] sendMessage failed ({r.status_code}): {r.text[:250]}")
        except Exception as e:
            print(f"[TG] sendMessage warning: {e}")


def answer_callback_query(callback_query_id: str, text: str = ""):
    import requests
    if not callback_query_id:
        return
    try:
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = str(text)[:180]
        requests.post(f"{_tg_base()}/answerCallbackQuery", data=payload, timeout=10)
    except Exception as exc:
        print(f"[TG] answerCallbackQuery warning: {exc}")


def build_channel_change_keyboard() -> dict:
    """Return InlineKeyboardMarkup for interactive channel-change selection (all callback_data <= 64 bytes)."""
    return {
        "inline_keyboard": [
            [
                {"text": "Science (morning)", "callback_data": "chg:science"},
                {"text": "Finance (midday)", "callback_data": "chg:finance"},
            ],
            [
                {"text": "Night Series", "callback_data": "chg:night"},
                {"text": "Music (fun_with_music)", "callback_data": "chg:music"},
            ],
            [
                {"text": "All Channels", "callback_data": "chg:all"},
                {"text": "View Overrides", "callback_data": "chg:show"},
            ],
            [
                {"text": "Undo Last", "callback_data": "chg:undo:last"},
                {"text": "Cancel", "callback_data": "chg:cancel"},
            ],
        ]
    }


def build_undo_keyboard(channel: str) -> dict:
    ch = str(channel or "last")[:32]
    return {
        "inline_keyboard": [
            [
                {"text": "Undo Change", "callback_data": f"chg:undo:{ch}"},
                {"text": "Another Change", "callback_data": "chg:menu"},
            ]
        ]
    }


def handle_callback_query(cb: dict, expected_chat: str) -> tuple[bool, str]:
    """Process an inline-keyboard callback_query with strict owner chat_id authorization."""
    import channel_config

    cb_id = str(cb.get("id") or "")
    msg = cb.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id") or "")
    data = str(cb.get("data") or "").strip()

    if chat_id != str(expected_chat):
        print(f"[TG] Rejected unauthorized callback_query from chat_id={chat_id}")
        return False, "unauthorized"

    answer_callback_query(cb_id)

    if data == "chg:menu":
        send_message("Which channel do you want to modify?", reply_markup=build_channel_change_keyboard())
        return True, "menu"
    if data == "chg:cancel":
        channel_config.clear_tg_change_state()
        send_message("Channel change cancelled.")
        return True, "cancel"
    if data == "chg:show":
        store = channel_config.load_overrides_store()
        lines = ["Active Channel Overrides:"]
        for ch_name, ov in (store.get("channels") or {}).items():
            lines.append(f"- {ch_name}: {json.dumps(ov)}" if ov else f"- {ch_name}: (default)")
        send_message("\n".join(lines)[:MAX_TG_MSG])
        return True, "show"
    if data.startswith("chg:undo:"):
        target = data.split(":", 2)[2]
        _ok, msg_txt, _rev = channel_config.revert_last_change(None if target == "last" else target)
        send_message(msg_txt)
        return True, "undo"
    if data.startswith("chg:pause:"):
        target = data.split(":", 2)[2]
        entry = channel_config.apply_validated_overrides(target, {"paused": True}, user_prompt="button pause")
        send_message(channel_config.format_change_summary(entry), reply_markup=build_undo_keyboard(target))
        return True, "pause"
    if data.startswith("chg:"):
        selected = data.split(":", 1)[1]
        if selected in channel_config.CANONICAL_CHANNELS:
            pending = channel_config.load_tg_change_state()
            pending_prompt = str((pending or {}).get("pending_prompt") or "").strip()
            if pending_prompt:
                _entry, summary = channel_config.research_and_apply_change(selected, pending_prompt)
                channel_config.clear_tg_change_state()
                send_message(summary, reply_markup=build_undo_keyboard(selected))
                return True, f"applied:{selected}"
            channel_config.save_tg_change_state(chat_id, selected)
            display = channel_config.CHANNEL_DISPLAY_NAMES.get(selected, selected)
            send_message(
                f"Got it - send your change request for {display} "
                f"(I will research it, apply safe settings, and report the diff)."
            )
            return True, f"selected:{selected}"
    return False, "unknown_callback"


MAX_TG_MUSIC_BYTES = 20 * 1024 * 1024
ALLOWED_MUSIC_EXTS = (".mp3", ".wav", ".m4a", ".lrc")


def _dispatch_music_drop(slug: str, repo: str | None = None, token: str | None = None) -> bool:
    """Trigger workflow_dispatch for slot=music_drop via GitHub API (best-effort)."""
    import requests
    gh_repo = (repo or os.environ.get("GITHUB_REPOSITORY") or "").strip()
    gh_token = (token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if not (gh_repo and gh_token):
        print("[TG] Skipping music_drop auto-dispatch: missing GITHUB_REPOSITORY/GITHUB_TOKEN.")
        return False
    url = f"https://api.github.com/repos/{gh_repo}/actions/workflows/daily_pipeline.yml/dispatches"
    try:
        r = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {gh_token}",
                "Accept": "application/vnd.github+json",
            },
            json={"ref": "main", "inputs": {"slot": "music_drop", "music_slug": slug, "music_action": "render_publish"}},
            timeout=15,
        )
        return r.status_code in (200, 204)
    except Exception as exc:
        print(f"[TG] music_drop dispatch warning: {exc}")
        return False


def _download_tg_file(file_id: str, dest_path: Path) -> bool:
    import requests
    r_info = requests.get(f"{_tg_base()}/getFile", params={"file_id": file_id}, timeout=20)
    r_info.raise_for_status()
    file_path = str((r_info.json().get("result") or {}).get("file_path") or "").strip()
    if not file_path:
        return False
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    dl_url = f"https://api.telegram.org/file/bot{token}/{file_path}"
    with requests.get(dl_url, stream=True, timeout=60) as resp:
        resp.raise_for_status()
        with open(dest_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    f.write(chunk)
    return dest_path.exists() and dest_path.stat().st_size > 0


def handle_music_media_upload(
    msg: dict,
    expected_chat: str,
    queue_dir: Path | None = None,
    downloader=None,
    uploader=None,
    dispatcher=None,
) -> tuple[bool, str]:
    """Handle Telegram audio/document uploads for music_drop with 20 MB guard and Release upload."""
    import channel_config
    import music_writer
    from tools import music_release

    chat_id = str((msg.get("chat") or {}).get("id") or "")
    if chat_id != str(expected_chat):
        print(f"[TG] Rejected unauthorized media upload from chat_id={chat_id}")
        return False, "unauthorized"

    caption = str(msg.get("caption") or "").strip()
    m_cap = re.match(r"^music\s+(?:(lrc)\s+)?([a-zA-Z0-9._-]+)$", caption, re.IGNORECASE)
    if not m_cap:
        return False, "not_music_caption"
    is_lrc_hint = bool(m_cap.group(1))
    slug = m_cap.group(2).strip()

    media = msg.get("audio") or msg.get("document") or {}
    file_id = str(media.get("file_id") or "").strip()
    file_name = str(media.get("file_name") or ("lyrics.lrc" if is_lrc_hint else "audio.mp3")).strip()
    file_size = int(media.get("file_size") or 0)
    ext = Path(file_name).suffix.lower()
    if ext not in ALLOWED_MUSIC_EXTS:
        send_message(f"Unsupported file extension '{ext}'. Allowed: {', '.join(ALLOWED_MUSIC_EXTS)}")
        return False, "unsupported_ext"

    tag = music_release.safe_release_tag(slug)
    if file_size > MAX_TG_MUSIC_BYTES:
        send_message(
            f"File exceeds Telegram Bot API 20 MB limit ({file_size // (1024 * 1024)} MB). "
            f"Upload {file_name} manually to GitHub Release tag '{tag}'."
        )
        return False, "file_too_large"

    qd = queue_dir or (OUT_DIR / "music_queue")
    meta_path = qd / f"{slug}.json"
    dl_fn = downloader or _download_tg_file
    up_fn = uploader or music_release.upload_audio_to_release
    disp_fn = dispatcher or _dispatch_music_drop

    with tempfile.TemporaryDirectory() as td:
        tmp_file = Path(td) / file_name
        if not file_id or not dl_fn(file_id, tmp_file):
            send_message(f"Failed to download {file_name} from Telegram for '{slug}'.")
            return False, "download_failed"

        if ext == ".lrc" or is_lrc_hint:
            lrc_text = tmp_file.read_text(encoding="utf-8", errors="replace")
            parsed = music_writer.parse_lrc_timings(lrc_text)
            if not parsed:
                send_message(f"Could not parse any valid LRC timestamps for '{slug}'.")
                return False, "invalid_lrc"
            up_res = up_fn(slug, tmp_file)
            if not up_res.get("ok"):
                send_message(f"Release upload failed for '{slug}': {up_res.get('reason')}")
                return False, "upload_failed"
            if meta_path.exists():
                data = _read_json(meta_path)
                data["lrc_asset"] = file_name
                _write_json(meta_path, data)
            send_message(f"Attached LRC ({len(parsed)} lines) to '{slug}' ({tag}).")
            return True, "lrc_attached"

        ok_aud, reason_aud, dur_s = music_release.validate_audio_file(tmp_file)
        if not ok_aud:
            send_message(f"Audio validation failed for '{slug}': {reason_aud}")
            return False, f"invalid_audio:{reason_aud}"

        up_res = up_fn(slug, tmp_file)
        if not up_res.get("ok"):
            send_message(f"Release upload failed for '{slug}': {up_res.get('reason')}")
            return False, "upload_failed"

        data = _read_json(meta_path) if meta_path.exists() else {"schema": 2, "slug": slug, "published": {"yt": "", "ig": "", "fb": ""}}
        data["status"] = "ready_to_render"
        data["audio_asset"] = file_name
        if dur_s > 0:
            data["audio_duration_s"] = dur_s
        _write_json(meta_path, data)

    ov = channel_config.get_effective_overrides("music")
    dispatched = False
    if bool(ov.get("autopublish", True)) and not is_kill_switch_active():
        dispatched = bool(disp_fn(slug))
    send_message(
        f"Uploaded {file_name} for '{slug}' to Release '{tag}' (status=ready_to_render"
        + (", auto-dispatched music_drop)." if dispatched else ").")
    )
    return True, "ready_to_render"


def _prepare_tg_preview_mp4(video_path: Path, force_smaller: bool = False) -> tuple[Path, bool]:
    """Compress preview MP4 safely under Telegram's 50 MB Bot API limit (HTTP 413 retry at 720p CRF 30)."""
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


def _estimate_word_count(data: dict, narration: str, lang_code: str) -> int:
    wc = data.get("word_count")
    if wc is not None:
        try:
            return int(wc)
        except (TypeError, ValueError):
            pass
    if lang_code in {"ja", "zh"} and " " not in narration:
        return max(1, len(narration) // 2)
    return len(narration.split())


def _has_alt_hook(data: dict) -> bool:
    for key in ("hook_b", "alt_hook"):
        hb = data.get(key)
        if isinstance(hb, dict) and str(hb.get("narration") or "").strip():
            return True
    return bool(str(data.get("alt_hook_narration") or "").strip())


def format_scorecard(data: dict) -> str:
    """Canonical scorecard summary line (reads canonical keys + legacy qa_report fallbacks)."""
    sc = extract_canonical_scorecard(data)
    hook = str(data.get("hook_archetype") or data.get("hook") or "legacy")
    dur_str = f"{sc['runtime_s']:.2f}s" if sc["runtime_s"] is not None else "?"
    qa_str = f"{sc['qa_status']} ({sc['mean_db']:.1f}dB)" if sc["mean_db"] is not None else sc["qa_status"]
    if sc["sfx_cues"] is not None and sc["sfx_cues"] > 0:
        sfx_str = f"Active ({sc['sfx_cues']} cues)"
    elif sc["sfx_active"]:
        sfx_str = "Active"
    else:
        sfx_str = "Off"
    broll_str = f"{sc['broll_score']:.1f}/10" if sc["broll_score"] is not None else "unscored"
    sync_mode = sc["sync_mode"]
    cta_type = str(data.get("cta_type") or "standard")
    return (
        f"Hook: {hook} | Runtime: {dur_str}\n"
        f"QA: {qa_str} | SFX: {sfx_str} | B-Roll: {broll_str}\n"
        f"Sync: {sync_mode} | CTA: {cta_type}"
    )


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
    badge = data.get("series_badge") or f"Day {day}"
    sc_block = format_scorecard(data)
    if use_alt and _has_alt_hook(data):
        sc_block = sc_block.replace(" | Runtime:", " [Hook B] | Runtime:", 1)

    review_warn = "⚠️ NEEDS REVIEW (fact/script check flagged)\n" if data.get("_needs_review") else ""
    ig_tags = data.get("ig_hashtags")
    if not isinstance(ig_tags, list) or not ig_tags:
        ig_tags = [t for t in (data.get("researched_hashtags") or []) if str(t).lower() != "#shorts"][:5]
    ig_tags_line = " ".join(str(t) for t in ig_tags[:5])

    label = f"{total_variants} video" if total_variants == 1 else f"{total_variants} videos"
    slot_name = str(data.get("slot") or "")
    slot_tag = "ep" if slot_name == "night_series" else ("fin" if slot_name == "finance_midday" else "sci")
    footer = (
        f"\n\nReply ok (or ok {slot_tag}) to publish {label} (auto in {mins_limit}m), "
        f"alt (Hook B), ab (IG Trial), stats, comments, or edit text."
        if idx == total_variants - 1
        else ""
    )

    body = (
        f"{review_warn}🎬 {badge} [{lang_name}] — {title}\n"
        f"{sc_block} | Words: {wc}w\n"
        f"IG Tags ({len(ig_tags[:5])}): {ig_tags_line}\n\n"
    )
    budget = max(80, MAX_TG_CAPTION - len(body) - len(footer))
    return (body + narration[:budget] + footer).replace("*", "")[:MAX_TG_CAPTION]


def _record_pending_item(
    state: dict,
    item_id: str,
    slot: str,
    meta_path: Path,
    day: int,
    lang: str,
    use_alt: bool = False,
    run_id: str = "",
    artifact_name: str = "",
    status: str = "pending",
):
    sent_dt = now_utc()
    hrs = _slot_auto_publish_hours(slot)
    manual_only_series = (slot == "night_series") and _flag_enabled("SERIES_REQUIRE_MANUAL_APPROVAL", True)
    auto_enabled = not manual_only_series and status == "pending"
    pub_after_str = None if not auto_enabled else (sent_dt + datetime.timedelta(hours=hrs)).strftime("%Y-%m-%dT%H:%M:%SZ")
    pq = state.setdefault("pending_queue", {})
    pq[item_id] = {
        "slot": slot,
        "item_id": item_id,
        "meta_file": meta_path.name,
        "day": day,
        "lang": lang,
        "preview_sent_at": sent_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "auto_publish_enabled": auto_enabled,
        "auto_publish_hours": hrs,
        "publish_after": pub_after_str,
        "use_alt_hook": bool(use_alt),
        "quota_notified": False,
        "waiting_for_quota": False,
        "preview_run_id": run_id or pq.get(item_id, {}).get("preview_run_id", ""),
        "preview_artifact_name": artifact_name or pq.get(item_id, {}).get("preview_artifact_name", ""),
        "status": status,
    }
    state["pending_day"] = day
    state["preview_sent_at"] = pq[item_id]["preview_sent_at"]
    state["use_alt_hook"] = bool(use_alt)
    _save_state(state)


def set_pending_day(day: int, use_alt: bool | None = None):
    state = _load_state()
    state["pending_day"] = day
    state["preview_sent_at"] = now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")
    if use_alt is not None:
        state["use_alt_hook"] = bool(use_alt)
    _save_state(state)


def _send_mp4_preview(video_path: Path, caption: str):
    import requests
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
                        "caption": caption.replace("*", "")[:MAX_TG_CAPTION],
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


def publish_slot_immediate(slot: str, day: int = 0) -> bool:
    """Immediately QA-gate and publish science_morning / finance_midday without Telegram preview wait.

    If QA fails or _needs_review=True, blocks auto-publish, queues item for manual override, and sends alert.
    """
    today_str = today_ist_str()
    prim = (os.environ.get("PRIMARY_LANG") or "en").strip().lower()
    state = _load_state()
    run_id = os.environ.get("CURRENT_RUN_ID", "").strip()
    artifact_name = os.environ.get("CURRENT_ARTIFACT_NAME", "").strip()

    if slot == "finance_midday":
        target_d = day or find_today_finance_day(OUT_DIR, today_str) or next_finance_day(OUT_DIR, today_str)
        meta_path = OUT_DIR / f"fin_day{target_d}_{prim}.json"
    else:
        target_d = day or find_today_science_day(OUT_DIR, today_str) or next_science_day(OUT_DIR, today_str)
        meta_path = OUT_DIR / f"sci_day{target_d}_{prim}.json"

    if not meta_path.exists():
        raise FileNotFoundError(f"No metadata file ready for immediate publish slot={slot}: {meta_path.name}")

    data = _read_json(meta_path)
    item_id = str(data.get("item_id") or meta_path.stem)
    lang_code = str(data.get("lang") or prim).lower()
    mp4 = OUT_DIR / f"{meta_path.stem}.mp4"
    qa = data.get("qa_report") if isinstance(data.get("qa_report"), dict) else {}
    qa_failed = (qa.get("passed") is False) or (str(data.get("qa_status") or "").upper() == "FAIL")

    reasons: list[str] = []
    if data.get("_needs_review"):
        reasons.extend(str(r) for r in (data.get("_review_reasons") or ["_needs_review=True"]))
    if qa_failed:
        reasons.append(f"QA failed ({data.get('qa_status') or 'FAIL'})")
    if not mp4.exists() or mp4.stat().st_size < MIN_VALID_MP4_BYTES:
        reasons.append("Rendered MP4 missing or too small")

    if reasons:
        _record_pending_item(
            state, item_id, slot, meta_path, target_d, lang_code,
            run_id=run_id, artifact_name=artifact_name, status="blocked_review",
        )
        slot_tag = "fin" if slot == "finance_midday" else "sci"
        send_message(
            f"🛑 {slot} | {item_id} held from auto-publish:\n- "
            + "\n- ".join(reasons[:5])
            + f"\nReply 'ok {slot_tag}' to override or '{slot_tag}: <edit>' to revise."
        )
        return False

    env = dict(os.environ)
    env["COMPACT_TG_RECEIPT"] = "1"
    subprocess.run([sys.executable, "publish_all.py", "--meta", str(meta_path)], check=True, env=env)
    post = _read_json(meta_path)
    _record_pending_item(
        state, item_id, slot, meta_path, target_d, lang_code,
        run_id=run_id, artifact_name=artifact_name,
        status="published" if post.get("_published") else "pending",
    )
    return bool(post.get("_published"))


def send_slot_preview(slot: str, day: int = 0, use_alt: bool = False):
    """Send preview for a slot and record exact run_id + artifact_name in item JSON & pending_queue."""
    run_id = os.environ.get("CURRENT_RUN_ID", "").strip()
    artifact_name = os.environ.get("CURRENT_ARTIFACT_NAME", "").strip()
    state = _load_state()
    today_str = today_ist_str()

    metas: list[Path] = []
    if slot == "night_series":
        for p, info in iter_all_item_jsons(OUT_DIR):
            if info["cohort"] == "series":
                d = _read_json(p)
                if d.get("_generated_date") == today_str and not d.get("_published"):
                    metas.append(p)
    elif slot == "finance_midday":
        target_d = day or find_today_finance_day(OUT_DIR, today_str) or next_finance_day(OUT_DIR, today_str)
        prim = (os.environ.get("PRIMARY_LANG") or "en").strip().lower()
        cand = OUT_DIR / f"fin_day{target_d}_{prim}.json"
        if cand.exists():
            metas.append(cand)
    else:
        target_d = day or find_today_science_day(OUT_DIR, today_str) or next_science_day(OUT_DIR, today_str)
        if slot == "science_morning":
            prim = (os.environ.get("PRIMARY_LANG") or "en").strip().lower()
            cand = OUT_DIR / f"sci_day{target_d}_{prim}.json"
            if cand.exists():
                metas.append(cand)
        else:
            prim = (os.environ.get("PRIMARY_LANG") or "en").strip().lower()
            metas = [p for p in sorted(OUT_DIR.glob(f"sci_day{target_d}_*.json")) if not p.stem.endswith(f"_{prim}")]

    if not metas:
        raise FileNotFoundError(f"No metadata files ready for slot={slot}")

    mins_limit = int(round(_slot_auto_publish_hours(slot) * 60))
    for idx, meta_path in enumerate(metas):
        data = _read_json(meta_path)
        item_id = str(data.get("item_id") or meta_path.stem)
        lang_code = str(data.get("lang") or "en").lower()
        lang_name = data.get("lang_name") or ("English" if lang_code == "en" else lang_code.upper())
        mp4 = OUT_DIR / f"{meta_path.stem}{'_hookB' if use_alt else ''}.mp4"
        if not mp4.exists():
            mp4 = OUT_DIR / f"{meta_path.stem}.mp4"
        if not mp4.exists() or mp4.stat().st_size < MIN_VALID_MP4_BYTES:
            print(f"[TG] Skipping preview for {meta_path.name}: MP4 missing or tiny.")
            continue

        caption = _build_scorecard_caption(
            data, int(data.get("day") or data.get("episode") or 0),
            lang_code, lang_name, idx, len(metas), mins_limit, use_alt=use_alt,
        )
        _send_mp4_preview(mp4, caption)

        if run_id:
            data["preview_run_id"] = run_id
        if artifact_name:
            data["preview_artifact_name"] = artifact_name
        _write_json(meta_path, data)
        _record_pending_item(
            state, item_id, slot, meta_path,
            int(data.get("day") or data.get("episode") or 0),
            lang_code, use_alt=use_alt, run_id=run_id, artifact_name=artifact_name,
        )


def send_video_for_approval(day: int, use_alt: bool = False):
    variants = _day_variant_files(day)
    if not variants:
        raise FileNotFoundError(f"No metadata files found for Day {day}")
    mins_limit = int(round(_auto_publish_hours() * 60))
    ready = []
    for meta_path in variants:
        data = _read_json(meta_path)
        lang_code = str(data.get("lang") or "en").lower()
        lang_name = data.get("lang_name") or ("English" if lang_code == "en" else lang_code.upper())
        if data.get("_render_failed") and not use_alt:
            continue
        cands = [OUT_DIR / f"{meta_path.stem}_hookB.mp4", OUT_DIR / f"{meta_path.stem}.mp4", OUT_DIR / f"day{day}.mp4"]
        vid = next((c for c in cands if c.exists() and c.stat().st_size >= MIN_VALID_MP4_BYTES), None)
        if vid:
            ready.append((meta_path, data, lang_code, lang_name, vid))
    if not ready:
        raise FileNotFoundError(f"No valid rendered MP4 files found for Day {day}")
    for idx, (meta_path, data, lang_code, lang_name, vid) in enumerate(ready):
        cap = _build_scorecard_caption(data, day, lang_code, lang_name, idx, len(ready), mins_limit, use_alt=use_alt)
        _send_mp4_preview(vid, cap)


def _download_reviewed_artifact(entry: dict, meta_path: Path) -> bool:
    """Download the EXACT reviewed MP4 artifact via `gh run download` without overwriting preview_* keys."""
    run_id = str(entry.get("preview_run_id") or _read_json(meta_path).get("preview_run_id") or "").strip()
    art_name = str(entry.get("preview_artifact_name") or _read_json(meta_path).get("preview_artifact_name") or "").strip()
    if not (run_id and art_name):
        return False
    expected_mp4 = OUT_DIR / f"{meta_path.stem}.mp4"
    if expected_mp4.exists() and expected_mp4.stat().st_size >= MIN_VALID_MP4_BYTES:
        return True
    try:
        res = subprocess.run(
            ["gh", "run", "download", run_id, "-n", art_name, "-D", str(OUT_DIR)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120,
        )
        if res.returncode == 0 and expected_mp4.exists() and expected_mp4.stat().st_size >= MIN_VALID_MP4_BYTES:
            print(f"[Artifact] Reused exact reviewed artifact '{art_name}' from run {run_id}.")
            return True
        print(f"[Artifact] gh run download failed (rc={res.returncode}): {res.stderr[:180]}")
    except Exception as exc:
        print(f"[Artifact] gh run download exception: {exc}")
    return False


def _infer_target_from_reply(reply_msg: dict | None) -> str | None:
    """Infer target pending item from the Telegram preview message being replied to."""
    import re
    if not isinstance(reply_msg, dict):
        return None
    ref = f"{reply_msg.get('caption') or ''}\n{reply_msg.get('text') or ''}"
    if not ref.strip():
        return None
    m_id = re.search(r"\b((?:series_\d{4}-\d{2}_ep\d+|sci_day\d+|fin_day\d+|day\d+)(?:_[a-z]{2})?)\b", ref, re.IGNORECASE)
    if m_id:
        return m_id.group(1).lower()
    if "MIDDAY MONEY" in ref.upper():
        return "fin"
    if re.search(r"\bS\d+\s*[•·|?-]\s*EP\s*\d+/\d+", ref, re.IGNORECASE) or "[Ep " in ref:
        return "ep"
    m_day = re.search(r"\bDay\s+(\d+)\s*\[", ref, re.IGNORECASE)
    if m_day:
        return f"sci_day{m_day.group(1)}"
    return None


def parse_tg_command(raw_text: str) -> tuple[str, str | None]:
    """Parse bare commands ('ok', 'alt', 'ab') and explicit prefixes ('ok sci', 'ok fin', 'ok ep', 'fin: ...')."""
    txt = (raw_text or "").strip()
    low = txt.lower().strip(".,!?/ ")
    if low in STATS_WORDS:
        return "stats", None
    if low in UPGRADE_WORDS:
        return "upgrade", None
    if low in COMMENTS_WORDS:
        return "comments", None

    import re
    m_pref = re.match(r"^(ep|episode|series|sci|science|fin|finance|money)\s*[:\-]\s+(.+)$", txt, re.IGNORECASE | re.DOTALL)
    if m_pref:
        raw_t = m_pref.group(1).lower()
        if raw_t in {"ep", "episode", "series"}:
            target = "ep"
        elif raw_t in {"fin", "finance", "money"}:
            target = "fin"
        else:
            target = "sci"
        return "revise", target

    parts = low.split()
    valid_targets = {"sci", "science", "ep", "episode", "series", "fin", "finance", "money"}
    if len(parts) == 2 and (
        parts[1] in valid_targets
        or parts[1].startswith("sci_")
        or parts[1].startswith("fin_")
        or parts[1].startswith("series_")
    ):
        verb, target = parts[0], parts[1]
        if target == "science":
            target = "sci"
        elif target in {"episode", "series"}:
            target = "ep"
        elif target in {"finance", "money"}:
            target = "fin"
        if verb in APPROVE_WORDS:
            return "ok", target
        if verb in ALT_WORDS:
            return "alt", target
        if verb in AB_WORDS:
            return "ab", target

    if low in APPROVE_WORDS:
        return "ok", None
    if low in ALT_WORDS:
        return "alt", None
    if low in AB_WORDS:
        return "ab", None
    return "revise", None


def select_pending_entry(state: dict, target_hint: str | None = None) -> dict | None:
    """Select target pending item: explicit prefix match, else most recently previewed pending item."""
    pq = state.get("pending_queue") or {}
    active = [
        e for e in pq.values()
        if isinstance(e, dict) and e.get("status") not in {"published", "blocked", "skipped"}
    ]
    if not active:
        return None
    if target_hint:
        if target_hint == "sci":
            active = [e for e in active if str(e.get("slot") or "").startswith("science_")]
        elif target_hint == "fin":
            active = [e for e in active if str(e.get("slot") or "") == "finance_midday"]
        elif target_hint == "ep":
            active = [e for e in active if str(e.get("slot") or "") == "night_series"]
        else:
            active = [e for e in active if str(e.get("item_id") or "").lower().startswith(target_hint.lower())]
        if not active:
            return None
    active.sort(key=lambda e: str(e.get("preview_sent_at") or ""), reverse=True)
    return active[0]


def _publish_queue_entry(entry: dict, state: dict, ig_trial: bool = False, manual_override: bool = False) -> bool:
    meta_file = str(entry.get("meta_file") or "")
    meta_path = OUT_DIR / meta_file
    if not meta_path.exists():
        print(f"[TG] Missing metadata file {meta_path}")
        return False

    data = _read_json(meta_path)
    if data.get("_needs_review") and not ig_trial and not manual_override:
        if not entry.get("review_notified"):
            send_message(f"⚠️ {meta_path.stem} is flagged _needs_review=true — skipping auto-publish. Send 'ok' manually or edit text.")
            entry["review_notified"] = True
            _save_state(state)
        return False

    reused = _download_reviewed_artifact(entry, meta_path)
    if not reused:
        mp4 = OUT_DIR / f"{meta_path.stem}.mp4"
        if not mp4.exists() or mp4.stat().st_size < MIN_VALID_MP4_BYTES:
            send_message(f"⚠️ Exact artifact for {meta_path.stem} unavailable/expired; re-rendering before publish.")
            subprocess.run([sys.executable, "make_video.py", "--meta", str(meta_path)], check=True)

    cmd = [sys.executable, "publish_all.py", "--meta", str(meta_path)]
    if ig_trial:
        cmd.append("--ig-trial")
    env = dict(os.environ)
    env["COMPACT_TG_RECEIPT"] = "1"
    subprocess.run(cmd, check=True, env=env)

    post = _read_json(meta_path)
    if post.get("_published"):
        entry["status"] = "published"
        entry["waiting_for_quota"] = False
    elif post.get("waiting_for_quota"):
        entry["waiting_for_quota"] = True
        entry["quota_notified"] = True
    elif post.get("quota_blocked"):
        entry["status"] = "blocked"
        entry["waiting_for_quota"] = False
    # Never overwrite preview_run_id / preview_artifact_name on publish.
    _save_state(state)
    return True


def publish_due(slot: str = ""):
    state = _load_state()
    ref = now_utc()
    series_manual = _flag_enabled("SERIES_REQUIRE_MANUAL_APPROVAL", True)
    pq = state.get("pending_queue") or {}
    due = []
    for entry in pq.values():
        if not isinstance(entry, dict) or entry.get("status") in {"published", "blocked", "skipped", "blocked_review"}:
            continue
        entry_slot = str(entry.get("slot") or "")
        if slot and entry_slot != slot:
            continue
        if entry_slot == "night_series" and (series_manual or entry.get("auto_publish_enabled") is False):
            continue
        if entry.get("auto_publish_enabled") is False:
            continue
        if entry.get("waiting_for_quota"):
            due.append(entry)
            continue
        pub_after = parse_iso_utc(entry.get("publish_after"))
        if pub_after and ref >= pub_after:
            due.append(entry)
    for entry in due:
        _publish_queue_entry(entry, state)


def select_batch_command(updates: list[dict], expected_chat: str, offset: int) -> tuple[str | None, dict | None, int]:
    """Select the command to execute from a getUpdates batch without letting trailing chatter clobber an explicit command."""
    new_last_id = offset - 1
    latest_explicit = None
    latest_explicit_reply = None
    latest_any = None
    latest_any_reply = None

    for upd in updates:
        uid = int(upd.get("update_id", 0))
        if uid >= offset and uid > new_last_id:
            new_last_id = uid
        msg = upd.get("message") or {}
        if str((msg.get("chat") or {}).get("id", "")) != expected_chat:
            continue
        text = (msg.get("text") or "").strip()
        if not text:
            continue
        reply_msg = msg.get("reply_to_message")
        latest_any = text
        latest_any_reply = reply_msg
        act, tgt = parse_tg_command(text)
        is_explicit = act != "revise" or tgt in {"ep", "sci", "fin"}
        if is_explicit:
            latest_explicit = text
            latest_explicit_reply = reply_msg

    if latest_explicit is not None:
        return latest_explicit, latest_explicit_reply, new_last_id
    return latest_any, latest_any_reply, new_last_id


KILL_SWITCH_PATH = OUT_DIR / "kill_switch.json"


def is_kill_switch_active(path: Path | None = None) -> bool:
    p = path or KILL_SWITCH_PATH
    if not p.exists():
        return False
    try:
        return bool((json.loads(p.read_text(encoding="utf-8")) or {}).get("active", False))
    except Exception:
        return False


def set_kill_switch(active: bool, reason: str = "", path: Path | None = None) -> dict:
    p = path or KILL_SWITCH_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"active": bool(active), "reason": str(reason or ""), "updated_at": now_utc().isoformat()}
    tmp = p.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload, indent=2) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)
    return payload


def chunk_tg_message(text: str, limit: int = MAX_TG_MSG) -> list[str]:
    """Split long plain-text messages safely under Telegram's 4096-character limit."""
    s = str(text or "")
    if len(s) <= limit:
        return [s]
    chunks: list[str] = []
    while s:
        chunks.append(s[:limit])
        s = s[limit:]
    return chunks


VALID_STYLE_PRESETS = ("modern_sharp", "retro_90s_cel", "painterly_warm")


def handle_ai_style_command(preset: str, bible_path: Path | None = None) -> tuple[bool, str]:
    """Validate and update active_style_preset in series_bible.json atomically."""
    p_name = (preset or "").strip().lower()
    if p_name not in VALID_STYLE_PRESETS:
        return False, f"Unknown style preset '{preset}'. Choose one of: {', '.join(VALID_STYLE_PRESETS)}"
    bp = bible_path or (ROOT / "series_bible.json")
    try:
        data = json.loads(bp.read_text(encoding="utf-8")) if bp.exists() else {}
        if not isinstance(data, dict):
            data = {}
        data["active_style_preset"] = p_name
        tmp = bp.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(bp)
        return True, f"Active night_series style preset set to '{p_name}'."
    except Exception as exc:
        return False, f"Failed to update series_bible.json: {exc}"


def handle_i2v_status_command(queue_root: Path | None = None, bible_path: Path | None = None) -> str:
    """List pending I2V queue manifests and active drawing style preset."""
    bp = bible_path or (ROOT / "series_bible.json")
    active_preset = "modern_sharp"
    if bp.exists():
        try:
            active_preset = str((json.loads(bp.read_text(encoding="utf-8")) or {}).get("active_style_preset") or "modern_sharp")
        except Exception:
            pass
    qr = queue_root or (OUT_DIR / "i2v_queue")
    manifests = sorted(qr.glob("*/manifest.json")) if qr.exists() else []
    lines = [f"Active style preset: {active_preset}"]
    if not manifests:
        lines.append("I2V queue: empty.")
        return "\n".join(lines)
    lines.append(f"I2V queue ({len(manifests)}):")
    for mf in manifests[:10]:
        try:
            d = json.loads(mf.read_text(encoding="utf-8"))
            iid = str(d.get("item_id") or mf.parent.name)
            ep = d.get("episode", "?")
            nb = len(d.get("beats") or [])
            awaiting = (mf.parent / "AWAITING_I2V.flag").exists()
            lines.append(f"- {iid} (ep={ep}, beats={nb}, awaiting={awaiting})")
        except Exception:
            lines.append(f"- {mf.parent.name} (unreadable)")
    return "\n".join(lines)


def poll_updates():
    import requests
    state = _load_state()
    offset = int(state.get("last_update_id", 0)) + 1
    expected_chat = str(_chat_id())

    updates = []
    try:
        r = requests.get(
            f"{_tg_base()}/getUpdates",
            params={"offset": offset, "timeout": 5, "allowed_updates": json.dumps(["message", "callback_query"])},
            timeout=20,
        )
        r.raise_for_status()
        updates = r.json().get("result", [])
    except Exception as e:
        print(f"[TG] getUpdates error: {e}")

    for upd in updates:
        uid = int(upd.get("update_id", 0))
        if uid >= offset and uid > int(state.get("last_update_id", 0)):
            state["last_update_id"] = uid
        if isinstance(upd.get("callback_query"), dict):
            handle_callback_query(upd["callback_query"], expected_chat)
        elif isinstance(upd.get("message"), dict) and (upd["message"].get("audio") or upd["message"].get("document")):
            handle_music_media_upload(upd["message"], expected_chat)

    latest_cmd, latest_reply_msg, new_last_id = select_batch_command(updates, expected_chat, offset)
    if new_last_id >= offset and new_last_id > int(state.get("last_update_id", 0)):
        state["last_update_id"] = new_last_id
    _save_state(state)

    if not latest_cmd:
        publish_due()
        return

    _cmd_low = latest_cmd.strip().lower()
    if _cmd_low in {"change", "/change", "/menu", "edit"}:
        send_message("Which channel do you want to modify?", reply_markup=build_channel_change_keyboard())
        return
    if _cmd_low == "music status":
        qd = OUT_DIR / "music_queue"
        count = len(list(qd.glob("*.json"))) if qd.exists() else 0
        send_message(f"Music queue: {count} items.")
        return
    if _cmd_low.startswith("music research"):
        import music_trend_scout
        hint = latest_cmd.strip()[len("music research"):].strip()
        rep = music_trend_scout.run_music_research(region_hint=hint)
        top = (rep.get("opportunities") or [])[:5]
        lines = ["Top Music Opportunities:"] + [
            f"- {o.get('language')} / {o.get('mood')} / {o.get('genre')} (score={o.get('score')})"
            for o in top
        ]
        send_message("\n".join(lines)[:MAX_TG_MSG])
        return
    if _cmd_low.startswith("music learn"):
        import music_trend_scout
        res = music_trend_scout.collect_music_performance()
        send_message(f"Music learn: ok={res.get('ok')} scanned={res.get('items_scanned', 0)}")
        return
    if _cmd_low.startswith("music ok "):
        import music_publish
        slug = latest_cmd.strip()[len("music ok "):].strip()
        res = music_publish.publish_music_track(OUT_DIR / "music_queue" / f"{slug}.json", force_manual=True)
        send_message(f"Music publish ({slug}): {res.get('status') or res.get('reason')}")
        return
    if _cmd_low == "kill":
        set_kill_switch(True, reason="telegram_kill")
        send_message("Kill switch ENABLED. Rendering/publishing slots paused. Control commands remain active.")
        return
    if _cmd_low == "resume":
        set_kill_switch(False, reason="telegram_resume")
        send_message("Kill switch DISABLED. Slots resumed.")
        return
    if _cmd_low == "i2v status":
        send_message(handle_i2v_status_command())
        return
    if _cmd_low.startswith("ai style "):
        _preset = latest_cmd.strip().split(None, 2)[2]
        _ok, _msg = handle_ai_style_command(_preset)
        send_message(_msg)
        return
    if _cmd_low == "ai" or _cmd_low.startswith("ai "):
        import ai_analyst
        _reply = ai_analyst.handle_tg_ai_command(latest_cmd.strip())
        if _reply:
            send_message(_reply)
        return
    action, target_hint = parse_tg_command(latest_cmd)
    if action == "stats":
        subprocess.run([sys.executable, "analytics_feedback.py", "--mode", "status"], check=True)
        return
    if action == "upgrade":
        subprocess.run([sys.executable, "analytics_feedback.py", "--mode", "force"], check=True)
        return
    if action == "comments":
        send_message("💬 Use the latest analytics report for comment status.")
        return

    if action == "revise" and target_hint in {"ep", "sci", "fin"}:
        import re
        stripped = re.sub(r"^(?:ep|episode|series|sci|science|fin|finance|money)\s*[:\-]\s+", "", latest_cmd, count=1, flags=re.IGNORECASE).strip()
        if stripped:
            latest_cmd = stripped
    if not target_hint and latest_reply_msg:
        target_hint = _infer_target_from_reply(latest_reply_msg)

    entry = select_pending_entry(state, target_hint=target_hint)
    if entry is None:
        send_message(f"ℹ️ Received '{latest_cmd}', but no matching pending preview found.")
        return

    if action == "ok":
        send_message(f"🚀 Approved {entry['item_id']}! Publishing now...")
        _publish_queue_entry(entry, state, ig_trial=False, manual_override=True)
    elif action == "ab":
        send_message(f"🧪 Publishing {entry['item_id']} Hook B as IG Trial Reel...")
        _publish_queue_entry(entry, state, ig_trial=True)
    elif action == "alt":
        meta_path = OUT_DIR / str(entry["meta_file"])
        send_message(f"🔄 Swapping {entry['item_id']} to Hook B and re-rendering...")
        subprocess.run([sys.executable, "make_video.py", "--meta", str(meta_path), "--use-alt-hook"], check=True)
        entry["use_alt_hook"] = True
        _save_state(state)
        send_slot_preview(str(entry["slot"]), int(entry.get("day") or 0), use_alt=True)
    else:
        meta_path = OUT_DIR / str(entry["meta_file"])
        data = _read_json(meta_path)
        data["_feedback"] = latest_cmd
        data["_revised"] = True
        _write_json(meta_path, data)
        send_message(f"✏️ Got your edit for {entry['item_id']}: \"{latest_cmd}\". Revising now...")
        slot = str(entry.get("slot") or "science_morning")
        revise_cmd = [sys.executable, "make_script.py", "--slot", slot, "--revise"]
        if slot == "night_series":
            ep_meta = _read_json(meta_path)
            if ep_meta.get("month_key"):
                revise_cmd += ["--season-month", str(ep_meta["month_key"])]
            if ep_meta.get("episode") or entry.get("day"):
                revise_cmd += ["--episode", str(ep_meta.get("episode") or entry.get("day"))]
        elif entry.get("day"):
            revise_cmd += ["--day", str(entry["day"])]
        subprocess.run(revise_cmd, check=True)
        subprocess.run([sys.executable, "make_video.py", "--meta", str(meta_path)], check=True)
        send_slot_preview(slot, int(entry.get("day") or 0), use_alt=False)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=[
            "resolve_workflow",
            "check_gate",
            "send_video_for_approval",
            "send_slot_preview",
            "publish_slot_immediate",
            "publish_due",
            "poll_updates",
            "set_pending",
        ],
    )
    parser.add_argument("day", type=int, nargs="?")
    parser.add_argument("--slot", type=str, default="")
    parser.add_argument("--use-alt-hook", action="store_true")
    args = parser.parse_args()

    if args.action in {"resolve_workflow", "check_gate"}:
        resolve_workflow()
    elif args.action == "send_slot_preview":
        send_slot_preview(args.slot or "science_morning", day=args.day or 0, use_alt=args.use_alt_hook)
    elif args.action == "publish_slot_immediate":
        publish_slot_immediate(args.slot or "science_morning", day=args.day or 0)
    elif args.action == "publish_due":
        publish_due(slot=args.slot)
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

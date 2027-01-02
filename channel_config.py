"""Validated Override Store + Channel-Change Research Engine (INR 0, strict whitelist)."""
from __future__ import annotations

import datetime
import json
import os
import re
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from mrbot_utils import (
    GEMINI_MODELS,
    IST,
    call_gemini_generate,
    now_ist,
    read_json,
    write_json,
)

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
OVERRIDES_PATH = OUT_DIR / "channel_overrides.json"
TG_CHANGE_STATE_PATH = OUT_DIR / "tg_change_state.json"

MAX_HISTORY_ENTRIES = 15
CHANGE_STATE_TTL_MINUTES = 30

CANONICAL_CHANNELS: dict[str, str] = {
    "science": "science_morning",
    "science_evening": "science_evening",
    "finance": "finance_midday",
    "night": "night_series",
    "music": "music_drop",
    "all": "all",
}

CHANNEL_DISPLAY_NAMES: dict[str, str] = {
    "science": "Science AM (EN)",
    "science_evening": "Science PM (Regional)",
    "finance": "Finance (YT-only)",
    "night": "Night Series (The Glass Meridian)",
    "music": "Music (fun_with_music)",
    "all": "All Channels",
}

# Strict typed whitelist schema:
# Each spec is {"type": "bool"|"int"|"float"|"str"|"enum"|"list_str", ...}
_COMMON_SCHEMA: dict[str, dict[str, Any]] = {
    "paused": {"type": "bool"},
    "autopublish": {"type": "bool"},
    "min_qa_score": {"type": "float", "min": 5.0, "max": 9.5},
    "topic_focus": {"type": "str", "max_len": 160},
    "avoid_topics": {"type": "list_str", "max_items": 10, "item_max_len": 60},
    "hook_style": {"type": "str", "max_len": 120},
    "preferred_hook_archetypes": {"type": "list_str", "max_items": 8, "item_max_len": 48},
    "share_trigger_style": {"type": "str", "max_len": 80},
    "tone": {"type": "str", "max_len": 100},
    "caption_style": {"type": "str", "max_len": 120},
    "hashtag_bias": {"type": "list_str", "max_items": 8, "item_max_len": 40},
    "target_duration_s": {"type": "int", "min": 15, "max": 90},
    "cut_pace_s": {"type": "float", "min": 1.5, "max": 6.0},
    "fixed_peak_hour_ist": {"type": "str", "max_len": 5},
    "posting_note": {"type": "str", "max_len": 120},
}

_MUSIC_ONLY_SCHEMA: dict[str, dict[str, Any]] = {
    "autopublish": {"type": "bool"},
    "min_qa_score": {"type": "float", "min": 5.0, "max": 9.5},
    "preferred_languages": {"type": "list_str", "max_items": 10, "item_max_len": 16},
    "blocked_languages": {"type": "list_str", "max_items": 10, "item_max_len": 16},
    "script_mode": {"type": "enum", "choices": ("auto", "romanized", "native")},
    "show_english_gloss": {"type": "bool"},
    "mood_bias": {"type": "list_str", "max_items": 8, "item_max_len": 32},
    "genre_bias": {"type": "list_str", "max_items": 8, "item_max_len": 32},
    "bpm_pref": {"type": "str", "max_len": 20},
    "visual_mood": {
        "type": "enum",
        "choices": ("auto", "warm", "night_neon", "rainy_blue", "high_energy", "minimal"),
    },
    "explore_ratio": {"type": "float", "min": 0.0, "max": 0.6},
}

_SFN_ONLY_SCHEMA: dict[str, dict[str, Any]] = {
    "stock_query_bias": {"type": "list_str", "max_items": 8, "item_max_len": 48},
    "language": {"type": "str", "max_len": 12},
    "regional_languages": {"type": "list_str", "max_items": 10, "item_max_len": 12},
    "pacing_style": {"type": "enum", "choices": ("fast", "balanced", "cinematic")},
}

_ALL_SAFE_KEYS = ("hook_style", "caption_style", "seo_bias")

CHANNEL_OVERRIDE_SCHEMA: dict[str, dict[str, dict[str, Any]]] = {
    "science": {**_COMMON_SCHEMA, **_SFN_ONLY_SCHEMA},
    "science_evening": {**_COMMON_SCHEMA, **_SFN_ONLY_SCHEMA},
    "finance": {**_COMMON_SCHEMA, **_SFN_ONLY_SCHEMA},
    "night": {**_COMMON_SCHEMA, **_SFN_ONLY_SCHEMA},
    "music": {**_COMMON_SCHEMA, **_MUSIC_ONLY_SCHEMA},
    "all": {
        "hook_style": _COMMON_SCHEMA["hook_style"],
        "caption_style": _COMMON_SCHEMA["caption_style"],
        "seo_bias": {"type": "str", "max_len": 120},
    },
}


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _strip_json_fences(text: str) -> str:
    s = (text or "").strip()
    m = re.match(r"^```(?:json)?\s*\n(.*?)\n```$", s, re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return s


def _default_store() -> dict[str, Any]:
    return {
        "schema": 1,
        "channels": {"science": {}, "finance": {}, "night": {}, "music": {}},
        "history": [],
    }


def load_overrides_store(path: Path | None = None) -> dict[str, Any]:
    p = path or OVERRIDES_PATH
    if not p.exists():
        return _default_store()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return _default_store()
        ch = data.get("channels")
        if not isinstance(ch, dict):
            ch = {}
        for key in ("science", "finance", "night", "music"):
            if not isinstance(ch.get(key), dict):
                ch[key] = {}
        hist = data.get("history")
        if not isinstance(hist, list):
            hist = []
        return {"schema": 1, "channels": ch, "history": hist[-MAX_HISTORY_ENTRIES:]}
    except Exception as exc:
        print(f"[ChannelConfig] Failed to load {p.name}: {exc}")
        return _default_store()


def get_effective_overrides(channel: str, path: Path | None = None) -> dict[str, Any]:
    """Return validated overrides dict for a channel; returns {} safely when file is missing."""
    norm = _normalize_channel_key(channel)
    if not norm or norm == "all":
        return {}
    store = load_overrides_store(path)
    raw = store.get("channels", {}).get(norm)
    return dict(raw) if isinstance(raw, dict) else {}


def _normalize_channel_key(channel: str | None) -> str | None:
    c = (channel or "").strip().lower()
    mapping = {
        "science": "science",
        "sci": "science",
        "science_morning": "science",
        "science_midday": "science",
        "science_evening": "science_evening",
        "sci_reg": "science_evening",
        "finance": "finance",
        "fin": "finance",
        "money": "finance",
        "midday": "finance",
        "finance_midday": "finance",
        "night": "night",
        "night_series": "night",
        "series": "night",
        "story": "night",
        "glass meridian": "night",
        "music": "music",
        "music_drop": "music",
        "fun_with_music": "music",
        "song": "music",
        "reel music": "music",
        "all": "all",
        "all channels": "all",
    }
    return mapping.get(c)


def detect_channel_in_text(text: str) -> str | None:
    """Detect an explicit channel reference in natural-language Telegram text."""
    low = (text or "").strip().lower()
    if not low:
        return None
    if re.search(r"\ball\s+channels?\b", low):
        return "all"
    if re.search(r"\b(fun_with_music|music_drop|reel\s+music|music|songs?)\b", low):
        return "music"
    if re.search(r"\b(science_morning|science_midday|science|sci)\b", low):
        return "science"
    if re.search(r"\b(finance_midday|finance|money|midday)\b", low):
        return "finance"
    if re.search(r"\b(night_series|glass\s+meridian|night|story)\b", low):
        return "night"
    return None


def _validate_value(spec: dict[str, Any], value: Any) -> tuple[bool, Any]:
    t = spec["type"]
    if t == "bool":
        if isinstance(value, bool):
            return True, value
        if isinstance(value, str):
            v = value.strip().lower()
            if v in {"true", "1", "yes", "on"}:
                return True, True
            if v in {"false", "0", "no", "off"}:
                return True, False
        return False, None
    if t == "int":
        if isinstance(value, bool):
            return False, None
        try:
            n = int(value)
        except (TypeError, ValueError):
            return False, None
        if n < spec["min"] or n > spec["max"]:
            return False, None
        return True, n
    if t == "float":
        if isinstance(value, bool):
            return False, None
        try:
            n = float(value)
        except (TypeError, ValueError):
            return False, None
        if n < spec["min"] or n > spec["max"]:
            return False, None
        return True, round(n, 3)
    if t == "str":
        if not isinstance(value, str):
            return False, None
        s = value.strip()
        if len(s) > spec["max_len"]:
            return False, None
        return True, s
    if t == "enum":
        if not isinstance(value, str):
            return False, None
        s = value.strip().lower()
        if s not in spec["choices"]:
            return False, None
        return True, s
    if t == "list_str":
        if not isinstance(value, list):
            return False, None
        out: list[str] = []
        max_items = spec["max_items"]
        item_max = spec["item_max_len"]
        for item in value:
            if not isinstance(item, str):
                return False, None
            clean = item.strip()
            if not clean:
                continue
            if len(clean) > item_max:
                clean = clean[:item_max]
            if clean not in out:
                out.append(clean)
            if len(out) >= max_items:
                break
        return True, out
    return False, None


def validate_proposed_overrides(
    channel: str,
    proposed: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Filter proposed overrides strictly through CHANNEL_OVERRIDE_SCHEMA."""
    norm = _normalize_channel_key(channel)
    if not norm or norm not in CHANNEL_OVERRIDE_SCHEMA:
        return {}, list(proposed.keys()) if isinstance(proposed, dict) else []
    schema = CHANNEL_OVERRIDE_SCHEMA[norm]
    accepted: dict[str, Any] = {}
    rejected: list[str] = []
    if not isinstance(proposed, dict):
        return accepted, rejected
    for key, val in proposed.items():
        if key not in schema:
            rejected.append(str(key))
            continue
        ok, coerced = _validate_value(schema[key], val)
        if not ok:
            rejected.append(str(key))
            continue
        accepted[key] = coerced
    return accepted, rejected


def _fetch_google_trends_rss(geo: str = "US", timeout: int = 8) -> tuple[list[str], str | None]:
    url = f"https://trends.google.com/trending/rss?geo={geo}"
    req = urllib.request.Request(url, headers={"User-Agent": "MrBot/1.0 (+https://example.invalid)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        root = ET.fromstring(raw)
        titles = [
            (el.text or "").strip()
            for el in root.findall(".//item/title")
            if (el.text or "").strip()
        ]
        return titles[:10], None
    except Exception as exc:
        return [], f"trends_rss_{geo}:{str(exc)[:80]}"


def _run_channel_research(channel: str, user_prompt: str) -> tuple[dict[str, Any], list[str], str]:
    sources_used: list[str] = []
    findings: dict[str, Any] = {"channel": channel, "user_prompt": user_prompt}
    grounding_mode = "feeds_only"

    if channel == "music":
        try:
            import music_trend_scout
            report = music_trend_scout.run_music_research(region_hint=user_prompt, save=False)
            opps = (report.get("opportunities") or [])[:5]
            findings["top_opportunities"] = opps
            sources_used = list(report.get("sources_used") or [])
            grounding_mode = str(report.get("grounding_mode") or "feeds_only")
        except Exception as exc:
            print(f"[ChannelConfig] music research fallback: {exc}")
            findings["research_note"] = f"music_scout_unavailable:{str(exc)[:80]}"
    else:
        trends, err = _fetch_google_trends_rss(geo="US")
        if trends:
            findings["trends_us"] = trends
            sources_used.append("google_trends_rss_US")
        elif err:
            print(f"[ChannelConfig] {err}")
        trends_in, err_in = _fetch_google_trends_rss(geo="IN")
        if trends_in:
            findings["trends_in"] = trends_in
            sources_used.append("google_trends_rss_IN")
        elif err_in:
            print(f"[ChannelConfig] {err_in}")

    return findings, sources_used, grounding_mode


def _plan_with_gemini(
    channel: str,
    current_overrides: dict[str, Any],
    user_prompt: str,
    findings: dict[str, Any],
) -> tuple[dict[str, Any], str, str]:
    allowed_keys = list(CHANNEL_OVERRIDE_SCHEMA.get(channel, {}).keys())
    prompt = (
        f"You are configuring a short-form video channel ({channel}).\n"
        f"Allowed override keys ONLY: {json.dumps(allowed_keys)}\n"
        f"Current overrides: {json.dumps(current_overrides)}\n"
        f"Research findings: {json.dumps(findings)[:1800]}\n"
        f"User request: {user_prompt}\n"
        "Return STRICT JSON with keys: proposed_overrides (object), research_summary (string), effective_note (string)."
    )
    try:
        raw = call_gemini_generate(prompt, models=GEMINI_MODELS)
        parsed = json.loads(_strip_json_fences(raw))
        if isinstance(parsed, dict):
            return (
                parsed.get("proposed_overrides") if isinstance(parsed.get("proposed_overrides"), dict) else {},
                str(parsed.get("research_summary") or "").strip(),
                str(parsed.get("effective_note") or "Applies on next run.").strip(),
            )
    except Exception as exc:
        print(f"[ChannelConfig] Gemini planning fallback: {exc}")
    return {}, "Research completed; no structured AI changes proposed.", "Applies on next run."


def apply_validated_overrides(
    channel: str,
    proposed: dict[str, Any],
    user_prompt: str = "",
    research_summary: str = "",
    sources_used: list[str] | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """Validate and atomically apply overrides, recording exact diff in history."""
    norm = _normalize_channel_key(channel)
    if not norm:
        raise ValueError(f"Unknown channel: {channel}")

    accepted, rejected = validate_proposed_overrides(norm, proposed)
    store = load_overrides_store(path)
    targets = ["science", "finance", "night", "music"] if norm == "all" else [norm]

    diff: list[dict[str, Any]] = []
    for t in targets:
        ch_map = store["channels"].setdefault(t, {})
        for k, new_val in accepted.items():
            old_val = ch_map.get(k)
            if old_val != new_val:
                diff.append({"channel": t, "key": k, "old": old_val, "new": new_val})
                ch_map[k] = new_val

    stamp = now_ist()
    entry = {
        "change_id": f"chg_{stamp.strftime('%Y%m%d_%H%M%S')}",
        "at_ist": stamp.isoformat(),
        "channel": norm,
        "user_prompt": str(user_prompt or "")[:300],
        "research_summary": str(research_summary or "")[:300],
        "sources_used": list(sources_used or []),
        "diff": diff,
        "rejected_keys": rejected,
    }
    store["history"] = (list(store.get("history") or []) + [entry])[-MAX_HISTORY_ENTRIES:]
    _atomic_write_json(path or OVERRIDES_PATH, store)
    return entry


def format_change_summary(entry: dict[str, Any], grounding_mode: str = "feeds_only") -> str:
    """Format a plain-text (no parse_mode) Telegram summary for an applied change."""
    ch = str(entry.get("channel") or "?")
    display = CHANNEL_DISPLAY_NAMES.get(ch, ch)
    lines = [
        f"Channel: {display}",
        f"Change ID: {entry.get('change_id', '')}",
        f"Grounding: {grounding_mode}",
    ]
    rs = str(entry.get("research_summary") or "").strip()
    if rs:
        lines.append(f"Research: {rs}")
    srcs = entry.get("sources_used") or []
    if srcs:
        lines.append(f"Sources: {', '.join(str(s) for s in srcs[:5])}")
    diff = entry.get("diff") or []
    if diff:
        lines.append("Applied Changes:")
        for d in diff:
            lines.append(f"- {d.get('key')}: {d.get('old')} -> {d.get('new')}")
    else:
        lines.append("Applied Changes: none (already matched or no valid keys)")
    rej = entry.get("rejected_keys") or []
    if rej:
        lines.append(f"Rejected/Ignored: {', '.join(str(x) for x in rej)}")
    lines.append("Effective Next Run: yes")
    return "\n".join(lines)[:3800]


def research_and_apply_change(
    channel: str,
    user_prompt: str,
    path: Path | None = None,
) -> tuple[dict[str, Any], str]:
    """Run targeted free research, plan safe overrides via Gemini, validate, persist, and summarize."""
    norm = _normalize_channel_key(channel)
    if not norm:
        raise ValueError(f"Unknown channel: {channel}")
    findings, sources_used, grounding_mode = _run_channel_research(norm, user_prompt)
    current = get_effective_overrides(norm, path=path)
    proposed, research_summary, _effective_note = _plan_with_gemini(norm, current, user_prompt, findings)
    entry = apply_validated_overrides(
        norm,
        proposed,
        user_prompt=user_prompt,
        research_summary=research_summary,
        sources_used=sources_used,
        path=path,
    )
    return entry, format_change_summary(entry, grounding_mode=grounding_mode)


def revert_last_change(channel: str | None = None, path: Path | None = None) -> tuple[bool, str, list[dict[str, Any]]]:
    """Restore old values from the latest history entry (optionally filtered by channel)."""
    store = load_overrides_store(path)
    hist = list(store.get("history") or [])
    if not hist:
        return False, "No channel change history to undo.", []
    norm = _normalize_channel_key(channel) if channel else None
    target_idx = None
    for i in range(len(hist) - 1, -1, -1):
        if norm is None or hist[i].get("channel") == norm:
            target_idx = i
            break
    if target_idx is None:
        return False, f"No change history found for channel '{channel}'.", []

    entry = hist.pop(target_idx)
    reverted: list[dict[str, Any]] = []
    for d in reversed(entry.get("diff") or []):
        t_ch = d.get("channel") or entry.get("channel")
        if t_ch not in store["channels"]:
            continue
        k = d.get("key")
        old_val = d.get("old")
        if old_val is None:
            store["channels"][t_ch].pop(k, None)
        else:
            store["channels"][t_ch][k] = old_val
        reverted.append({"channel": t_ch, "key": k, "restored": old_val})

    store["history"] = hist
    _atomic_write_json(path or OVERRIDES_PATH, store)
    lines = [f"Reverted {entry.get('change_id', '')} ({entry.get('channel', '')}):"]
    for r in reverted:
        lines.append(f"- {r['channel']}.{r['key']} -> {r['restored']}")
    return True, "\n".join(lines), reverted


# --- Pending Telegram Inline-Button State (30-min TTL) ---

def save_tg_change_state(
    chat_id: str,
    selected_channel: str,
    pending_prompt: str = "",
    path: Path | None = None,
) -> dict[str, Any]:
    now = now_ist()
    expires = now + datetime.timedelta(minutes=CHANGE_STATE_TTL_MINUTES)
    payload = {
        "chat_id": str(chat_id),
        "selected_channel": str(selected_channel),
        "expires_at_ist": expires.isoformat(),
        "pending_prompt": str(pending_prompt or "")[:500],
    }
    _atomic_write_json(path or TG_CHANGE_STATE_PATH, payload)
    return payload


def load_tg_change_state(path: Path | None = None) -> dict[str, Any] | None:
    p = path or TG_CHANGE_STATE_PATH
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        exp = data.get("expires_at_ist") or ""
        if exp:
            dt = datetime.datetime.fromisoformat(str(exp))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST)
            if now_ist() > dt:
                clear_tg_change_state(p)
                return None
        return data
    except Exception as exc:
        print(f"[ChannelConfig] Failed to read tg_change_state: {exc}")
        return None


def clear_tg_change_state(path: Path | None = None) -> None:
    p = path or TG_CHANGE_STATE_PATH
    if p.exists():
        try:
            p.unlink()
        except OSError:
            pass

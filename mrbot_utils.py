"""Shared helpers for Mr.bot v3 (IST timezone, Gemini config/calls, canonical schemas, item parsing)."""
from __future__ import annotations

import datetime
import json
import os
import re
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
SERIES_DIR = ROOT / "series"
ASSETS_DIR = ROOT / "assets"

# Fixed IST timezone (never use ZoneInfo("Asia/Kolkata") on Windows without tzdata).
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

# Canonical Gemini model order (no deprecated 2.x / 3-flash-preview models).
GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

# Sampling parameters omitted upfront for gemini-3.5-flash-lite.
GEMINI_35_DISALLOWED_PARAMS = (
    "frequency_penalty",
    "presence_penalty",
    "temperature",
    "top_p",
    "top_k",
)

# Filename patterns for legacy day*, sci_day*, fin_day*, and series_* JSON items.
LEGACY_DAY_RE = re.compile(r"^day(\d+)(?:_([a-z]{2,3}(?:-[a-z]{2,4})?))?\.json$", re.IGNORECASE)
SCI_DAY_RE = re.compile(r"^sci_day(\d+)(?:_([a-z]{2,3}(?:-[a-z]{2,4})?))?\.json$", re.IGNORECASE)
FIN_DAY_RE = re.compile(r"^fin_day(\d+)(?:_([a-z]{2,3}(?:-[a-z]{2,4})?))?\.json$", re.IGNORECASE)
SERIES_JSON_RE = re.compile(
    r"^series_(\d{4}-\d{2})_ep(\d{2,3})(?:_([a-z]{2,3}(?:-[a-z]{2,4})?))?\.json$",
    re.IGNORECASE,
)

NON_ITEM_JSONS = {
    "analytics.json",
    "performance_summary.json",
    "strategy_profile.json",
    "tg_state.json",
}

BANNED_OPENERS = (
    "did you know",
    "welcome",
    "today",
    "yesterday we saw",
    "in this video",
    "ever wonder",
    "let's dive",
    "lets dive",
    "last time on",
    "previously on",
    "as we saw yesterday",
    "hey guys",
    "hello everyone",
)


def now_ist() -> datetime.datetime:
    return datetime.datetime.now(IST)


def today_ist_str() -> str:
    return now_ist().strftime("%Y-%m-%d")


def now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def now_utc_iso() -> str:
    return now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(ts: str | None) -> datetime.datetime | None:
    if not ts:
        return None
    try:
        clean = str(ts).strip().replace("Z", "+00:00")
        clean = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", clean)
        dt = datetime.datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def read_json(path: Path, default: Any = None) -> dict:
    if default is None:
        default = {}
    if not path.exists():
        return dict(default) if isinstance(default, dict) else default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        print(f"[JSON] Failed reading {path.name}: {exc}")
        return dict(default) if isinstance(default, dict) else default


def write_json(path: Path, payload: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def parse_item_filename(name: str) -> dict | None:
    """Parse legacy day*, sci_day*, or series_* JSON filename into normalized metadata."""
    if name in NON_ITEM_JSONS or not name.lower().endswith(".json"):
        return None

    m = SCI_DAY_RE.match(name)
    if m:
        return {
            "cohort": "science",
            "kind": "sci_day",
            "day": int(m.group(1)),
            "lang": (m.group(2) or "en").lower(),
            "has_lang_suffix": bool(m.group(2)),
            "stem": Path(name).stem,
        }

    m = FIN_DAY_RE.match(name)
    if m:
        return {
            "cohort": "finance",
            "kind": "fin_day",
            "day": int(m.group(1)),
            "lang": (m.group(2) or "en").lower(),
            "has_lang_suffix": bool(m.group(2)),
            "stem": Path(name).stem,
        }

    m = LEGACY_DAY_RE.match(name)
    if m:
        return {
            "cohort": "science",
            "kind": "legacy_day",
            "day": int(m.group(1)),
            "lang": (m.group(2) or "en").lower(),
            "has_lang_suffix": bool(m.group(2)),
            "stem": Path(name).stem,
        }

    m = SERIES_JSON_RE.match(name)
    if m:
        return {
            "cohort": "series",
            "kind": "series",
            "month_key": m.group(1),
            "episode": int(m.group(2)),
            "lang": (m.group(3) or "en").lower(),
            "has_lang_suffix": bool(m.group(3)),
            "stem": Path(name).stem,
        }

    return None


def iter_all_item_jsons(out_dir: Path | None = None, include_legacy_shadowed: bool = False) -> list[tuple[Path, dict]]:
    """Yield (path, parsed_info) for legacy day*, sci_day*, and series_* JSONs."""
    target = out_dir or OUT_DIR
    if not target.exists():
        return []

    raw: list[tuple[Path, dict]] = []
    shadowed_legacy_days: set[int] = set()
    for p in sorted(target.glob("*.json")):
        info = parse_item_filename(p.name)
        if not info:
            continue
        if info["kind"] == "legacy_day" and info["has_lang_suffix"]:
            shadowed_legacy_days.add(info["day"])
        raw.append((p, info))

    results: list[tuple[Path, dict]] = []
    for p, info in raw:
        if (
            not include_legacy_shadowed
            and info["kind"] == "legacy_day"
            and not info["has_lang_suffix"]
            and info["day"] in shadowed_legacy_days
        ):
            continue
        results.append((p, info))
    return results


def next_science_day(out_dir: Path | None = None, today_str: str | None = None, reuse_today: bool = True) -> int:
    """Compute next science day number across BOTH legacy day*.json AND sci_day*.json.

    If reuse_today=True and today's IST date already has a sci_day*, reuse that D.
    Day 15 -> 16, never resets.
    """
    target = out_dir or OUT_DIR
    today = today_str or today_ist_str()
    max_day = 0
    today_sci_days: list[int] = []

    for p, info in iter_all_item_jsons(target, include_legacy_shadowed=True):
        if info["cohort"] != "science":
            continue
        d_num = int(info["day"])
        if d_num > max_day:
            max_day = d_num
        if reuse_today and info["kind"] == "sci_day":
            data = read_json(p)
            gen_date = str(data.get("_generated_date") or "")
            pub_at = str(data.get("_published_at") or "")
            if gen_date == today or pub_at.startswith(today):
                today_sci_days.append(d_num)

    if reuse_today and today_sci_days:
        return max(today_sci_days)
    return max_day + 1 if max_day > 0 else 1


def find_today_science_day(out_dir: Path | None = None, today_str: str | None = None) -> int | None:
    """Find today's existing sci_day number (for science_midday reuse)."""
    target = out_dir or OUT_DIR
    today = today_str or today_ist_str()
    matches: list[int] = []
    for p, info in iter_all_item_jsons(target, include_legacy_shadowed=True):
        if info["kind"] != "sci_day":
            continue
        data = read_json(p)
        if str(data.get("_generated_date") or "") == today or str(data.get("_published_at") or "").startswith(today):
            matches.append(int(info["day"]))
    return max(matches) if matches else None


def next_finance_day(out_dir: Path | None = None, today_str: str | None = None, reuse_today: bool = True) -> int:
    """Compute next finance day number across fin_day*.json (reuses today's if reuse_today=True)."""
    target = out_dir or OUT_DIR
    today = today_str or today_ist_str()
    max_day = 0
    today_fin_days: list[int] = []

    for p, info in iter_all_item_jsons(target, include_legacy_shadowed=True):
        if info["cohort"] != "finance":
            continue
        d_num = int(info["day"])
        if d_num > max_day:
            max_day = d_num
        if reuse_today and info["kind"] == "fin_day":
            data = read_json(p)
            gen_date = str(data.get("_generated_date") or "")
            pub_at = str(data.get("_published_at") or "")
            if gen_date == today or pub_at.startswith(today):
                today_fin_days.append(d_num)

    if reuse_today and today_fin_days:
        return max(today_fin_days)
    return max_day + 1 if max_day > 0 else 1


def find_today_finance_day(out_dir: Path | None = None, today_str: str | None = None) -> int | None:
    """Find today's existing fin_day number."""
    target = out_dir or OUT_DIR
    today = today_str or today_ist_str()
    matches: list[int] = []
    for p, info in iter_all_item_jsons(target, include_legacy_shadowed=True):
        if info["kind"] != "fin_day":
            continue
        data = read_json(p)
        if str(data.get("_generated_date") or "") == today or str(data.get("_published_at") or "").startswith(today):
            matches.append(int(info["day"]))
    return max(matches) if matches else None


def build_gemini_config(
    model_name: str,
    response_mime_type: str = "application/json",
    temperature: float | None = None,
    thinking_level: str | None = None,
) -> dict[str, Any]:
    """Build GenerateContentConfig kwargs safe for the target Gemini model.

    For gemini-3.5-flash-lite, strictly omits all 5 sampling params
    (frequency_penalty, presence_penalty, temperature, top_p, top_k).
    If thinking_level is supplied, uses thinking_level and NEVER thinking_budget.
    """
    kwargs: dict[str, Any] = {}
    if response_mime_type:
        kwargs["response_mime_type"] = response_mime_type

    is_35 = "gemini-3.5" in (model_name or "").lower()
    if not is_35 and temperature is not None:
        kwargs["temperature"] = temperature

    if thinking_level:
        kwargs["thinking_config"] = {"thinking_level": thinking_level}

    # Defensive assertion: never leak disallowed sampling params to gemini-3.5-flash-lite.
    if is_35:
        for bad in GEMINI_35_DISALLOWED_PARAMS:
            kwargs.pop(bad, None)

    return kwargs


def _make_genai_config_obj(types_mod, cfg_kwargs: dict[str, Any]):
    clean = dict(cfg_kwargs)
    tc = clean.pop("thinking_config", None)
    if tc and hasattr(types_mod, "ThinkingConfig"):
        tc_fields = getattr(types_mod.ThinkingConfig, "model_fields", {})
        if "thinking_level" in tc and "thinking_level" in tc_fields:
            clean["thinking_config"] = types_mod.ThinkingConfig(thinking_level=tc["thinking_level"])
    # Strip any field not supported by the installed SDK version.
    gcc_fields = getattr(types_mod.GenerateContentConfig, "model_fields", None)
    if gcc_fields is not None:
        clean = {k: v for k, v in clean.items() if k in gcc_fields}
    return types_mod.GenerateContentConfig(**clean)


def discover_gemini_models(client) -> list[str]:
    discovered: list[str] = []
    try:
        for m in client.models.list():
            name = (getattr(m, "name", "") or "").replace("models/", "")
            methods = getattr(m, "supported_generation_methods", None) or []
            if "flash" in name.lower() and "gemini-3" in name.lower() and (not methods or "generateContent" in methods):
                discovered.append(name)
    except Exception as exc:
        print(f"[Gemini] Model discovery warning: {exc}")
    return discovered


def call_gemini_generate(
    contents: Any,
    response_mime_type: str = "application/json",
    temperature: float | None = 0.25,
    thinking_level: str | None = None,
    models: list[str] | None = None,
    max_attempts: int = 2,
) -> tuple[str, str]:
    """Call Gemini with model fallback and safe per-model config. Returns (text, model_used)."""
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not gemini_key:
        raise RuntimeError("GEMINI_API_KEY not set")

    from google import genai
    from google.genai import types

    # Ensure we never send a trailing model-role turn when contents is a list of dicts/Content.
    if isinstance(contents, list) and contents:
        last = contents[-1]
        role = last.get("role") if isinstance(last, dict) else getattr(last, "role", None)
        if str(role or "").lower() == "model":
            raise ValueError("Refusing to send trailing 'model'-role turn to Gemini API.")

    client = genai.Client(api_key=gemini_key)
    candidates = list(models or GEMINI_MODELS)
    tried: set[str] = set()
    errors: list[str] = []
    idx = 0

    while idx < len(candidates):
        model_name = candidates[idx]
        idx += 1
        if model_name in tried:
            continue
        tried.add(model_name)

        cfg_kwargs = build_gemini_config(
            model_name,
            response_mime_type=response_mime_type,
            temperature=temperature,
            thinking_level=thinking_level,
        )
        cfg = _make_genai_config_obj(types, cfg_kwargs)

        for attempt in range(max_attempts):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=cfg,
                )
                return str(resp.text or ""), model_name
            except Exception as exc:
                err_str = str(exc)
                errors.append(f"Gemini/{model_name}: {err_str[:220]}")
                print(f"[Gemini] {model_name} attempt {attempt + 1} failed: {err_str[:180]}")
                if "404" in err_str or "NOT_FOUND" in err_str:
                    for extra in discover_gemini_models(client):
                        if extra not in tried:
                            candidates.append(extra)
                    break
                if "429" in err_str or "quota" in err_str.lower() or "rate" in err_str.lower():
                    if attempt + 1 < max_attempts:
                        time.sleep(8 * (attempt + 1))
                        continue
                break

    raise RuntimeError("All Gemini models failed: " + " | ".join(errors[-4:]))


def build_canonical_scorecard(
    runtime_s: float | None,
    qa_status: str,
    mean_db: float | None,
    sfx_cues: int | None,
    broll_score: float | None,
    sync_mode: str,
    lufs_target: float | None = None,
) -> dict[str, Any]:
    """Single canonical scorecard schema written by make_video.py and read by tg_bridge.py."""
    return {
        "runtime_s": round(float(runtime_s), 2) if runtime_s is not None else None,
        "qa_status": str(qa_status or "UNKNOWN"),
        "mean_db": round(float(mean_db), 1) if mean_db is not None else None,
        "sfx_cues": int(sfx_cues) if sfx_cues is not None else 0,
        "broll_score": round(float(broll_score), 1) if broll_score is not None else None,
        "sync_mode": str(sync_mode or "proportional"),
        "lufs_target": float(lufs_target) if lufs_target is not None else None,
    }


def extract_canonical_scorecard(data: dict) -> dict[str, Any]:
    """Read canonical scorecard fields with full legacy-key fallbacks."""
    sources = []
    for cand in (
        data,
        data.get("scorecard"),
        data.get("qa_report"),
        data.get("qa"),
        data.get("video_qa"),
    ):
        if isinstance(cand, dict):
            sources.append(cand)

    def _pick(*keys, default=None):
        for src in sources:
            for k in keys:
                val = src.get(k)
                if val is not None and val != "":
                    return val
        return default

    runtime_s = _pick("runtime_s", "runtime_sec", "duration_sec", "actual_duration_sec", "actual_duration", "est_runtime_sec", "est_duration")
    qa_status = _pick("qa_status")
    if not qa_status:
        qa_passed = _pick("qa_passed", "passed")
        qa_status = "PASS" if qa_passed is True else ("FAIL" if qa_passed is False else "OK")
    mean_db = _pick("mean_db", "qa_mean_db", "mean_volume_db")
    sfx_cues = _pick("sfx_cues", "sfx_count")
    sfx_active = _pick("sfx_active", default=bool(sfx_cues))
    broll_score = _pick("broll_score", "avg_broll_score", "broll_match_score")
    sync_mode = _pick("sync_mode", "word_sync_mode", "caption_sync", default="proportional")
    lufs_target = _pick("lufs_target")

    return {
        "runtime_s": float(runtime_s) if runtime_s is not None else None,
        "qa_status": str(qa_status),
        "mean_db": float(mean_db) if mean_db is not None else None,
        "sfx_cues": int(sfx_cues) if sfx_cues is not None else (None if not sfx_active else 0),
        "sfx_active": bool(sfx_active or (sfx_cues is not None and int(sfx_cues) > 0)),
        "broll_score": float(broll_score) if broll_score is not None else None,
        "sync_mode": str(sync_mode),
        "lufs_target": float(lufs_target) if lufs_target is not None else None,
    }


def extract_all_used_topics(out_dir: Path | None = None) -> set[str]:
    used: set[str] = set()
    for p, _ in iter_all_item_jsons(out_dir, include_legacy_shadowed=True):
        data = read_json(p)
        for key in ("topic", "wiki_title"):
            val = str(data.get(key) or "").strip().lower()
            if val:
                used.add(val)
    return used


def extract_platform_ids(data: dict) -> dict[str, str]:
    """Normalize yt/ig/fb IDs across legacy and v3 schemas."""
    pub_res = data.get("published_results") if isinstance(data.get("published_results"), dict) else {}
    yt_id = str(data.get("yt_video_id") or "").strip()
    if not yt_id and pub_res.get("youtube"):
        m = re.search(r"(?:shorts/|youtu\.be/|[?&]v=)([A-Za-z0-9_-]{8,15})", str(pub_res["youtube"]))
        if m:
            yt_id = m.group(1)
    ig_id = str(data.get("ig_media_id") or pub_res.get("instagram") or "").strip()
    fb_id = str(data.get("fb_video_id") or data.get("fb_reel_id") or pub_res.get("facebook") or "").strip()
    fb_post_id = str(data.get("fb_post_id") or "").strip()
    return {
        "yt_video_id": yt_id,
        "ig_media_id": ig_id,
        "fb_video_id": fb_id,
        "fb_post_id": fb_post_id,
    }

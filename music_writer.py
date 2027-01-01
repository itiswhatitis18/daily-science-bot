"""Original multilingual 15-30s hook & packaging generator (schema v2)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from mrbot_utils import GEMINI_MODELS, call_gemini_generate, now_ist

ROOT = Path(__file__).resolve().parent
QUEUE_DIR = ROOT / "out" / "music_queue"

BANNED_PHRASES: tuple[str, ...] = (
    "ai song day 1",
    "comment yes",
    "tag 3 friends",
    "like for part 2",
    "voice clone",
    "sound like",
    "cover of",
    "remix of",
)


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


def parse_lrc_timings(lrc_text: str, duration_s: float = 20.0) -> list[dict[str, Any]]:
    """Parse standard [MM:SS.xx] LRC lines into monotonic start/end timing dicts."""
    entries: list[tuple[float, str]] = []
    for raw in (lrc_text or "").splitlines():
        m = re.match(r"^\s*\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\]\s*(.+?)\s*$", raw)
        if not m:
            continue
        mins = int(m.group(1))
        secs = int(m.group(2))
        frac_str = m.group(3) or "0"
        frac = int(frac_str) / (10 ** len(frac_str))
        t = round(mins * 60 + secs + frac, 3)
        line = m.group(4).strip()
        if line:
            entries.append((t, line))
    entries.sort(key=lambda x: x[0])
    out: list[dict[str, Any]] = []
    for i, (start, text) in enumerate(entries):
        end = entries[i + 1][0] if i + 1 < len(entries) else max(start + 1.0, float(duration_s))
        if end <= start:
            end = start + 0.8
        out.append({"start": round(start, 3), "end": round(min(end, max(float(duration_s), start + 0.8)), 3), "text": text})
    return out


def validate_music_hook(payload: dict[str, Any]) -> tuple[bool, list[str]]:
    """Validate original multilingual hook payload against length, line, and policy rules."""
    reasons: list[str] = []
    if not isinstance(payload, dict):
        return False, ["payload_not_dict"]

    dur = payload.get("target_duration_s", payload.get("duration_s", 20))
    try:
        dur_f = float(dur)
    except (TypeError, ValueError):
        dur_f = 0.0
    if dur_f < 15.0 or dur_f > 30.0:
        reasons.append(f"duration_out_of_range:{dur_f}")

    lines_rom = payload.get("lines_romanized") or payload.get("lines_tanglish") or []
    lines_nat = payload.get("lines_native") or payload.get("lines_tamil") or []
    lines = [str(x).strip() for x in (lines_rom or lines_nat) if str(x).strip()]
    if len(lines) < 4 or len(lines) > 8:
        reasons.append(f"line_count_out_of_range:{len(lines)}")
    for idx, ln in enumerate(lines):
        if len(ln.split()) > 12:
            reasons.append(f"line_too_long:{idx}")

    blob = " ".join(
        [
            str(payload.get("title") or ""),
            str(payload.get("caption") or ""),
            " ".join(lines),
            " ".join(str(x) for x in (payload.get("english_gloss") or [])),
        ]
    ).lower()
    for phrase in BANNED_PHRASES:
        if phrase in blob:
            reasons.append(f"banned_phrase:{phrase}")

    return (len(reasons) == 0), reasons


def _make_slug(language: str, mood: str) -> str:
    stamp = now_ist().strftime("%Y%m%d_%H%M%S")
    safe_lang = re.sub(r"[^a-z0-9]+", "", (language or "en").lower())[:6] or "en"
    safe_mood = re.sub(r"[^a-z0-9]+", "", (mood or "warm").lower())[:12] or "warm"
    return f"{safe_lang}_{safe_mood}_{stamp}"


def generate_music_hook(
    language: str = "en",
    mood: str = "warm",
    genre: str = "pop",
    bpm_range: str = "100-116",
    hook_pattern: str = "question_loop",
    target_duration_s: int = 20,
    overrides: dict[str, Any] | None = None,
    save: bool = True,
    queue_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate a compact original chorus hook JSON (schema v2) with legacy key compatibility."""
    if overrides is None:
        try:
            import channel_config
            overrides = channel_config.get_effective_overrides("music")
        except Exception:
            overrides = {}

    dur = int(max(15, min(30, int(overrides.get("target_duration_s") or target_duration_s))))
    show_gloss = bool(overrides.get("show_english_gloss", True)) and language != "en"
    topic_focus = str(overrides.get("topic_focus") or "").strip()
    hook_style = str(overrides.get("hook_style") or hook_pattern).strip()

    prompt = (
        f"Write an ORIGINAL {dur}-second short-form chorus hook (4 to 6 short punchy lines) in language='{language}'.\n"
        f"Mood: {mood} | Genre: {genre} | BPM: {bpm_range} | Hook mechanic: {hook_style}\n"
        f"Topic focus: {topic_focus or 'universal late-night feeling or momentum'}\n"
        "Line 1 must stop the scroll within 1.5s and loop seamlessly from the last line.\n"
        "Do NOT copy real songs, do NOT mention AI, and do NOT use engagement bait.\n"
        "Return STRICT JSON with keys: title, caption, lines_romanized (list[str]), lines_native (list[str]), "
        "english_gloss (list[str]), hashtags (list[str])."
    )
    parsed: dict[str, Any] = {}
    try:
        raw = call_gemini_generate(prompt, models=GEMINI_MODELS)
        obj = json.loads(_strip_json_fences(raw))
        if isinstance(obj, dict):
            parsed = obj
    except Exception as exc:
        print(f"[MusicWriter] Gemini fallback: {exc}")

    lines_rom = [str(x).strip() for x in (parsed.get("lines_romanized") or []) if str(x).strip()][:6]
    if len(lines_rom) < 4:
        lines_rom = [
            "Still awake when the city goes quiet",
            "Chasing a spark through the window light",
            "One more turn till the skyline breaks",
            "Still awake when the city goes quiet",
        ]
    lines_nat = [str(x).strip() for x in (parsed.get("lines_native") or lines_rom) if str(x).strip()][:6]
    gloss = [str(x).strip() for x in (parsed.get("english_gloss") or []) if str(x).strip()][:6] if show_gloss else []

    hashtags = [str(t).strip() for t in (parsed.get("hashtags") or []) if str(t).strip()][:5]
    if not hashtags:
        hashtags = ["#newmusic", "#shortloop", f"#{mood.replace('_', '')}", "#musicreels"]

    slug = _make_slug(language, mood)
    payload: dict[str, Any] = {
        "schema": 2,
        "slug": slug,
        "status": "draft_needs_audio",
        "created_at_ist": now_ist().isoformat(),
        "language": language,
        "mood": mood,
        "genre": genre,
        "bpm_range": bpm_range,
        "hook_pattern": hook_pattern,
        "target_duration_s": dur,
        "title": str(parsed.get("title") or f"Midnight Loop ({mood})")[:80],
        "caption": str(parsed.get("caption") or f"Original {dur}s loop.")[:180],
        "lines_romanized": lines_rom,
        "lines_native": lines_nat,
        "english_gloss": gloss,
        # Legacy compatibility keys
        "lines_tamil": lines_nat if language == "ta" else [],
        "lines_tanglish": lines_rom if language == "ta" else [],
        "hashtags": hashtags,
        "qa_score": 0.0,
        "autopublish_eligible": False,
        "published": {"yt": "", "ig": "", "fb": ""},
        "metrics": {},
    }
    ok, reasons = validate_music_hook(payload)
    payload["validation_ok"] = ok
    payload["validation_reasons"] = reasons

    if save:
        qd = queue_dir or QUEUE_DIR
        _atomic_write_json(qd / f"{slug}.json", payload)
    return payload

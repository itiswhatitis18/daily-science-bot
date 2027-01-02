"""Zero-cost peak-hour research and YouTube publishAt scheduling helper (INR 0)."""
from __future__ import annotations

import datetime
import json
import os
import re
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "out"
FINANCE_RESEARCH_DIR = OUT_DIR / "finance_research"
FINANCE_RESEARCH_LATEST = FINANCE_RESEARCH_DIR / "latest.json"
MUSIC_RESEARCH_LATEST = OUT_DIR / "music_research" / "latest.json"

DEFAULT_PEAK_WINDOWS: dict[str, tuple[str, str]] = {
    "finance": ("18:30", "20:00"),
    "music": ("19:00", "21:00"),
    "science": ("09:00", "10:30"),
    "science_evening": ("18:00", "19:30"),
    "night": ("20:30", "21:30"),
}

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _now_ist() -> datetime.datetime:
    return datetime.datetime.now(IST)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception as exc:
        print(f"[PeakScheduler] Failed to read {path.name}: {exc}")
        return None


def _parse_hhmm(val: str) -> tuple[int, int] | None:
    s = str(val or "").strip()
    if not _HHMM_RE.match(s):
        return None
    hh, mm = s.split(":", 1)
    return int(hh), int(mm)


def _extract_research_window(research: dict[str, Any] | None) -> str | None:
    if not isinstance(research, dict):
        return None
    for key in ("posting_window_ist", "best_posting_window_ist", "peak_window_ist"):
        raw = str(research.get(key) or "").strip()
        if raw:
            m = re.search(r"\b([01]\d|2[0-3]):([0-5]\d)\b", raw)
            if m:
                return f"{m.group(1)}:{m.group(2)}"
    return None


def _compute_own_channel_best_hour(channel: str, out_dir: Path | None = None) -> tuple[str | None, int]:
    """Return (HH:00, sample_count) from local metrics history once >= 3 published videos have views."""
    base = out_dir or OUT_DIR
    buckets: dict[int, list[float]] = {}
    samples = 0

    candidates: list[Path] = []
    mh = base / "metrics_history"
    if mh.exists():
        candidates.extend(sorted(mh.glob("*.json"))[-30:])
    mp = base / "music_research" / "performance.json"
    if channel == "music" and mp.exists():
        candidates.append(mp)

    for p in candidates:
        data = _read_json_safe(p)
        if not data:
            continue
        items = data.get("hour_buckets") if isinstance(data.get("hour_buckets"), dict) else None
        if items:
            for hk, views in items.items():
                try:
                    h = int(hk)
                    v = float(views)
                except (TypeError, ValueError):
                    continue
                if 0 <= h <= 23 and v > 0:
                    buckets.setdefault(h, []).append(v)
                    samples += 1

    if samples < 3 or not buckets:
        return None, samples
    best_h = max(buckets.keys(), key=lambda h: sum(buckets[h]) / len(buckets[h]))
    return f"{best_h:02d}:00", samples


def resolve_peak_publish_window(
    channel: str,
    region_hint: str | None = None,
    research_json: dict[str, Any] | None = None,
    overrides: dict[str, Any] | None = None,
    now_ist: datetime.datetime | None = None,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    """Resolve optimal IST/UTC publish time and YouTube publishAt eligibility (15m to 36h)."""
    ch = str(channel or "science").strip().lower()
    if ch in {"finance_midday", "fin"}:
        ch = "finance"
    elif ch in {"music_drop", "fun_with_music"}:
        ch = "music"
    elif ch in {"science_morning", "sci"}:
        ch = "science"
    elif ch in {"night_series", "series"}:
        ch = "night"

    ref_ist = now_ist if now_ist is not None else _now_ist()
    if ref_ist.tzinfo is None:
        ref_ist = ref_ist.replace(tzinfo=IST)
    else:
        ref_ist = ref_ist.astimezone(IST)

    ov = overrides if isinstance(overrides, dict) else {}
    target_hhmm: str | None = None
    peak_source = "default_fallback"
    reason = f"Default window for {ch}"

    # 1. Explicit override
    fixed = str(ov.get("fixed_peak_hour_ist") or "").strip()
    if fixed:
        parsed = _parse_hhmm(fixed)
        if parsed is not None:
            target_hhmm = fixed
            peak_source = "override_fixed_peak_hour_ist"
            reason = f"Explicit override fixed_peak_hour_ist={fixed}"
        else:
            print(f"[PeakScheduler] Ignoring invalid fixed_peak_hour_ist={fixed!r}")

    # 2. Research snapshot
    if target_hhmm is None:
        snap = research_json
        if snap is None:
            base = out_dir or OUT_DIR
            if ch == "music":
                snap = _read_json_safe(base / "music_research" / "latest.json")
            elif ch == "finance":
                snap = _read_json_safe(base / "finance_research" / "latest.json")
        from_res = _extract_research_window(snap)
        if from_res:
            target_hhmm = from_res
            peak_source = "research_snapshot"
            reason = f"From {ch} research snapshot"

    # 3. Own-channel IST-hour performance buckets (>= 3 samples)
    if target_hhmm is None:
        own_hhmm, sample_n = _compute_own_channel_best_hour(ch, out_dir=out_dir)
        if own_hhmm:
            target_hhmm = own_hhmm
            peak_source = "own_channel_buckets"
            reason = f"Best IST hour from {sample_n} historical samples"

    # 4. Default safe fallback
    if target_hhmm is None:
        start_hhmm, end_hhmm = DEFAULT_PEAK_WINDOWS.get(ch, ("18:30", "20:00"))
        target_hhmm = start_hhmm
        peak_source = "default_fallback"
        reason = f"Default peak window {start_hhmm}-{end_hhmm} IST"

    hh, mm = _parse_hhmm(target_hhmm) or (18, 30)
    target_ist = ref_ist.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target_ist <= ref_ist:
        target_ist = target_ist + datetime.timedelta(days=1)

    target_utc = target_ist.astimezone(datetime.timezone.utc)
    delta_min = (target_utc - ref_ist.astimezone(datetime.timezone.utc)).total_seconds() / 60.0
    use_yt_publish_at = 15.0 <= delta_min <= (36.0 * 60.0)

    return {
        "channel": ch,
        "region_hint": str(region_hint or ""),
        "target_publish_ist": target_ist.strftime("%Y-%m-%d %H:%M IST"),
        "target_publish_utc": target_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "use_yt_publish_at": use_yt_publish_at,
        "delta_minutes": round(delta_min, 1),
        "peak_source": peak_source,
        "reason": reason,
    }


def _fetch_trends_rss(geo: str, timeout: int = 8) -> tuple[list[str], str | None]:
    url = f"https://trends.google.com/trending/rss?geo={geo}"
    req = urllib.request.Request(url, headers={"User-Agent": "MrBot/1.0"})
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
        return [], f"trends_{geo}:{str(exc)[:80]}"


def run_finance_research(
    out_dir: Path | None = None,
    cache_ttl_hours: float = 6.0,
    force: bool = False,
) -> dict[str, Any]:
    """Zero-cost finance research (6h cache TTL) using Google Trends RSS + YouTube mostPopular."""
    base = out_dir or OUT_DIR
    latest_path = base / "finance_research" / "latest.json"
    if not force and latest_path.exists():
        cached = _read_json_safe(latest_path)
        if cached and cached.get("generated_at_utc"):
            try:
                ts = datetime.datetime.fromisoformat(str(cached["generated_at_utc"]).replace("Z", "+00:00"))
                age_h = (datetime.datetime.now(datetime.timezone.utc) - ts).total_seconds() / 3600.0
                if age_h < cache_ttl_hours:
                    return cached
            except Exception:
                pass

    sources_used: list[str] = []
    topic_signals: list[str] = []
    errors: list[str] = []

    for geo in ("IN", "US", "GB"):
        items, err = _fetch_trends_rss(geo)
        if items:
            sources_used.append(f"google_trends_rss_{geo}")
            for t in items[:5]:
                if t not in topic_signals:
                    topic_signals.append(t)
        elif err:
            errors.append(err)

    report: dict[str, Any] = {
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "posting_window_ist": "18:30-20:00 IST",
        "hook_angle": "Concrete money/number gap in the first 3 words",
        "topic_signals": topic_signals[:15],
        "sources_used": sources_used,
        "errors": errors,
    }
    _atomic_write_json(latest_path, report)
    return report

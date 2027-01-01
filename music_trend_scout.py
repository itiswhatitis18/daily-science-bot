"""Zero-cost global music trend research & opportunity ranker (INR 0, strict MUSIC_* isolation)."""
from __future__ import annotations

import datetime
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from mrbot_utils import GEMINI_MODELS, IST, call_gemini_generate, now_ist

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
RESEARCH_DIR = OUT_DIR / "music_research"
QUEUE_DIR = OUT_DIR / "music_queue"
LATEST_PATH = RESEARCH_DIR / "latest.json"
HISTORY_PATH = RESEARCH_DIR / "history_compact.json"
PERFORMANCE_PATH = RESEARCH_DIR / "performance.json"

DEFAULT_REGIONS = ("US", "IN", "GB", "KR", "BR", "MX")
CACHE_TTL_HOURS = 6
MAX_HISTORY_RUNS = 30
USER_AGENT = "MrBotMusicScout/1.0 (+https://github.com/daily-science-bot)"

REGION_TO_LANG: dict[str, str] = {
    "US": "en",
    "GB": "en",
    "IN": "hi",
    "KR": "ko",
    "BR": "pt",
    "MX": "es",
}

LANGUAGE_POOL: tuple[str, ...] = ("en", "es", "hi", "ta", "ko", "pt", "te", "ml", "fr")

DEFAULT_ARCHETYPES: list[dict[str, Any]] = [
    {"language": "en", "mood": "night_neon", "genre": "synthpop", "bpm_range": "116-124", "hook_pattern": "question_loop", "ideal_length_s": 20, "posting_window_ist": "19:30-21:30"},
    {"language": "es", "mood": "warm", "genre": "latin_pop", "bpm_range": "96-108", "hook_pattern": "call_and_response", "ideal_length_s": 18, "posting_window_ist": "20:00-22:00"},
    {"language": "hi", "mood": "rainy_blue", "genre": "lofi_indie", "bpm_range": "82-92", "hook_pattern": "nostalgia_repeat", "ideal_length_s": 22, "posting_window_ist": "18:30-21:00"},
    {"language": "ta", "mood": "high_energy", "genre": "kuthu_pop", "bpm_range": "124-136", "hook_pattern": "beat_drop_punch", "ideal_length_s": 18, "posting_window_ist": "19:00-21:00"},
    {"language": "ko", "mood": "minimal", "genre": "k_rnb", "bpm_range": "94-104", "hook_pattern": "whisper_hook", "ideal_length_s": 19, "posting_window_ist": "18:00-20:30"},
    {"language": "pt", "mood": "warm", "genre": "pop_groove", "bpm_range": "104-116", "hook_pattern": "chant_loop", "ideal_length_s": 18, "posting_window_ist": "20:30-22:30"},
    {"language": "te", "mood": "high_energy", "genre": "melodic_beat", "bpm_range": "118-128", "hook_pattern": "double_hook", "ideal_length_s": 20, "posting_window_ist": "19:00-21:00"},
    {"language": "ml", "mood": "rainy_blue", "genre": "acoustic_indie", "bpm_range": "78-88", "hook_pattern": "soft_refrain", "ideal_length_s": 24, "posting_window_ist": "19:30-21:30"},
    {"language": "fr", "mood": "night_neon", "genre": "french_house", "bpm_range": "118-126", "hook_pattern": "filter_loop", "ideal_length_s": 19, "posting_window_ist": "20:00-22:00"},
]


def _atomic_write_json(path: Path, payload: dict[str, Any] | list[Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _http_get_text(url: str, timeout: int = 10, retries: int = 1) -> str:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code in {403, 429} or attempt >= retries:
                raise
        except Exception as exc:
            last_err = exc
            if attempt >= retries:
                raise
    raise last_err or RuntimeError("http_get_failed")


def _strip_copyrighted_fields(text: str) -> str:
    """Keep high-level pattern descriptors only; scrub quoted lyric snippets."""
    cleaned = re.sub(r"\"[^\"]{8,}\"", "", str(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()[:120]


def fetch_youtube_popular_music(
    api_key: str,
    regions: tuple[str, ...] = DEFAULT_REGIONS,
    deep: bool = False,
) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Fetch videos.list(chart=mostPopular, videoCategoryId=10) at 1 quota unit per region."""
    if not api_key:
        return [], 0, ["youtube_api_key_missing"]
    signals: list[dict[str, Any]] = []
    errors: list[str] = []
    quota_used = 0
    for region in regions:
        params = urllib.parse.urlencode({
            "part": "snippet,statistics",
            "chart": "mostPopular",
            "videoCategoryId": "10",
            "regionCode": region,
            "maxResults": 15,
            "key": api_key,
        })
        url = f"https://www.googleapis.com/youtube/v3/videos?{params}"
        try:
            body = json.loads(_http_get_text(url, timeout=10, retries=1))
            quota_used += 1
            items = body.get("items") or []
            total_views = 0
            for it in items:
                stats = it.get("statistics") or {}
                try:
                    total_views += int(stats.get("viewCount") or 0)
                except (TypeError, ValueError):
                    pass
            avg_views = total_views / max(1, len(items))
            signals.append({
                "source": "youtube_most_popular",
                "region": region,
                "language": REGION_TO_LANG.get(region, "en"),
                "item_count": len(items),
                "avg_views": round(avg_views, 0),
                "trend_velocity": round(min(1.0, avg_views / 5_000_000.0), 3),
            })
        except Exception as exc:
            errors.append(f"yt_{region}:{str(exc)[:80]}")
    # Optional single search.list only when --deep is explicitly requested
    if deep and api_key:
        params = urllib.parse.urlencode({
            "part": "snippet",
            "type": "video",
            "videoCategoryId": "10",
            "q": "viral short chorus loop",
            "maxResults": 5,
            "key": api_key,
        })
        try:
            _http_get_text(f"https://www.googleapis.com/youtube/v3/search?{params}", timeout=10, retries=0)
            quota_used += 100
        except Exception as exc:
            errors.append(f"yt_deep_search:{str(exc)[:80]}")
    return signals, quota_used, errors


def fetch_google_trends_rss(geos: tuple[str, ...] = ("US", "IN", "GB", "KR")) -> tuple[list[dict[str, Any]], list[str]]:
    signals: list[dict[str, Any]] = []
    errors: list[str] = []
    for geo in geos:
        url = f"https://trends.google.com/trending/rss?geo={geo}"
        try:
            xml_text = _http_get_text(url, timeout=10, retries=1)
            root = ET.fromstring(xml_text)
            titles = [
                _strip_copyrighted_fields(el.text or "")
                for el in root.findall(".//item/title")
                if (el.text or "").strip()
            ]
            signals.append({
                "source": "google_trends_rss",
                "region": geo,
                "language": REGION_TO_LANG.get(geo, "en"),
                "topic_count": len(titles),
                "trend_velocity": round(min(1.0, len(titles) / 15.0), 3),
            })
        except Exception as exc:
            errors.append(f"trends_rss_{geo}:{str(exc)[:80]}")
    return signals, errors


def fetch_public_music_charts() -> tuple[list[dict[str, Any]], list[str]]:
    """Fetch public Deezer + Apple Marketing Tools chart counts (no titles/lyrics stored)."""
    signals: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        dz = json.loads(_http_get_text("https://api.deezer.com/chart/0/tracks", timeout=10, retries=1))
        tracks = dz.get("data") or []
        signals.append({
            "source": "deezer_public_chart",
            "region": "GLOBAL",
            "language": "en",
            "track_count": len(tracks),
            "trend_velocity": round(min(1.0, len(tracks) / 10.0), 3),
        })
    except Exception as exc:
        errors.append(f"deezer:{str(exc)[:80]}")

    try:
        apple = json.loads(
            _http_get_text(
                "https://rss.applemarketingtools.com/api/v2/us/music/most-played/10/songs.json",
                timeout=10,
                retries=1,
            )
        )
        results = (apple.get("feed") or {}).get("results") or []
        signals.append({
            "source": "apple_public_chart",
            "region": "US",
            "language": "en",
            "track_count": len(results),
            "trend_velocity": round(min(1.0, len(results) / 10.0), 3),
        })
    except Exception as exc:
        errors.append(f"apple_chart:{str(exc)[:80]}")
    return signals, errors


def load_performance_weights(perf_path: Path | None = None) -> dict[str, float]:
    p = perf_path or PERFORMANCE_PATH
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        weights = data.get("weights")
        return weights if isinstance(weights, dict) else {}
    except Exception as exc:
        print(f"[MusicScout] Failed to read performance.json: {exc}")
        return {}


def _load_recent_combos(queue_dir: Path | None = None, limit: int = 3) -> set[tuple[str, str, str]]:
    qd = queue_dir or QUEUE_DIR
    if not qd.exists():
        return set()
    files = sorted(qd.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    combos: set[tuple[str, str, str]] = set()
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            combos.add((
                str(d.get("language") or "").lower(),
                str(d.get("mood") or "").lower(),
                str(d.get("hook_pattern") or "").lower(),
            ))
        except Exception:
            continue
    return combos


def score_and_rank_opportunities(
    signals: list[dict[str, Any]],
    overrides: dict[str, Any] | None = None,
    perf_weights: dict[str, float] | None = None,
    recent_combos: set[tuple[str, str, str]] | None = None,
) -> list[dict[str, Any]]:
    ov = overrides or {}
    preferred = [str(x).strip().lower() for x in (ov.get("preferred_languages") or []) if str(x).strip()]
    blocked = {str(x).strip().lower() for x in (ov.get("blocked_languages") or []) if str(x).strip()}
    mood_bias = {str(x).strip().lower() for x in (ov.get("mood_bias") or []) if str(x).strip()}
    genre_bias = {str(x).strip().lower() for x in (ov.get("genre_bias") or []) if str(x).strip()}
    explore_ratio = float(ov.get("explore_ratio", 0.3) or 0.3)
    pw = perf_weights or {}
    recent = recent_combos or set()

    lang_velocity: dict[str, float] = {}
    for sig in signals:
        lg = str(sig.get("language") or "en").lower()
        vel = float(sig.get("trend_velocity") or 0.0)
        lang_velocity[lg] = max(lang_velocity.get(lg, 0.0), vel)

    ranked: list[dict[str, Any]] = []
    for arch in DEFAULT_ARCHETYPES:
        lang = arch["language"]
        if lang in blocked:
            continue
        mood = arch["mood"]
        genre = arch["genre"]
        hook_pat = arch["hook_pattern"]

        vel_score = lang_velocity.get(lang, 0.45)
        replay_score = 0.85 if int(arch["ideal_length_s"]) <= 20 else 0.72
        reach_score = 0.88 if lang in {"en", "es", "hi"} else (0.78 if lang in {"ta", "ko", "pt"} else 0.68)
        combo_key = f"{lang}:{mood}:{hook_pat}"
        fb_bonus = float(pw.get(combo_key, pw.get(lang, 0.0)) or 0.0)
        novelty_penalty = 0.25 if (lang, mood, hook_pat) in recent else 0.0

        pref_boost = 0.0
        if preferred and "auto" not in preferred:
            pref_boost = 0.35 if lang in preferred else -0.25
        if mood in mood_bias:
            pref_boost += 0.15
        if genre in genre_bias:
            pref_boost += 0.15
        # Small explore boost for under-served non-recent languages
        explore_boost = (explore_ratio * 0.25) if (lang, mood, hook_pat) not in recent else 0.0

        total = (
            vel_score * 0.35
            + replay_score * 0.25
            + reach_score * 0.20
            + fb_bonus
            + pref_boost
            + explore_boost
            - novelty_penalty
        )
        ranked.append({
            **arch,
            "score": round(total, 4),
            "trend_velocity": round(vel_score, 3),
            "replay_loop_potential": round(replay_score, 3),
            "novelty_penalty": round(novelty_penalty, 3),
            "feedback_bonus": round(fb_bonus, 3),
        })

    ranked.sort(key=lambda x: x["score"], reverse=True)
    return ranked


def select_best_opportunity(
    opportunities: list[dict[str, Any]],
    explore_ratio: float = 0.3,
) -> dict[str, Any]:
    if not opportunities:
        return dict(DEFAULT_ARCHETYPES[0], score=0.5)
    # Deterministic exploit-first selection; caller/scheduler can pass explore_ratio
    return opportunities[0]


def collect_music_performance(queue_dir: Path | None = None, perf_path: Path | None = None) -> dict[str, Any]:
    """Read-only performance collector strictly isolated to MUSIC_* tokens."""
    music_yt = os.environ.get("MUSIC_YT_REFRESH_TOKEN", "").strip()
    music_meta = os.environ.get("MUSIC_META_ACCESS_TOKEN", "").strip()
    if not (music_yt or music_meta):
        return {
            "ok": False,
            "reason": "manual_only: MUSIC_* secret not configured",
            "weights": {},
            "items_scanned": 0,
        }
    qd = queue_dir or QUEUE_DIR
    weights: dict[str, float] = {}
    scanned = 0
    if qd.exists():
        for f in sorted(qd.glob("*.json")):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                metrics = d.get("metrics") or {}
                views = float(metrics.get("views") or 0)
                if views <= 0:
                    continue
                scanned += 1
                key = f"{d.get('language', 'en')}:{d.get('mood', 'warm')}:{d.get('hook_pattern', 'loop')}"
                weights[key] = round(min(0.4, views / 50_000.0), 4)
            except Exception:
                continue
    payload = {
        "updated_at_ist": now_ist().isoformat(),
        "items_scanned": scanned,
        "weights": weights,
    }
    _atomic_write_json(perf_path or PERFORMANCE_PATH, payload)
    return {"ok": True, "items_scanned": scanned, "weights": weights}


def _synthesize_grounded_note(opportunities: list[dict[str, Any]]) -> tuple[str, str]:
    top = opportunities[:3]
    prompt = (
        "Summarize these global short-form music hook opportunities in 2 concise sentences. "
        "Do NOT mention artist names, song titles, or lyrics.\n"
        f"{json.dumps(top)}"
    )
    try:
        text = call_gemini_generate(prompt, models=GEMINI_MODELS)
        return _strip_copyrighted_fields(text), "feeds_only"
    except Exception:
        return "Global short-form hooks favor 18-22s seamless loops with instant scroll-stoppers.", "feeds_only"


def run_music_research(
    region_hint: str = "",
    deep: bool = False,
    save: bool = True,
    overrides: dict[str, Any] | None = None,
    perf_path: Path | None = None,
    queue_dir: Path | None = None,
    latest_path: Path | None = None,
) -> dict[str, Any]:
    """Run zero-cost global music trend research and persist compact latest.json."""
    if overrides is None:
        try:
            import channel_config
            overrides = channel_config.get_effective_overrides("music")
        except Exception:
            overrides = {}

    api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    sources_used: list[str] = []
    sources_failed: list[str] = []
    all_signals: list[dict[str, Any]] = []

    yt_sigs, yt_quota, yt_errs = fetch_youtube_popular_music(api_key, deep=deep)
    if yt_sigs:
        sources_used.append("youtube_most_popular")
        all_signals.extend(yt_sigs)
    sources_failed.extend(yt_errs)

    tr_sigs, tr_errs = fetch_google_trends_rss()
    if tr_sigs:
        sources_used.append("google_trends_rss")
        all_signals.extend(tr_sigs)
    sources_failed.extend(tr_errs)

    ch_sigs, ch_errs = fetch_public_music_charts()
    if ch_sigs:
        sources_used.append("public_music_charts")
        all_signals.extend(ch_sigs)
    sources_failed.extend(ch_errs)

    perf_weights = load_performance_weights(perf_path)
    recent_combos = _load_recent_combos(queue_dir)
    opportunities = score_and_rank_opportunities(
        all_signals,
        overrides=overrides,
        perf_weights=perf_weights,
        recent_combos=recent_combos,
    )
    summary_note, grounding_mode = _synthesize_grounded_note(opportunities)

    report: dict[str, Any] = {
        "schema": 1,
        "generated_at_ist": now_ist().isoformat(),
        "region_hint": str(region_hint or "")[:80],
        "grounding_mode": grounding_mode,
        "yt_quota_units_used": yt_quota,
        "sources_used": sources_used,
        "sources_failed": sources_failed,
        "summary": summary_note,
        "opportunities": opportunities,
        "selected": select_best_opportunity(opportunities, explore_ratio=float(overrides.get("explore_ratio", 0.3) or 0.3)),
    }

    if save:
        lp = latest_path or LATEST_PATH
        _atomic_write_json(lp, report)
        # Compact rolling history (strictly next to latest_path so tests never mutate live out/)
        try:
            hist_path = lp.parent / "history_compact.json"
            hist: list[dict[str, Any]] = []
            if hist_path.exists():
                loaded = json.loads(hist_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    hist = loaded
            hist.append({
                "at_ist": report["generated_at_ist"],
                "top_lang": report["selected"].get("language"),
                "top_mood": report["selected"].get("mood"),
                "yt_quota": yt_quota,
            })
            _atomic_write_json(hist_path, hist[-MAX_HISTORY_RUNS:])
        except Exception as exc:
            print(f"[MusicScout] history append warning: {exc}")

    return report


def load_latest_research(latest_path: Path | None = None) -> dict[str, Any]:
    lp = latest_path or LATEST_PATH
    if not lp.exists():
        return {}
    try:
        data = json.loads(lp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

"""Universal multi-script music renderer + best-candidate selector + QA scorer."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import music_writer
import qa_gate
from tools import ffmpeg_cmds, music_release

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
QUEUE_DIR = OUT_DIR / "music_queue"

# ASCII-safe Unicode script detection regexes
SCRIPT_PATTERNS: dict[str, re.Pattern[str]] = {
    "tamil": re.compile(r"[\u0B80-\u0BFF]"),
    "devanagari": re.compile(r"[\u0900-\u097F]"),
    "telugu": re.compile(r"[\u0C00-\u0C7F]"),
    "malayalam": re.compile(r"[\u0D00-\u0D7F]"),
    "hangul": re.compile(r"[\uAC00-\uD7AF]"),
    "arabic": re.compile(r"[\u0600-\u06FF]"),
    "cjk": re.compile(r"[\u4E00-\u9FFF\u3040-\u30FF]"),
}

SCRIPT_FONT_HINTS: dict[str, str] = {
    "tamil": "Noto Sans Tamil",
    "devanagari": "Noto Sans Devanagari",
    "telugu": "Noto Sans Telugu",
    "malayalam": "Noto Sans Malayalam",
    "hangul": "Noto Sans CJK KR",
    "arabic": "Noto Sans Arabic",
    "cjk": "Noto Sans CJK JP",
    "latin": "DejaVu Sans",
}


def detect_script(text: str) -> str:
    s = str(text or "")
    for name, pat in SCRIPT_PATTERNS.items():
        if pat.search(s):
            return name
    return "latin"


def _is_font_installed(font_name: str) -> bool:
    if not font_name:
        return False
    try:
        res = subprocess.run(
            ["fc-list", f":family={font_name}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        return res.returncode == 0 and bool((res.stdout or "").strip())
    except FileNotFoundError:
        return font_name == "DejaVu Sans"
    except Exception:
        return False


def resolve_script_font(
    lines_native: list[str],
    lines_romanized: list[str],
    script_mode: str = "auto",
    installed_checker: Any | None = None,
) -> tuple[str, list[str], str]:
    """Return (font_family, chosen_lines, used_mode). Falls back to romanized if native font missing."""
    checker = installed_checker or _is_font_installed
    joined = " ".join(str(x) for x in (lines_native or []))
    script = detect_script(joined)
    mode = (script_mode or "auto").strip().lower()

    if mode == "romanized" or script == "latin":
        return SCRIPT_FONT_HINTS["latin"], list(lines_romanized or lines_native or []), "romanized"

    font_hint = SCRIPT_FONT_HINTS.get(script, "DejaVu Sans")
    if checker(font_hint):
        return font_hint, list(lines_native or lines_romanized or []), f"native:{script}"

    # Fallback cleanly to romanized lines when target script font is unavailable
    return SCRIPT_FONT_HINTS["latin"], list(lines_romanized or lines_native or []), f"romanized_fallback:{script}"


def align_lyrics_3tier(
    lines: list[str],
    duration_s: float,
    lrc_text: str = "",
    whisper_segments: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """3-tier lyric timing: (1) LRC, (2) Whisper monotonic >=40% span, (3) weighted_fallback."""
    dur = max(1.0, float(duration_s))
    if lrc_text and lrc_text.strip():
        parsed = music_writer.parse_lrc_timings(lrc_text, duration_s=dur)
        if parsed:
            return parsed, "lrc"

    if whisper_segments:
        valid: list[dict[str, Any]] = []
        last_end = 0.0
        for seg in whisper_segments:
            try:
                st = float(seg.get("start", 0.0))
                en = float(seg.get("end", 0.0))
                txt = str(seg.get("text") or "").strip()
            except (TypeError, ValueError):
                continue
            if txt and en > st and st >= last_end - 0.05:
                valid.append({"start": round(st, 3), "end": round(min(en, dur), 3), "text": txt})
                last_end = en
        if valid:
            span = valid[-1]["end"] - valid[0]["start"]
            if span >= dur * 0.40:
                return valid, "whisper"

    clean_lines = [str(x).strip() for x in (lines or []) if str(x).strip()]
    if not clean_lines:
        return [], "weighted_fallback"

    weights = [max(1, len(ln)) for ln in clean_lines]
    total_w = float(sum(weights))
    cursor = 0.0
    out: list[dict[str, Any]] = []
    for ln, w in zip(clean_lines, weights):
        seg_dur = dur * (w / total_w)
        out.append({"start": round(cursor, 3), "end": round(min(dur, cursor + seg_dur), 3), "text": ln})
        cursor += seg_dur
    return out, "weighted_fallback"


def score_ready_candidate(item: dict[str, Any], research: dict[str, Any] | None = None, overrides: dict[str, Any] | None = None) -> float:
    base = float(item.get("trend_score") or 0.5)
    ov = overrides or {}
    pref_langs = [str(x).lower() for x in (ov.get("preferred_languages") or []) if str(x).strip()]
    lang = str(item.get("language") or "en").lower()
    if pref_langs and "auto" not in pref_langs and lang in pref_langs:
        base += 0.25
    if research:
        for opp in research.get("opportunities") or []:
            if str(opp.get("language") or "").lower() == lang and str(opp.get("mood") or "").lower() == str(item.get("mood") or "").lower():
                base += float(opp.get("score") or 0.0) * 0.5
                break
    return round(base, 4)


def select_best_ready_track(
    queue_dir: Path | None = None,
    research: dict[str, Any] | None = None,
    overrides: dict[str, Any] | None = None,
) -> tuple[Path | None, dict[str, Any] | None]:
    """Select the single highest-scoring status=='ready_to_render' queue track."""
    qd = queue_dir or QUEUE_DIR
    if not qd.exists():
        return None, None
    best_path: Path | None = None
    best_data: dict[str, Any] | None = None
    best_score = -1.0
    for f in sorted(qd.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if str(d.get("status") or "") != "ready_to_render":
            continue
        sc = score_ready_candidate(d, research=research, overrides=overrides)
        if sc > best_score:
            best_score = sc
            best_path = f
            best_data = d
    return best_path, best_data


def compute_music_qa_score(
    trend_score: float,
    sync_mode: str,
    font_mode: str,
    duration_s: float,
    hard_pass: bool,
) -> float:
    """Compute soft QA score out of 10.0."""
    if not hard_pass:
        return 0.0
    score = 5.5
    score += min(1.5, max(0.0, float(trend_score)) * 1.5)
    if sync_mode == "lrc":
        score += 1.5
    elif sync_mode == "whisper":
        score += 1.2
    else:
        score += 0.7
    if font_mode.startswith("native:") or font_mode == "romanized":
        score += 0.8
    else:
        score += 0.4
    if 15.0 <= float(duration_s) <= 30.0:
        score += 0.7
    return round(min(10.0, score), 2)


def _format_ass_ts(sec: float) -> str:
    s = max(0.0, float(sec))
    h = int(s // 3600)
    m = int((s % 3600) // 60)
    rem = s % 60
    return f"{h}:{m:02d}:{rem:05.2f}"


def write_ass_karaoke(
    timings: list[dict[str, Any]],
    font_family: str,
    ass_path: Path,
    gloss_lines: list[str] | None = None,
) -> Path:
    """Write mobile-safe ASS subtitle file (top ~220px, bottom ~460px reserved)."""
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{font_family},64,&H00FFFFFF,&H0000FFFF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,4,2,2,80,80,500,1\n"
        f"Style: Gloss,DejaVu Sans,38,&H00E0E0E0,&H00E0E0E0,&H00000000,&H64000000,0,1,0,0,100,100,0,0,1,2,1,2,80,80,430,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events: list[str] = []
    gloss = gloss_lines or []
    for idx, t in enumerate(timings):
        st = _format_ass_ts(t["start"])
        en = _format_ass_ts(t["end"])
        txt = str(t["text"]).replace("\n", "\\N")
        events.append(f"Dialogue: 0,{st},{en},Default,,0,0,0,,{txt}")
        if idx < len(gloss) and gloss[idx].strip():
            gtxt = gloss[idx].strip().replace("\n", "\\N")
            events.append(f"Dialogue: 0,{st},{en},Gloss,,0,0,0,,{gtxt}")
    ass_path.parent.mkdir(parents=True, exist_ok=True)
    ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return ass_path


def render_music_drop(slug: str = "", out_dir: Path | None = None) -> dict[str, Any]:
    """Select best ready track (or specified slug), validate audio, render, and QA score."""
    import channel_config
    import music_trend_scout

    target_out = out_dir or OUT_DIR
    qd = target_out / "music_queue"
    overrides = channel_config.get_effective_overrides("music")
    research = music_trend_scout.load_latest_research()

    if slug:
        meta_path = qd / f"{slug}.json"
        if not meta_path.exists():
            return {"ok": False, "reason": f"slug_not_found:{slug}"}
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    else:
        meta_path, data = select_best_ready_track(queue_dir=qd, research=research, overrides=overrides)
        if not meta_path or not data:
            import datetime
            ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
            today_ist = datetime.datetime.now(ist).strftime("%Y-%m-%d")
            research_path = target_out / "music_research" / "latest.json"
            try:
                if not research or research.get("generated_date_ist") != today_ist:
                    research = music_trend_scout.run_music_research() or research
            except Exception as exc:
                print(f"[MusicVideo] Research refresh skipped: {exc}")
            last_reminded = str((research or {}).get("last_empty_reminder_ist") or "")
            if last_reminded != today_ist:
                try:
                    import tg_bridge
                    tg_bridge.send_message(
                        "Music queue empty (no_audio_ready). "
                        "Upload an MP3/WAV with caption 'music <slug>' or attach via release tag music-ready-<slug>."
                    )
                    if isinstance(research, dict):
                        research["last_empty_reminder_ist"] = today_ist
                        music_writer._atomic_write_json(research_path, research)
                except Exception as exc:
                    print(f"[MusicVideo] Empty-queue reminder skipped: {exc}")
            return {"ok": True, "status": "no_audio_ready", "reason": "no_audio_ready"}

    track_slug = str(data.get("slug") or meta_path.stem)
    work_dir = target_out / "_music_work" / track_slug
    work_dir.mkdir(parents=True, exist_ok=True)

    audio_path = music_release.fetch_audio_from_release(track_slug, work_dir)
    if audio_path is None:
        return {"ok": False, "status": "missing_audio", "slug": track_slug, "reason": "missing_audio"}

    audio_ok, audio_reason, dur_s = music_release.validate_audio_file(audio_path)
    if not audio_ok:
        return {"ok": False, "status": "invalid_audio", "slug": track_slug, "reason": audio_reason}

    target_dur = min(float(data.get("target_duration_s") or 20.0), max(15.0, dur_s or 20.0))
    font_family, chosen_lines, font_mode = resolve_script_font(
        data.get("lines_native") or [],
        data.get("lines_romanized") or [],
        script_mode=str(overrides.get("script_mode") or "auto"),
    )
    timings, sync_mode = align_lyrics_3tier(chosen_lines, target_dur)
    ass_path = write_ass_karaoke(
        timings,
        font_family,
        work_dir / "lyrics.ass",
        gloss_lines=data.get("english_gloss") if overrides.get("show_english_gloss", True) else [],
    )
    polished_m4a = work_dir / "polished.m4a"
    subprocess.run(
        ffmpeg_cmds.build_music_audio_polish_cmd(audio_path, polished_m4a, target_dur),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    raw_mp4 = work_dir / "bg_raw.mp4"
    subprocess.run(
        ffmpeg_cmds.build_dry_run_clip_cmd(raw_mp4, "0x101828", target_dur),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    vis_mp4 = work_dir / "visual.mp4"
    mood = str(overrides.get("visual_mood") or data.get("mood") or "warm")
    if mood == "auto":
        mood = str(data.get("mood") or "warm")
    subprocess.run(
        ffmpeg_cmds.build_music_visual_clip_cmd(raw_mp4, vis_mp4, target_dur, mood=mood),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    final_mp4 = target_out / f"music_{track_slug}.mp4"
    subprocess.run(
        ffmpeg_cmds.build_music_final_mux_cmd(vis_mp4, polished_m4a, ass_path, final_mp4, target_dur),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    valid_mp4, mp4_reason = qa_gate.is_valid_video_file(final_mp4)
    val_ok, _val_reasons = music_writer.validate_music_hook(data)
    hard_pass = valid_mp4 and val_ok
    qa_score = compute_music_qa_score(
        trend_score=float(data.get("trend_score") or 0.7),
        sync_mode=sync_mode,
        font_mode=font_mode,
        duration_s=target_dur,
        hard_pass=hard_pass,
    )
    data["status"] = "rendered"
    data["sync_mode"] = sync_mode
    data["font_mode"] = font_mode
    data["qa_score"] = qa_score
    data["hard_qa_pass"] = hard_pass
    data["hard_qa_reason"] = mp4_reason if not valid_mp4 else "ok"
    data["output_mp4"] = str(final_mp4)
    music_writer._atomic_write_json(meta_path, data)
    return {
        "ok": True,
        "slug": track_slug,
        "mp4": str(final_mp4),
        "qa_score": qa_score,
        "hard_qa_pass": hard_pass,
        "sync_mode": sync_mode,
        "font_mode": font_mode,
        "meta_path": str(meta_path),
    }

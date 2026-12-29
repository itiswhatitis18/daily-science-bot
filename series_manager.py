"""Monthly Serialized Story Engine (Season catalog, state bootstrap, roles, badges, continuity commit)."""
from __future__ import annotations

import calendar
import json
import os
import re
from pathlib import Path

from mrbot_utils import (
    GEMINI_MODELS,
    SERIES_DIR,
    call_gemini_generate,
    now_ist,
    read_json,
    today_ist_str,
    write_json,
)

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
CATALOG_PATH = SERIES_DIR / "series_catalog.json"
STATE_PATH = SERIES_DIR / "series_state.json"
BIBLE_PATH = ROOT / "series_bible.json"

DEFAULT_STYLE_LOCK = (
    "cel-shaded graphic-novel noir, bold ink linework, crisp atmospheric lighting, "
    "deep navy (#0B132B), ice cyan (#19E6FF), emergency amber (#FFB703), "
    "non-photorealistic stylized 2D animation, 9:16 vertical composition, no text overlays"
)

BANNED_CLICHES = (
    "little did she know",
    "little did he know",
    "echoed through the shadows",
    "unbeknownst",
)


VALID_SHOT_TYPES = ("wide", "medium", "close_up", "over_shoulder")
VALID_CAMERAS = ("zoom_in", "zoom_out", "pan_left", "pan_right", "shake_hit")


def get_active_style_lock(bible: dict | None = None) -> tuple[str, str]:
    """Return (active_preset_name, style_lock_text) from series_bible.json."""
    b = bible if isinstance(bible, dict) else load_series_bible()
    presets = b.get("style_presets") if isinstance(b.get("style_presets"), dict) else {}
    preset_name = str(b.get("active_style_preset") or "modern_sharp").strip().lower()
    if preset_name in presets and str(presets[preset_name]).strip():
        return preset_name, str(presets[preset_name]).strip()
    fallback = str(b.get("style_lock") or DEFAULT_STYLE_LOCK).strip()
    return preset_name, fallback


def _enforce_animation_direction(beats: list[dict]) -> list[dict]:
    """Clamp impact_hold_ms and prevent consecutive duplicate camera/shot_type framing."""
    prev_cam = ""
    prev_shot = ""
    out: list[dict] = []
    for idx, raw_b in enumerate(beats):
        b = dict(raw_b) if isinstance(raw_b, dict) else {"narration": str(raw_b)}
        try:
            hold = int(float(b.get("impact_hold_ms") or 0))
        except (TypeError, ValueError):
            hold = 0
        b["impact_hold_ms"] = max(0, min(220, hold))

        shot = str(b.get("shot_type") or "").strip().lower()
        if shot not in VALID_SHOT_TYPES:
            shot = VALID_SHOT_TYPES[idx % len(VALID_SHOT_TYPES)]
        if shot == prev_shot:
            s_i = VALID_SHOT_TYPES.index(shot)
            shot = VALID_SHOT_TYPES[(s_i + 1) % len(VALID_SHOT_TYPES)]
        b["shot_type"] = shot
        prev_shot = shot

        cam = str(b.get("camera") or "").strip().lower()
        if cam not in VALID_CAMERAS:
            cam = VALID_CAMERAS[idx % len(VALID_CAMERAS)]
        if cam == prev_cam:
            c_i = VALID_CAMERAS.index(cam)
            cam = VALID_CAMERAS[(c_i + 1) % len(VALID_CAMERAS)]
        b["camera"] = cam
        prev_cam = cam
        out.append(b)
    return out


def load_series_bible(bible_path: Path | None = None) -> dict:
    """Load locked visual style, character, and location descriptors from series_bible.json."""
    p = bible_path or BIBLE_PATH
    if p.exists():
        data = read_json(p)
        if isinstance(data, dict) and data:
            return data
    return {
        "series_title": DEFAULT_SEASON_1["title"],
        "style_lock": DEFAULT_STYLE_LOCK,
        "characters": {
            "vance": {
                "name": "Dr. Vance",
                "description": "Senior chief scientist in his late 50s, silver-streaked hair, titanium glasses, charcoal turtleneck under weathered expedition vest.",
            }
        },
        "locations": {
            "station_zero": "Station Zero subterranean Arctic research hub, brushed steel ribs, ice-cyan floor strips, emergency amber beacons."
        },
    }

GENRE_POOL = [
    "psychological thriller",
    "true survival",
    "heist/conspiracy",
    "sci-fi countdown",
    "historical mystery",
]

DEFAULT_SEASON_1 = {
    "season_number": 1,
    "month_key": "2027-01",
    "title": "The Glass Meridian",
    "topic": "The Glass Meridian",
    "genre": "sci-fi countdown",
    "total_episodes": 31,
    "setting": "An isolated Arctic observatory station during polar night",
    "palette": "deep navy (#0B132B), ice cyan (#19E6FF), emergency amber (#FFB703)",
    "central_mystery": "Every midnight, the observatory's atomic clock loses exactly 17 seconds—and a sealed glass chamber below Station Zero emits a message dated tomorrow.",
    "ep1_hook": "At 11:59 PM on polar night, the station clock struck zero twice—and the radio played our own distress call from tomorrow.",
    "ep16_twist": "The voice on tomorrow's distress call isn't warning us about an outside storm; it belongs to Commander Hale, who was never supposed to arrive until February.",
    "finale_payoff": "Opening the glass meridian vault reveals the clock is counting down to a solar-blackout rescue window, not a disaster—and the crew escapes with one unanswered coordinate pointing to Season 2.",
    "next_season_teaser": "The recovered coordinate points straight beneath the Sahara—where a second vault just turned on.",
    "characters": {
        "narrator": {"name": "Dr. Maya Sato", "voice": "en-US-AvaNeural", "rate": "+4%", "pitch": "+0Hz"},
        "hale": {"name": "Commander Hale", "voice": "en-US-AndrewNeural", "rate": "+2%", "pitch": "-2Hz"},
        "chen": {"name": "Tech Lead Chen", "voice": "en-US-BrianNeural", "rate": "+5%", "pitch": "+1Hz"},
    },
    "yt_playlist_id": "",
}


def month_total_episodes(month_key: str) -> int:
    """Return episode count for YYYY-MM using calendar.monthrange (respects SERIES_LENGTH env override)."""
    env_len = os.environ.get("SERIES_LENGTH", "").strip()
    if env_len.isdigit() and int(env_len) > 0:
        return int(env_len)
    m = re.match(r"^(\d{4})-(\d{2})$", str(month_key or "").strip())
    if not m:
        raise ValueError(f"Invalid month_key '{month_key}' (expected YYYY-MM).")
    year, month = int(m.group(1)), int(m.group(2))
    return calendar.monthrange(year, month)[1]


def next_month_key(month_key: str) -> str:
    """Advance YYYY-MM by one month (handles Dec -> Jan year rollover)."""
    m = re.match(r"^(\d{4})-(\d{2})$", str(month_key or "").strip())
    if not m:
        raise ValueError(f"Invalid month_key '{month_key}' (expected YYYY-MM).")
    year, month = int(m.group(1)), int(m.group(2))
    if month == 12:
        return f"{year + 1:04d}-01"
    return f"{year:04d}-{month + 1:02d}"


def get_episode_role(ep: int, total: int) -> str:
    """Return role: START (1), FINALE (N), TWIST ((N+1)//2), else EPISODE."""
    if ep == 1:
        return "START"
    if ep == total:
        return "FINALE"
    if ep == (total + 1) // 2:
        return "TWIST"
    return "EPISODE"


def get_episode_badge(season_num: int, ep: int, total: int, role: str | None = None) -> dict:
    r = (role or get_episode_role(ep, total)).upper()
    if r == "START":
        return {
            "pill": f"S{season_num} • EP 1/{total} • START",
            "frame1": f"SEASON {season_num} PREMIERE",
            "end_card": f"TO BE CONTINUED • EP 2/{total}",
            "accent": "cyan",
        }
    if r == "FINALE":
        return {
            "pill": f"S{season_num} • EP {total}/{total} • FINALE",
            "frame1": f"SEASON {season_num} FINALE",
            "end_card": f"END OF SEASON {season_num}",
            "accent": "amber",
        }
    if r == "TWIST":
        return {
            "pill": f"S{season_num} • EP {ep}/{total}",
            "frame1": f"MID-SEASON TWIST",
            "end_card": f"EP {ep + 1}/{total} TOMORROW",
            "accent": "red",
        }
    return {
        "pill": f"S{season_num} • EP {ep}/{total}",
        "frame1": f"S{season_num} • EP {ep}/{total}",
        "end_card": f"EP {ep + 1}/{total} TOMORROW",
        "accent": "cyan",
    }


def format_episode_title(ep: int, total: int, role: str, base_title: str) -> str:
    r = (role or get_episode_role(ep, total)).upper()
    clean = re.sub(r"\s+", " ", (base_title or "Untitled Episode")).strip()
    if r == "START":
        prefix = f"[Ep 1/{total} | START] "
    elif r == "FINALE":
        prefix = f"[Ep {total}/{total} | FINALE] "
    else:
        prefix = f"[Ep {ep}/{total}] "
    return (prefix + clean)[:100]


def load_series_catalog(catalog_path: Path | None = None) -> dict:
    p = catalog_path or CATALOG_PATH
    if p.exists():
        data = read_json(p)
        if data.get("seasons"):
            return data
    cat = {
        "current_season": 1,
        "used_topics": [DEFAULT_SEASON_1["topic"]],
        "used_genres": [DEFAULT_SEASON_1["genre"]],
        "seasons": {DEFAULT_SEASON_1["month_key"]: dict(DEFAULT_SEASON_1)},
    }
    return cat


def save_series_catalog(catalog: dict, catalog_path: Path | None = None):
    write_json(catalog_path or CATALOG_PATH, catalog)


def load_series_state(state_path: Path | None = None, month_key: str | None = None) -> dict:
    p = state_path or STATE_PATH
    if p.exists():
        data = read_json(p)
        if data.get("month_key"):
            return data
    mk = month_key or now_ist().strftime("%Y-%m")
    if mk < "2027-01":
        mk = "2027-01"
    total = month_total_episodes(mk)
    return {
        "season_number": 1,
        "month_key": mk,
        "total_episodes": total,
        "current_episode": 1,
        "last_published_episode": 0,
        "story_so_far": "",
        "open_clues": ["The atomic clock loses 17 seconds every midnight."],
        "last_ending_line": "",
        "next_season_teaser": DEFAULT_SEASON_1["next_season_teaser"],
    }


def save_series_state(state: dict, state_path: Path | None = None):
    write_json(state_path or STATE_PATH, state)


def generate_next_season_plan(month_key: str, catalog: dict) -> dict:
    used_genres = {str(g).lower() for g in (catalog.get("used_genres") or [])}
    available = [g for g in GENRE_POOL if g.lower() not in used_genres] or GENRE_POOL
    genre = available[0]
    season_num = int(catalog.get("current_season") or 1) + 1
    total = month_total_episodes(month_key)
    used_topics = catalog.get("used_topics") or []

    prompt = f"""Create Season {season_num} ({month_key}, {total} episodes) for a vertical serialized animated mystery series.
Genre: {genre}
Do NOT repeat topics: {used_topics}
Return ONLY JSON:
{{
  "title": "Short atmospheric series title",
  "topic": "Short theme phrase",
  "genre": "{genre}",
  "setting": "Distinct single location",
  "palette": "3 hex colors",
  "central_mystery": "One compelling core mystery",
  "ep1_hook": "Mid-action premiere hook",
  "ep16_twist": "Major mid-season reversal",
  "finale_payoff": "Satisfying finale resolution",
  "next_season_teaser": "One-sentence teaser for the next season"
}}"""
    text, _ = call_gemini_generate(contents=prompt, response_mime_type="application/json", models=GEMINI_MODELS)
    plan = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.IGNORECASE))
    plan.update({
        "season_number": season_num,
        "month_key": month_key,
        "total_episodes": total,
        "characters": DEFAULT_SEASON_1["characters"],
        "yt_playlist_id": "",
    })
    return plan


def _load_night_series_strategy(strategy_path: Path | None = None) -> tuple[str, dict]:
    p = strategy_path or (OUT_DIR / "strategy.json")
    if p.exists():
        try:
            data = read_json(p)
            ver = str(data.get("version") or "default")
            cfg = (data.get("slots") or {}).get("night_series") or {}
            if isinstance(cfg, dict):
                return ver, cfg
        except Exception:
            pass
    return "default", {}


def _format_series_strategy_block(cfg: dict) -> str:
    sr = cfg.get("script_rules") if isinstance(cfg.get("script_rules"), dict) else {}
    lines: list[str] = []
    if sr.get("do_more"):
        lines.append("DO MORE: " + "; ".join(str(x) for x in sr["do_more"][:3]))
    if sr.get("avoid"):
        lines.append("AVOID: " + "; ".join(str(x) for x in sr["avoid"][:3]))
    if sr.get("pacing_notes") or cfg.get("pacing_notes"):
        lines.append(f"PACING: {sr.get('pacing_notes') or cfg.get('pacing_notes')}")
    if cfg.get("cliffhanger_style"):
        lines.append(f"CLIFFHANGER STYLE: {cfg['cliffhanger_style']}")
    if not lines:
        return ""
    return "\nWEEKLY RETENTION STRATEGY:\n- " + "\n- ".join(lines) + "\n"


def build_series_episode_payload(
    month_key: str,
    ep: int,
    catalog: dict | None = None,
    state: dict | None = None,
    lang: str = "en",
    dry_run: bool = False, feedback: str = "") -> dict:
    """Build a series episode script & metadata WITHOUT mutating series_state.json.

    Stores continuity delta inside `_pending_continuity` for merge ONLY on confirmed publish.
    """
    cat = catalog if catalog is not None else load_series_catalog()
    st = state if state is not None else load_series_state(month_key=month_key)
    season = (cat.get("seasons") or {}).get(month_key) or dict(DEFAULT_SEASON_1, month_key=month_key)
    season_num = int(season.get("season_number") or st.get("season_number") or 1)
    total = month_total_episodes(month_key)
    ep = max(1, min(total, int(ep)))
    role = get_episode_role(ep, total)
    badge = get_episode_badge(season_num, ep, total, role=role)
    is_finale = (role == "FINALE")
    require_prediction_cta = (ep % 5 == 0 and not is_finale)

    if dry_run:
        ending_line = (
            f"And beneath the ice, the next coordinate blinks awake—END OF SEASON {season_num}."
            if is_finale
            else "The glass door clicked open—just before the lights went red."
        )
        base_title = f"{season['title']} — {role.title()}" if role != "EPISODE" else f"{season['title']} Part {ep}"
        beats = [
            {
                "beat_role": "hook",
                "narration": season["ep1_hook"] if ep == 1 else (season["ep16_twist"] if role == "TWIST" else f"Seventeen seconds vanished again inside {season['title']}."),
                "scene": "observatory_main",
                "character": "narrator",
                "pose": "tense",
                "camera": "zoom_in",
                "fx": "flash",
                "sfx": "boom_low",
                "stock_query": "dark arctic observatory night",
            },
            {
                "beat_role": "story",
                "narration": "Every dial froze at zero while the seal below the floor pulsed amber.",
                "scene": "vault_corridor",
                "character": "chen",
                "pose": "alert",
                "camera": "pan_right",
                "fx": "vignette_pulse",
                "sfx": "tick",
                "stock_query": "glowing control room corridor",
            },
            {
                "beat_role": "reveal" if role in {"TWIST", "FINALE"} else "story",
                "narration": season["finale_payoff"] if is_finale else "A handwritten log appeared on the dry glass, signed with tomorrow's date.",
                "scene": "glass_chamber",
                "character": "hale",
                "pose": "serious",
                "camera": "shake_hit",
                "fx": "rain" if role == "TWIST" else "none",
                "sfx": "riser",
                "stock_query": "mysterious glass laboratory vault",
            },
            {
                "beat_role": "finale_resolution" if is_finale else "loop",
                "narration": ending_line,
                "scene": "observatory_exterior",
                "character": "narrator",
                "pose": "neutral",
                "camera": "zoom_out",
                "fx": "none",
                "sfx": "whoosh",
                "stock_query": "arctic snowstorm night sky",
            },
        ]
        beats = _enforce_animation_direction(beats)
        _preset_name, _ = get_active_style_lock(load_series_bible())
        hook_a = {"narration": beats[0]["narration"], "pov_badge": badge["frame1"], "stock_query": beats[0]["stock_query"]}
        hook_b = {"narration": "Nobody noticed the clock ran backward—until the vault spoke.", "pov_badge": badge["frame1"], "stock_query": "retro digital clock glitch"}
        yt_title = format_episode_title(ep, total, role, base_title)
        return {
            "slot": "night_series",
            "item_id": f"series_{month_key}_ep{ep:02d}_{lang}",
            "_style_preset": _preset_name,
            "season_number": season_num,
            "month_key": month_key,
            "episode": ep,
            "total_episodes": total,
            "episode_role": role,
            "series_badge": badge["pill"],
            "badge": badge,
            "lang": lang,
            "lang_name": "English" if lang == "en" else lang.upper(),
            "tts_voice": season["characters"]["narrator"]["voice"],
            "topic": season["topic"],
            "title": yt_title,
            "yt_title": yt_title,
            "yt_description": f"{season['central_mystery']}\n\nWho do you think sent the signal?\n\n#Shorts #Mystery #AnimatedSeries #SciFi",
            "ig_caption": f"{badge['pill']} — {season['central_mystery']} Send this to someone who loves midnight thrillers.\n\n#mystery #animatedseries #scifi #storytime #mrbot",
            "ig_hashtags": ["#mystery", "#animatedseries", "#storytime", "#scifi", "#mrbot"],
            "fb_caption": f"{badge['pill']} — Who is behind the 17-second gap?\n\n#mystery #storytime #scifi",
            "cta_type": "prediction_cta" if require_prediction_cta else "opinion_split_debate",
            "debate_question": "Who do you think sent tomorrow's distress call?",
            "hook_a": hook_a,
            "hook_b": hook_b,
            "alt_hook": hook_b,
            "alt_hook_narration": hook_b["narration"],
            "no_loop": is_finale,
            "beats": beats,
            "word_count": sum(len(b["narration"].split()) for b in beats),
            "_generated_date": today_ist_str(),
            "_ai_generated": True,
            "_strategy_version": _load_night_series_strategy()[0],
            "_pending_continuity": {
                "season_number": season_num,
                "month_key": month_key,
                "episode": ep,
                "total_episodes": total,
                "summary_delta": f"Ep {ep}/{total} ({role}): {beats[2]['narration'][:120]}",
                "new_clue": "" if is_finale else f"Log dated tomorrow found in Ep {ep}.",
                "last_ending_line": ending_line,
                "next_season_teaser": season.get("next_season_teaser", "") if is_finale else st.get("next_season_teaser", ""),
            },
            "_needs_review": False,
        }

    # Live Gemini generation
    strat_ver, strat_cfg = _load_night_series_strategy()
    strategy_block = _format_series_strategy_block(strat_cfg)
    bible = load_series_bible()
    preset_name, style_lock = get_active_style_lock(bible)
    negative_prompt = str(bible.get("negative_prompt") or "3D render, CGI sheen, plastic skin, photorealistic lighting, text, watermark, logo, subtitles").strip()
    anim_rules = json.dumps(bible.get("animation_rules") or {}, ensure_ascii=False)
    char_lock = json.dumps(bible.get("characters") or {}, ensure_ascii=False)
    loc_lock = json.dumps(bible.get("locations") or {}, ensure_ascii=False)
    loop_rule = (
        f"FINALE EXCEPTION: End on the season resolution + '{badge['end_card']}' + teaser: {season.get('next_season_teaser', '')} (NO forced loop)."
        if is_finale
        else "End with a crisp complete sentence that loops naturally into Beat 0's tension."
    )
    feedback_block = (
        f"\nProducer Edit Request (MANDATORY — incorporate directly):\n- {feedback.strip()}\n"
        if (feedback or "").strip()
        else ""
    )
    prompt = f"""You are a master serialized short-form thriller writer.
Series: {season['title']} (Season {season_num}, {month_key})
Setting: {season['setting']}
Central Mystery: {season['central_mystery']}
Episode: {ep}/{total} | Role: {role} | Badge: {badge['pill']}
Story so far: {st.get('story_so_far', 'Series premiere.')}
Open clues: {json.dumps(st.get('open_clues', []))}
Last ending line: {st.get('last_ending_line', '')}

LOCKED VISUAL STYLE ({preset_name}): {style_lock}
NEGATIVE STYLE BANS (NEVER USE): {negative_prompt}
ANIMATION RULES: {anim_rules}
LOCKED CHARACTERS: {char_lock}
LOCKED LOCATIONS: {loc_lock}

{feedback_block}{strategy_block}Rules:
- Start mid-action. ZERO recap. NEVER open with "Previously on", "Yesterday we saw", "Welcome", or "Did you know".
- BANNED CLICHES: NEVER use "little did she know", "little did he know", "echoed through the shadows", or "unbeknownst".
- 26-40s target (75-110 words). Advance the plot every beat.
- {loop_rule}
- {'Include a viewer-prediction question CTA.' if require_prediction_cta else 'End with a sharp cliffhanger or debate question.'}
- CHARACTER ANIMATION: Every beat must describe animated characters (men, women, animals, or group scenes) with clear physical motion suitable for character animation.
- Return JSON with keys: yt_title, yt_hook_body, ig_hook_body, fb_hook_body, debate_question, hook_a (object with narration, pov_badge, stock_query), hook_b (object with narration, pov_badge, stock_query), beats (each with narration, scene, character, subject_type [woman|man|animal|group|environment], character_desc, expression, pose, action_motion, shot_type [wide|medium|close_up|over_shoulder], camera [zoom_in|zoom_out|pan_left|pan_right|shake_hit], impact_hold_ms [integer 0..220], fx [none|flash|rain|vignette_pulse], sfx [whoosh|boom_low|tick|riser|none], stock_query, visual_prompt), summary_delta, new_clue."""

    raw_text, _ = call_gemini_generate(contents=prompt, response_mime_type="application/json", models=GEMINI_MODELS)
    raw = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip(), flags=re.IGNORECASE))
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        raw = raw[0]
    if not isinstance(raw, dict):
        raise RuntimeError(f"Expected JSON object from Gemini for series episode, got {type(raw).__name__}")
    raw_beats = raw.get("beats")
    beats = [
        b if isinstance(b, dict) else {"narration": str(b).strip(), "stock_query": ""}
        for b in (raw_beats if isinstance(raw_beats, list) else [])
        if b
    ]
    beats = _enforce_animation_direction(beats)
    yt_title = format_episode_title(ep, total, role, str(raw.get("yt_title") or season["title"]))
    first_narration = str(beats[0].get("narration") or "") if beats else ""
    first_query = str(beats[0].get("stock_query") or "") if beats else ""

    def _norm_hook(val, fallback_narration: str) -> dict:
        if isinstance(val, dict):
            out = dict(val)
            out["narration"] = str(out.get("narration") or out.get("text") or out.get("hook") or fallback_narration).strip()
            out.setdefault("pov_badge", badge["frame1"])
            if first_query and not out.get("stock_query"):
                out["stock_query"] = first_query
            return out
        narration = val.strip() if isinstance(val, str) else ""
        out = {"narration": narration or fallback_narration, "pov_badge": badge["frame1"]}
        if first_query:
            out["stock_query"] = first_query
        return out

    ha = _norm_hook(raw.get("hook_a"), first_narration)
    hb = _norm_hook(raw.get("hook_b") or raw.get("alt_hook"), "")
    last_line = str(beats[-1].get("narration") or "") if beats else ""
    return {
        "slot": "night_series",
        "item_id": f"series_{month_key}_ep{ep:02d}_{lang}",
        "_style_preset": preset_name,
        "season_number": season_num,
        "month_key": month_key,
        "episode": ep,
        "total_episodes": total,
        "episode_role": role,
        "series_badge": badge["pill"],
        "badge": badge,
        "lang": lang,
        "lang_name": "English" if lang == "en" else lang.upper(),
        "tts_voice": season["characters"]["narrator"]["voice"],
        "topic": season["topic"],
        "title": yt_title,
        "yt_title": yt_title,
        "yt_description": f"{raw.get('yt_hook_body') or season['central_mystery']}\n\n#Shorts #AnimatedSeries #Mystery",
        "ig_caption": f"{raw.get('ig_hook_body') or season['central_mystery']}\n\n#mystery #animatedseries #storytime #scifi #mrbot",
        "ig_hashtags": ["#mystery", "#animatedseries", "#storytime", "#scifi", "#mrbot"],
        "fb_caption": f"{raw.get('fb_hook_body') or season['central_mystery']}\n\n#mystery #storytime",
        "debate_question": str(raw.get("debate_question") or "What do you think happens next?"),
        "cta_type": "prediction_cta" if require_prediction_cta else "opinion_split_debate",
        "hook_a": ha,
        "hook_b": hb,
        "alt_hook": hb,
        "alt_hook_narration": str(hb.get("narration") or ""),
        "no_loop": is_finale,
        "beats": beats,
        "word_count": sum(len(str(b.get("narration") or "").split()) for b in beats),
        "_generated_date": today_ist_str(),
        "_ai_generated": True,
        "_strategy_version": strat_ver,
        "_pending_continuity": {
            "season_number": season_num,
            "month_key": month_key,
            "episode": ep,
            "total_episodes": total,
            "summary_delta": str(raw.get("summary_delta") or ""),
            "new_clue": str(raw.get("new_clue") or ""),
            "last_ending_line": last_line,
            "next_season_teaser": season.get("next_season_teaser", "") if is_finale else st.get("next_season_teaser", ""),
        },
        "_needs_review": False,
    }


def commit_episode_continuity(item_data: dict, state_path: Path | None = None) -> dict:
    """Merge `_pending_continuity` into series_state.json ONLY after confirmed publish."""
    pc = item_data.get("_pending_continuity")
    if not isinstance(pc, dict):
        return load_series_state(state_path)
    st = load_series_state(state_path, month_key=str(pc.get("month_key") or "2027-01"))
    ep = int(pc.get("episode") or st.get("current_episode") or 1)
    total = int(pc.get("total_episodes") or st.get("total_episodes") or 31)

    st["last_published_episode"] = ep
    st["current_episode"] = min(total, ep + 1) if ep < total else 1
    st["last_ending_line"] = str(pc.get("last_ending_line") or st.get("last_ending_line") or "")
    if pc.get("next_season_teaser"):
        st["next_season_teaser"] = str(pc["next_season_teaser"])

    # Keep story_so_far capped at <= 250 words
    prev = str(st.get("story_so_far") or "").strip()
    delta = str(pc.get("summary_delta") or "").strip()
    if delta:
        merged_words = (f"{prev} {delta}".strip()).split()
        st["story_so_far"] = " ".join(merged_words[-250:])

    new_clue = str(pc.get("new_clue") or "").strip()
    clues = list(st.get("open_clues") or [])
    if new_clue and new_clue not in clues:
        clues.append(new_clue)
    st["open_clues"] = clues[-8:]

    if ep >= total:
        next_mk = next_month_key(str(pc.get("month_key") or st["month_key"]))
        st["month_key"] = next_mk
        st["season_number"] = int(pc.get("season_number") or st["season_number"]) + 1
        st["total_episodes"] = month_total_episodes(next_mk)
        st["current_episode"] = 1
        st["last_published_episode"] = 0
        st["story_so_far"] = ""
        st["open_clues"] = []

    save_series_state(st, state_path)
    return st

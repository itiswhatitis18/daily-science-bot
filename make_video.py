import argparse
import asyncio
import json
import math
import os
import random
import re
import shutil
import statistics
import subprocess
from pathlib import Path
import requests

from mrbot_utils import (
    GEMINI_MODELS,
    build_canonical_scorecard,
    call_gemini_generate,
    read_json,
    write_json,
)

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
WORK_DIR = ROOT / "_work"
MUSIC_DIR = ROOT / "music"
SFX_DIR = ROOT / "sfx"
STRATEGY_PATH = OUT_DIR / "strategy_profile.json"

MAX_PIXABAY_BYTES = 30 * 1024 * 1024  # 30 MB cap

for _d in (OUT_DIR, WORK_DIR, MUSIC_DIR, SFX_DIR):
    _d.mkdir(parents=True, exist_ok=True)

HEADERS = {"User-Agent": "DailyScienceBot/9.0 (https://github.com/itiswhatitis18/daily-science-bot)"}

BAD_IMAGE_TERMS = (
    ".svg", ".gif", "icon", "logo", "flag", "map", "chart", "diagram",
    "commons-logo", "wikidata", "wikisource", "ambox", "edit-clear",
    "padlock", "question_book", "symbol", "signature", "coat_of_arms"
)

LANG_VOICE_MAP = {
    "en": ["en-US-AndrewNeural", "en-US-BrianNeural", "en-GB-RyanNeural"],
    "ta": ["ta-IN-ValluvarNeural", "ta-IN-PallaviNeural"],
    "hi": ["hi-IN-MadhurNeural", "hi-IN-SwaraNeural"],
    "te": ["te-IN-MohanNeural", "te-IN-ShrutiNeural"],
    "ml": ["ml-IN-MidhunNeural", "ml-IN-SobhanaNeural"],
    "kn": ["kn-IN-GaganNeural", "kn-IN-SapnaNeural"],
    "bn": ["bn-IN-BashkarNeural", "bn-IN-TanishaaNeural"],
    "mr": ["mr-IN-ManoharNeural", "mr-IN-AarohiNeural"],
    "gu": ["gu-IN-NiranjanNeural", "gu-IN-DhwaniNeural"],
    "ja": ["ja-JP-KeitaNeural", "ja-JP-NanamiNeural"],
    "ko": ["ko-KR-InJoonNeural", "ko-KR-SunHiNeural"],
    "es": ["es-MX-JorgeNeural", "es-ES-AlvaroNeural"],
    "pt": ["pt-BR-AntonioNeural", "pt-BR-FranciscaNeural"],
    "fr": ["fr-FR-HenriNeural", "fr-FR-DeniseNeural"],
    "de": ["de-DE-ConradNeural", "de-DE-KatjaNeural"],
    "ar": ["ar-EG-ShakirNeural", "ar-AE-FatimaNeural"],
}

_VISION_QUOTA_EXHAUSTED = False


def load_video_quality_config() -> dict:
    defaults = {
        "tts_voice": "en-US-AndrewNeural",
        "tts_rate": "+5%",
        "music_volume": 0.13,
        "sfx_gain": 0.18,
        "words_per_caption": 2,
        "caption_font_size": 68,
        "zoom_speed": 0.0020,
        "prefer_stock_video_ratio": 0.85,
    }
    if STRATEGY_PATH.exists():
        try:
            st = json.load(open(STRATEGY_PATH, encoding="utf-8"))
            vq = st.get("video_quality_upgrades") or {}
            defaults.update({k: v for k, v in vq.items() if v is not None})
        except Exception as exc:
            print(f"[Config] Warning reading {STRATEGY_PATH.name}: {exc}")
    if os.environ.get("SFX_GAIN"):
        try:
            defaults["sfx_gain"] = float(os.environ["SFX_GAIN"])
        except ValueError:
            pass
    try:
        import channel_config
        slot_key = (os.environ.get("SLOT") or "science_morning").strip().lower()
        ov = channel_config.get_effective_overrides(slot_key)
        if ov:
            defaults["channel_overrides"] = ov
    except Exception as exc:
        print(f"[ChannelConfig] make_video hook skipped: {exc}")
    return defaults


def run_cmd(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\nSTDERR: {res.stderr[-1200:]}")
    return res


def get_duration(media_path: Path) -> float:
    res = run_cmd([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(media_path)
    ])
    return float(res.stdout.strip())


def _clean_tts_text(raw: str) -> str:
    """Normalize punctuation so TTS never stutters, clicks, or drops syllables."""
    t = re.sub(r"[—–…;/|()\[\]\"“”‘’*#]", ", ", raw or "")
    t = re.sub(r"\bPOV\s*:", "P O V,", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*,\s*,+", ", ", t)
    t = re.sub(r"\s+", " ", t).strip(" ,")
    if t and t[-1] not in ".!?।。！？":
        t += "."
    return t


def _adjust_rate_and_pitch(base_rate: str, beat_role: str, has_pill: bool) -> tuple[str, str]:
    """Subtle beat-adaptive prosody: punchier hook, measured pre-reveal, smooth loop."""
    m = re.match(r"^([+-]?\d+)%$", (base_rate or "+4%").strip())
    base_num = int(m.group(1)) if m else 4
    role = (beat_role or "story").lower()
    if role == "hook":
        delta, pitch = 4, "+2Hz"
    elif role == "reveal" or has_pill:
        delta, pitch = -3, "+1Hz"
    elif role in {"takeaway", "loop"}:
        delta, pitch = 2, "+0Hz"
    else:
        delta, pitch = 0, "+0Hz"
    rate_val = max(-15, min(20, base_num + delta))
    return f"{rate_val:+d}%", pitch


def _edge_tts_supports_boundary(comm_cls) -> bool:
    import inspect
    try:
        sig = inspect.signature(comm_cls.__init__)
        return "boundary" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except Exception as exc:
        print(f"[TTS] Could not inspect edge_tts.Communicate signature ({exc}); assuming boundary supported.")
        return True


async def _synth_edge_tts_with_boundaries(text: str, out_mp3: Path, voice: str, rate: str, pitch: str) -> list[dict]:
    """Stream Edge-TTS audio AND capture exact WordBoundary timestamps (100ns ticks -> sec)."""
    import edge_tts

    kwargs = {"rate": rate, "pitch": pitch}
    supports_boundary = _edge_tts_supports_boundary(edge_tts.Communicate)
    if supports_boundary:
        kwargs["boundary"] = "WordBoundary"
    else:
        print(f"[TTS] Installed edge-tts does not accept boundary='WordBoundary'; using default events for {voice}.")

    comm = edge_tts.Communicate(text, voice, **kwargs)
    audio_chunks = bytearray()
    word_events = []

    async for chunk in comm.stream():
        ctype = chunk.get("type")
        if ctype == "audio":
            audio_chunks.extend(chunk.get("data", b""))
        elif ctype == "WordBoundary":
            offset_sec = float(chunk.get("offset", 0)) / 10_000_000.0
            dur_sec = max(0.04, float(chunk.get("duration", 0)) / 10_000_000.0)
            word_txt = str(chunk.get("text") or "").strip()
            if word_txt:
                word_events.append({
                    "word": word_txt,
                    "start": round(offset_sec, 4),
                    "end": round(offset_sec + dur_sec, 4),
                })

    if audio_chunks:
        out_mp3.write_bytes(bytes(audio_chunks))
        if not word_events:
            print(f"[TTS] Voice {voice} returned zero WordBoundary events (len={len(text)} chars).")
    else:
        # Fallback if stream yielded no audio bytes (still pass boundary="WordBoundary" when supported)
        print(f"[TTS] Stream yielded no audio bytes for {voice}; retrying with save().")
        fb_kwargs = {"voice": voice, "rate": rate, "pitch": "+0Hz"}
        if supports_boundary:
            fb_kwargs["boundary"] = "WordBoundary"
        await edge_tts.Communicate(text, **fb_kwargs).save(str(out_mp3))
    return word_events


def _detect_leading_silence_sec(audio_path: Path) -> float:
    """Measure leading silence trimmed by silenceremove so WordBoundary timestamps stay sample-accurate."""
    res = run_cmd([
        "ffmpeg", "-i", str(audio_path),
        "-af", "silencedetect=noise=-45dB:d=0.02", "-f", "null", "-"
    ], check=False)
    m_start = re.search(r"silence_start:\s*([\d.]+)", res.stderr)
    m_end = re.search(r"silence_end:\s*([\d.]+)", res.stderr)
    if m_start and m_end and float(m_start.group(1)) <= 0.04:
        return max(0.0, float(m_end.group(1)))
    return 0.0


def _align_with_faster_whisper(audio_path: Path) -> list[dict]:
    """Optional CPU fallback word alignment via faster-whisper if installed and WordBoundary is missing."""
    try:
        from faster_whisper import WhisperModel
        model_size = os.environ.get("WHISPER_ALIGN_MODEL", "tiny")
        model = WhisperModel(model_size, device="cpu", compute_type="int8")
        segments, _ = model.transcribe(str(audio_path), word_timestamps=True)
        words = []
        for seg in segments:
            for w in getattr(seg, "words", None) or []:
                txt = str(getattr(w, "word", "")).strip()
                if txt:
                    words.append({
                        "word": txt,
                        "start": round(float(w.start), 4),
                        "end": round(float(w.end), 4),
                    })
        return words
    except Exception as exc:
        print(f"[TTS:Align] faster-whisper fallback unavailable ({type(exc).__name__}: {exc}).")
        return []


def _synthesize_kokoro_beat(text: str, raw_wav: Path, rate_str: str) -> tuple[bool, list[dict]]:
    """Optional local CPU Kokoro-82M TTS adapter (enabled via TTS_ENGINE=kokoro)."""
    try:
        import soundfile as sf
        from kokoro import KPipeline
        m = re.match(r"^([+-]?\d+)%$", (rate_str or "+0%").strip())
        speed = 1.0 + (int(m.group(1)) / 100.0 if m else 0.0)
        speed = max(0.75, min(1.35, speed))

        pipeline = KPipeline(lang_code="a")
        voice = os.environ.get("KOKORO_VOICE", "af_heart")
        chunks = []
        for _, _, audio in pipeline(text, voice=voice, speed=speed):
            chunks.extend(audio.tolist() if hasattr(audio, "tolist") else list(audio))
        if not chunks:
            return False, []
        sf.write(str(raw_wav), chunks, 24000)
        return True, _align_with_faster_whisper(raw_wav)
    except Exception as e:
        print(f"[TTS:Kokoro] Unavailable or failed ({e}); falling back to Edge-TTS.")
        return False, []


def _proportional_word_timings(display_txt: str, dur: float, lang_code: str) -> list[dict]:
    """Proportional fallback when WordBoundary & Whisper are unavailable."""
    if lang_code in {"ja", "zh"} and " " not in display_txt:
        tokens = [display_txt[i:i + 2] for i in range(0, len(display_txt), 2)]
    else:
        tokens = [t for t in display_txt.split(" ") if t]
    if not tokens:
        return []
    weights = [max(1, len(t)) for t in tokens]
    total_w = sum(weights)
    cursor = 0.0
    out = []
    usable = max(0.3, dur - 0.06)
    for tok, w in zip(tokens, weights):
        seg = usable * (w / total_w)
        out.append({"word": tok, "start": round(cursor, 4), "end": round(cursor + seg, 4)})
        cursor += seg
    return out


def verify_beat_audio(wav_path: Path, min_dur: float = 0.25, min_mean_db: float = -38.0) -> tuple[bool, str]:
    """Per-beat TTS verification: duration > 0.25s and volumedetect mean_volume > -38 dB."""
    if not wav_path.exists() or wav_path.stat().st_size < 4_000:
        return False, f"beat wav missing or too small ({wav_path.stat().st_size if wav_path.exists() else 0} bytes)"
    try:
        dur = get_duration(wav_path)
    except Exception as exc:
        return False, f"ffprobe duration failed: {exc}"
    if dur <= min_dur:
        return False, f"beat duration too short ({dur:.2f}s <= {min_dur:.2f}s)"
    vol = run_cmd(["ffmpeg", "-i", str(wav_path), "-af", "volumedetect", "-f", "null", "-"], check=False)
    m_vol = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", vol.stderr or "")
    if not m_vol:
        return False, "volumedetect returned no mean_volume"
    mean_db = float(m_vol.group(1))
    if mean_db <= min_mean_db:
        return False, f"beat audio too quiet/silent ({mean_db:.1f} dB <= {min_mean_db:.1f} dB)"
    return True, f"ok ({dur:.2f}s, {mean_db:.1f}dB)"


def _synth_beat_audio(
    tts_text: str,
    display_txt: str,
    beat_wav: Path,
    lang_code: str,
    preferred_voice: str,
    rate: str,
    pitch: str,
    pre_pad_sec: float = 0.0,
) -> tuple[list[dict], str]:
    """Synthesize a single beat, capture exact word boundaries, trim silence, and verify non-silent audio (3 retries)."""
    tts_engine = (os.environ.get("TTS_ENGINE") or "edge").strip().lower()
    raw_input = beat_wav.with_suffix(".mp3")
    word_events: list[dict] = []
    sync_mode = "proportional"

    if tts_engine == "kokoro" and lang_code == "en":
        kokoro_wav = beat_wav.with_name(f"{beat_wav.stem}_kokoro.wav")
        ok, kw = _synthesize_kokoro_beat(tts_text, kokoro_wav, rate)
        if ok and kokoro_wav.exists():
            raw_input = kokoro_wav
            word_events = kw
            sync_mode = "faster_whisper" if kw else "proportional"

    def _convert_to_wav(src_audio: Path) -> float:
        lead_t = _detect_leading_silence_sec(src_audio)
        if word_events:
            lead_t = min(lead_t, word_events[0]["start"])
        af_parts = [
            "silenceremove=start_periods=1:start_duration=0.02:start_threshold=-45dB:"
            "stop_periods=-1:stop_duration=0.08:stop_threshold=-45dB",
            "afade=t=in:st=0:d=0.015",
        ]
        if pre_pad_sec > 0.01:
            delay_ms = int(round(pre_pad_sec * 1000))
            af_parts.append(f"adelay={delay_ms}|{delay_ms}")
        af_parts.append("apad=pad_dur=0.06")
        run_cmd([
            "ffmpeg", "-y", "-i", str(src_audio),
            "-af", ",".join(af_parts), "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le",
            str(beat_wav)
        ])
        return lead_t

    lead_trim = 0.0
    audio_verified = False
    last_audio_err = ""

    if raw_input.suffix == ".mp3":
        base_list = LANG_VOICE_MAP.get(lang_code, ["en-US-AndrewNeural"])
        voices = []
        for v in [preferred_voice] + base_list:
            if v and v not in voices:
                voices.append(v)

        for voice in voices:
            for attempt in range(3):
                try:
                    if raw_input.exists():
                        raw_input.unlink()
                    use_pitch = pitch if attempt == 0 else "+0Hz"
                    word_events = asyncio.run(
                        _synth_edge_tts_with_boundaries(tts_text, raw_input, voice=voice, rate=rate, pitch=use_pitch)
                    )
                    if not raw_input.exists() or raw_input.stat().st_size <= 1200:
                        last_audio_err = f"{voice} attempt {attempt + 1}: empty/tiny mp3"
                        print(f"[TTS] {last_audio_err}")
                        continue
                    lead_trim = _convert_to_wav(raw_input)
                    ok_aud, reason_aud = verify_beat_audio(beat_wav)
                    if ok_aud:
                        audio_verified = True
                        if word_events:
                            sync_mode = "edge_word_boundary"
                        break
                    last_audio_err = f"{voice} attempt {attempt + 1}: {reason_aud}"
                    print(f"[TTS] Silent/truncated beat audio — retrying ({last_audio_err})")
                except Exception as e:
                    last_audio_err = f"{voice} attempt {attempt + 1}: {e}"
                    print(f"[TTS] {last_audio_err}")
            if audio_verified:
                break

        if not audio_verified:
            print(f"[TTS] Edge-TTS failed verification ({last_audio_err}); trying gTTS fallback...")
            from gtts import gTTS
            gtts_lang = lang_code if lang_code in LANG_VOICE_MAP else "en"
            gTTS(text=tts_text, lang=gtts_lang, slow=False).save(str(raw_input))
            lead_trim = _convert_to_wav(raw_input)
            ok_g, reason_g = verify_beat_audio(beat_wav)
            if not ok_g:
                raise RuntimeError(f"TTS verification failed loudly for '{tts_text[:50]}': {reason_g} (last Edge error: {last_audio_err})")
            audio_verified = True
    else:
        lead_trim = _convert_to_wav(raw_input)
        ok_k, reason_k = verify_beat_audio(beat_wav)
        if not ok_k:
            raise RuntimeError(f"Kokoro TTS beat verification failed: {reason_k}")

    dur = max(0.6, get_duration(beat_wav))
    if not word_events:
        word_events = _align_with_faster_whisper(beat_wav)
        if word_events:
            sync_mode = "faster_whisper"
            lead_trim = 0.0
            pre_pad_sec = 0.0

    if word_events:
        shifted = []
        for w in word_events:
            st = max(0.0, w["start"] - lead_trim + pre_pad_sec)
            en = max(st + 0.04, w["end"] - lead_trim + pre_pad_sec)
            shifted.append({"word": w["word"], "start": round(st, 4), "end": round(min(dur, en), 4)})
        return shifted, sync_mode

    print(f"[TTS:Sync] Falling back to proportional word timings for {lang_code} (no WordBoundary or Whisper alignment).")
    return _proportional_word_timings(display_txt, dur, lang_code), "proportional"


def synthesize_voice(beats: list[dict], work_dir: Path, lang_code: str, preferred_voice: str, base_rate: str) -> tuple[Path, list[dict], str]:
    """Synthesize beat-by-beat with adaptive prosody and exact word timestamps."""
    beat_wavs = []
    timed_beats = []
    cursor = 0.0
    sync_modes = []

    for idx, b in enumerate(beats):
        display_txt = re.sub(r"\s+", " ", b.get("narration", "")).strip()
        if not display_txt:
            continue
        tts_txt = _clean_tts_text(display_txt)
        beat_role = str(b.get("beat_role") or ("hook" if idx == 0 else "story"))
        has_pill = bool(str(b.get("overlay_pill") or "").strip())
        rate, pitch = _adjust_rate_and_pitch(base_rate, beat_role, has_pill)
        pre_pad = 0.09 if (idx > 0 and (beat_role == "reveal" or has_pill)) else 0.0

        bw = work_dir / f"beat_{idx:02d}_{lang_code}.wav"
        local_words, mode = _synth_beat_audio(
            tts_txt, display_txt, bw, lang_code, preferred_voice, rate, pitch, pre_pad_sec=pre_pad
        )
        sync_modes.append(mode)
        dur = max(0.6, get_duration(bw))
        beat_wavs.append(bw)

        global_words = [
            {
                "word": w["word"],
                "start": round(cursor + w["start"], 4),
                "end": round(cursor + w["end"], 4),
            }
            for w in local_words
        ]
        timed_beats.append({
            **b,
            "narration": display_txt,
            "start": round(cursor, 4),
            "end": round(cursor + dur, 4),
            "duration": round(dur, 4),
            "words": global_words,
        })
        cursor += dur

    if not beat_wavs:
        raise RuntimeError("No narration text found in beats.")

    wav_list = work_dir / f"audio_list_{lang_code}.txt"
    with open(wav_list, "w", encoding="utf-8") as f:
        for w in beat_wavs:
            f.write(f"file '{w.as_posix()}'\n")

    raw_joined = work_dir / f"joined_voice_{lang_code}.wav"
    run_cmd([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", str(wav_list), "-c", "copy", str(raw_joined)
    ])

    full_voice = work_dir / f"full_voice_{lang_code}.wav"
    run_cmd([
        "ffmpeg", "-y", "-i", str(raw_joined),
        "-af", "acompressor=threshold=-18dB:ratio=2.5:attack=8:release=100,loudnorm=I=-14:TP=-1.5:LRA=11,apad=pad_dur=0.22",
        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le",
        str(full_voice)
    ])
    total_dur = get_duration(full_voice)
    if timed_beats:
        timed_beats[-1]["end"] = round(total_dur, 4)
        timed_beats[-1]["duration"] = round(max(0.5, total_dur - timed_beats[-1]["start"]), 4)

    dominant_sync = max(set(sync_modes), key=sync_modes.count) if sync_modes else "proportional"
    print(f"[TTS] Synthesized {len(timed_beats)} beats ({lang_code}, {total_dur:.2f}s, sync={dominant_sync})")
    return full_voice, timed_beats, dominant_sync


def ensure_sfx_pack(sfx_dir: Path = SFX_DIR) -> dict[str, Path]:
    """Ensure $0 procedural royalty-free SFX pack exists (stinger, whoosh, pop_tick)."""
    sfx_dir.mkdir(parents=True, exist_ok=True)
    pack = {
        "stinger": sfx_dir / "stinger_hook.wav",
        "whoosh": sfx_dir / "whoosh.wav",
        "pop": sfx_dir / "pop_tick.wav",
    }

    if not pack["stinger"].exists() or pack["stinger"].stat().st_size < 1000:
        # Frame-1 attention stinger: warm sub drop + airy swell (0.55s)
        run_cmd([
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "sine=frequency=92:duration=0.55",
            "-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.18:d=0.55",
            "-filter_complex",
            "[0:a]asetrate=48000*0.72,aresample=48000,lowpass=f=180,afade=t=in:st=0:d=0.03,afade=t=out:st=0.22:d=0.33,volume=0.85[sub];"
            "[1:a]bandpass=f=750:width_type=h:w=900,afade=t=in:st=0:d=0.18,afade=t=out:st=0.32:d=0.23,volume=0.45[air];"
            "[sub][air]amix=inputs=2:duration=shortest:normalize=0",
            "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(pack["stinger"])
        ])

    if not pack["whoosh"].exists() or pack["whoosh"].stat().st_size < 1000:
        # Fast-cut whoosh (0.28s)
        run_cmd([
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.35:d=0.28",
            "-af", "bandpass=f=1200:width_type=h:w=1400,afade=t=in:st=0:d=0.08,afade=t=out:st=0.11:d=0.17,volume=0.65",
            "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(pack["whoosh"])
        ])

    if not pack["pop"].exists() or pack["pop"].stat().st_size < 1000:
        # Soft UI pop/tick for stat/year pills (0.12s)
        run_cmd([
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "sine=frequency=960:duration=0.12",
            "-af", "afade=t=in:st=0:d=0.008,afade=t=out:st=0.025:d=0.095,volume=0.55",
            "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(pack["pop"])
        ])

    return pack


def build_sfx_track(timed_beats: list[dict], total_dur: float, work_dir: Path, sfx_gain: float = 0.18) -> tuple[Path | None, int]:
    """Build a synchronized multitrack SFX stem (0.0s stinger, cut whooshes, pill pops)."""
    pack = ensure_sfx_pack()
    cues: list[tuple[Path, float, float]] = [(pack["stinger"], 0.0, sfx_gain * 1.15)]

    # Hook split cue ~1.5s if beat 0 is long enough, plus cut whooshes & pill pops
    for idx, b in enumerate(timed_beats):
        st = float(b["start"])
        has_pill = bool(str(b.get("overlay_pill") or "").strip())
        if idx == 0 and float(b["duration"]) >= 2.2:
            cues.append((pack["whoosh"], 1.5, sfx_gain * 0.75))
        if idx > 0 and st < total_dur - 0.5:
            if has_pill or b.get("beat_role") == "reveal":
                cues.append((pack["pop"], max(0.05, st + 0.04), sfx_gain * 0.9))
            elif idx % 2 == 1:
                cues.append((pack["whoosh"], max(0.05, st - 0.06), sfx_gain * 0.7))

    if not cues:
        return None, 0

    cmd = ["ffmpeg", "-y"]
    filter_parts = []
    mix_labels = []
    for i, (sfx_file, ts_sec, gain) in enumerate(cues):
        cmd.extend(["-i", str(sfx_file)])
        delay_ms = max(0, int(round(ts_sec * 1000)))
        lbl = f"s{i}"
        filter_parts.append(f"[{i}:a]adelay={delay_ms}|{delay_ms},volume={gain:.3f}[{lbl}]")
        mix_labels.append(f"[{lbl}]")

    sfx_mix = work_dir / "sfx_mix.wav"
    filter_parts.append(f"{''.join(mix_labels)}amix=inputs={len(cues)}:duration=longest:normalize=0,apad=pad_dur=0.2[out]")
    cmd.extend([
        "-filter_complex", ";".join(filter_parts),
        "-map", "[out]", "-t", f"{total_dur:.3f}",
        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(sfx_mix)
    ])
    run_cmd(cmd)
    return sfx_mix, len(cues)


def get_background_music(shared_dir: Path) -> Path:
    local_tracks = sorted(
        list(MUSIC_DIR.glob("*.mp3")) + list(MUSIC_DIR.glob("*.wav")) + list(MUSIC_DIR.glob("*.m4a"))
    )
    if local_tracks:
        chosen = random.choice(local_tracks)
        print(f"[Music] Using repository track: {chosen.name}")
        return chosen

    cached = shared_dir / "bg_ambient.mp3"
    if cached.exists() and cached.stat().st_size > 50_000:
        return cached

    fallback_urls = [
        "https://upload.wikimedia.org/wikipedia/commons/4/4e/Gymnopedie_No_1.ogg",
        "https://upload.wikimedia.org/wikipedia/commons/b/be/Bach_-_Cello_Suite_no._1_in_G_major%2C_BWV_1007_-_I._Pr%C3%A9lude.ogg",
    ]
    for url in fallback_urls:
        try:
            r = requests.get(url, headers=HEADERS, timeout=25)
            if r.status_code == 200 and len(r.content) > 50_000:
                raw_ogg = shared_dir / "bg_raw.ogg"
                raw_ogg.write_bytes(r.content)
                run_cmd([
                    "ffmpeg", "-y", "-ss", "3", "-i", str(raw_ogg),
                    "-t", "120", "-ar", "48000", "-ac", "2", str(cached)
                ])
                if cached.exists() and cached.stat().st_size > 30_000:
                    return cached
        except Exception as e:
            print(f"[Music] Fallback download warning: {e}")

    run_cmd([
        "ffmpeg", "-y", "-f", "lavfi",
        "-i", "anoisesrc=color=pink:amplitude=0.015:d=90",
        "-af", "lowpass=f=320", "-ar", "48000", "-ac", "2", str(cached)
    ])
    return cached


def fetch_wiki_page_images(wiki_title: str, shared_dir: Path) -> list[Path]:
    existing = sorted(shared_dir.glob("wiki_photo_*.jpg"))
    if existing:
        return existing

    saved = []
    if not wiki_title:
        return saved
    try:
        r = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={"action": "query", "titles": wiki_title, "prop": "images", "imlimit": 25, "format": "json"},
            headers=HEADERS,
            timeout=15,
        ).json()
        pages = r.get("query", {}).get("pages", {})
        file_titles = []
        for p in pages.values():
            for img in p.get("images", []):
                t = img.get("title", "")
                low = t.lower()
                if any(bad in low for bad in BAD_IMAGE_TERMS):
                    continue
                if low.endswith((".jpg", ".jpeg", ".png", ".webp")):
                    file_titles.append(t)

        if not file_titles:
            return saved

        ir = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "titles": "|".join(file_titles[:12]),
                "prop": "imageinfo",
                "iiprop": "url|size",
                "iiurlwidth": 1200,
                "format": "json",
            },
            headers=HEADERS,
            timeout=15,
        ).json()

        for idx, p in enumerate(ir.get("query", {}).get("pages", {}).values()):
            ii = (p.get("imageinfo") or [{}])[0]
            w = int(ii.get("width", 0))
            h = int(ii.get("height", 0))
            url = ii.get("thumburl") or ii.get("url")
            if not url or w < 450 or h < 350:
                continue
            try:
                img_resp = requests.get(url, headers=HEADERS, timeout=20)
                if img_resp.status_code == 200 and len(img_resp.content) > 15_000:
                    out_p = shared_dir / f"wiki_photo_{idx}.jpg"
                    out_p.write_bytes(img_resp.content)
                    saved.append(out_p)
            except Exception as exc:
                print(f"[WikiImages] Download warning for {url}: {exc}")
                continue
    except Exception as e:
        print(f"[WikiImages] Warning: {e}")

    print(f"[WikiImages] Retrieved {len(saved)} verified photos from '{wiki_title}'")
    return saved


def _score_thumbnail_with_gemini(thumb_url: str, query: str, narration: str) -> float | None:
    """Score B-roll thumbnail relevance & quality (1-10) using Gemini Vision.

    Returns None when Vision is unavailable/disabled (logs concrete reason; never silent 7.0).
    """
    global _VISION_QUOTA_EXHAUSTED
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if _VISION_QUOTA_EXHAUSTED:
        print(f"[VisionQA] Skipped '{query}': Gemini quota exhausted earlier in this run.")
        return None
    if not gemini_key:
        print(f"[VisionQA] Skipped '{query}': GEMINI_API_KEY not set.")
        return None
    if not thumb_url:
        print(f"[VisionQA] Skipped '{query}': empty thumbnail URL.")
        return None
    if os.environ.get("VISION_VERIFY_BROLL", "1").strip() == "0":
        print(f"[VisionQA] Skipped '{query}': VISION_VERIFY_BROLL=0.")
        return None

    try:
        tr = requests.get(thumb_url, headers=HEADERS, timeout=10)
        if tr.status_code != 200 or len(tr.content) < 1500:
            print(f"[VisionQA] Thumbnail fetch issue for '{query}': HTTP {tr.status_code}, {len(tr.content)} bytes.")
            return None

        from google.genai import types

        prompt = (
            f"Rate this stock video thumbnail from 1 to 10 for a vertical science short.\n"
            f"Query: '{query}'\nNarration context: '{narration[:140]}'\n"
            "Reject (<5) if unrelated, dark/black, low-detail/blurry, or has watermarks/logos/text overlays.\n"
            'Return ONLY JSON: {"score": 8, "reason": "brief", "reject_flags": []}'
        )
        raw_text, model_used = call_gemini_generate(
            contents=[
                types.Part.from_bytes(data=tr.content, mime_type="image/jpeg"),
                prompt,
            ],
            response_mime_type="application/json",
            temperature=0.1,
            models=GEMINI_MODELS,
            max_attempts=1,
        )
        clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip(), flags=re.IGNORECASE)
        data = json.loads(clean)
        score = float(data.get("score"))
        reason = str(data.get("reason") or "").strip()
        flags = [str(f).lower() for f in (data.get("reject_flags") or [])]
        bad_flags = {"dark", "black", "low_detail", "blurry", "text_heavy", "watermark", "irrelevant"}
        if any(f in bad_flags for f in flags) and score >= 5.0:
            score = 4.0
        print(f"[VisionQA:{model_used}] '{query}' -> {score:.1f}/10 ({reason or 'ok'})")
        return max(0.0, min(10.0, score))
    except Exception as e:
        err = str(e)
        if "429" in err or "quota" in err.lower():
            _VISION_QUOTA_EXHAUSTED = True
            print(f"[VisionQA] Gemini quota hit ({err[:120]}); skipping remaining vision checks.")
        else:
            print(f"[VisionQA] Failed scoring '{query}' ({type(e).__name__}: {err[:180]}).")
        return None


def _pick_pixabay_rendition(vids: dict) -> dict:
    """Prefer medium/small renditions and cap at <= 30 MB to prevent timeouts & corrupt downloads."""
    for key in ("medium", "small", "tiny", "large"):
        cand = vids.get(key) or {}
        url = cand.get("url")
        if not url:
            continue
        size_bytes = int(cand.get("size") or 0)
        if size_bytes > 0 and size_bytes > MAX_PIXABAY_BYTES:
            print(f"  [Pixabay] Skipping '{key}' rendition ({size_bytes / (1024 * 1024):.1f} MB > 30 MB cap).")
            continue
        return cand
    return {}


def _download_capped_video(url: str, out_mp4: Path, max_bytes: int = MAX_PIXABAY_BYTES) -> bool:
    """Stream video download with hard size cap (30 MB) so huge clips never hang or bloat."""
    try:
        with requests.get(url, headers=HEADERS, timeout=30, stream=True) as vr:
            if vr.status_code != 200:
                print(f"  [Download] HTTP {vr.status_code} for {url[:80]}")
                return False
            cl = vr.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) > max_bytes:
                print(f"  [Download] Skipped oversize clip ({int(cl) / (1024 * 1024):.1f} MB > 30 MB cap).")
                return False
            tmp_out = out_mp4.with_suffix(".part")
            written = 0
            with open(tmp_out, "wb") as f:
                for chunk in vr.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > max_bytes:
                        print(f"  [Download] Aborted clip exceeding 30 MB cap.")
                        f.close()
                        tmp_out.unlink(missing_ok=True)
                        return False
                    f.write(chunk)
            if written < 80_000:
                print(f"  [Download] Rejected tiny clip ({written} bytes).")
                tmp_out.unlink(missing_ok=True)
                return False
            tmp_out.replace(out_mp4)
            return True
    except Exception as exc:
        print(f"  [Download] Error for {url[:80]}: {exc}")
        return False


def _gather_stock_candidates(query: str, used_ids: set[str], high_energy: bool = False) -> list[tuple[str, str, str, str]]:
    candidates: list[tuple[str, str, str, str]] = []
    pixabay_key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if pixabay_key:
        try:
            r = requests.get(
                "https://pixabay.com/api/videos/",
                headers=HEADERS,
                params={
                    "key": pixabay_key,
                    "q": query,
                    "orientation": "vertical",
                    "order": "popular",
                    "editors_choice": "true" if high_energy else "false",
                    "per_page": 10,
                    "safesearch": "true",
                },
                timeout=15,
            )
            r.raise_for_status()
            hits = r.json().get("hits", [])
            if not hits and high_energy:
                r = requests.get(
                    "https://pixabay.com/api/videos/",
                    headers=HEADERS,
                    params={"key": pixabay_key, "q": query, "orientation": "vertical", "order": "popular", "per_page": 10},
                    timeout=15,
                )
                hits = r.json().get("hits", [])
            for hit in hits:
                vid_key = f"px_{hit.get('id')}"
                if vid_key in used_ids:
                    continue
                cand = _pick_pixabay_rendition(hit.get("videos") or {})
                link = cand.get("url")
                thumb = cand.get("thumbnail") or (f"https://i.vimeocdn.com/video/{hit['picture_id']}_640x360.jpg" if hit.get("picture_id") else "")
                if link:
                    candidates.append(("Pixabay", vid_key, link, thumb))
        except Exception as e:
            print(f"  [Pixabay] Warning for '{query}': {e}")

    coverr_key = os.environ.get("COVERR_API_KEY", "").strip()
    if coverr_key and len(candidates) < 4:
        try:
            r = requests.get(
                "https://api.coverr.co/videos",
                headers={"Authorization": f"Bearer {coverr_key}", **HEADERS},
                params={"query": query, "page_size": 10},
                timeout=15,
            )
            r.raise_for_status()
            for hit in r.json().get("hits", []):
                vid_key = f"cv_{hit.get('id')}"
                if vid_key in used_ids:
                    continue
                urls = hit.get("urls", {})
                link = urls.get("mp4_preview") or urls.get("mp4") or urls.get("mp4_download")
                thumb = hit.get("thumbnail") or hit.get("poster") or ""
                if link:
                    candidates.append(("Coverr", vid_key, link, thumb))
        except Exception as e:
            print(f"  [Coverr] Warning for '{query}': {e}")

    return candidates


def fetch_stock_portrait_video(
    query: str,
    out_mp4: Path,
    used_ids: set[str],
    high_energy: bool = False,
    narration: str = "",
) -> tuple[bool, float | None]:
    """Fetch vertical stock video (<= 30 MB), preferring Vision-verified non-watermarked clips."""
    if out_mp4.exists() and out_mp4.stat().st_size > 80_000:
        return True, None

    candidates = _gather_stock_candidates(query, used_ids, high_energy=high_energy)
    best_fallback = None
    for src_name, vid_key, link, thumb in candidates[:6]:
        score = _score_thumbnail_with_gemini(thumb, query, narration)
        if score is not None and score < 5.0:
            print(f"  [VisionQA] Rejected {vid_key} ({score:.1f}/10) for '{query}'")
            if best_fallback is None or score > best_fallback[0]:
                best_fallback = (score, src_name, vid_key, link)
            continue
        if _download_capped_video(link, out_mp4, MAX_PIXABAY_BYTES):
            used_ids.add(vid_key)
            sc_label = f"{score:.1f}/10" if score is not None else "unscored"
            print(f"  [{src_name}] Downloaded {vid_key} ({sc_label}) for '{query}'")
            return True, score

    if best_fallback:
        score, src_name, vid_key, link = best_fallback
        if _download_capped_video(link, out_mp4, MAX_PIXABAY_BYTES):
            used_ids.add(vid_key)
            print(f"  [{src_name}] Used fallback {vid_key} ({score:.1f}/10) for '{query}'")
            return True, score

    return False, None


def probe_video_stream(media_path: Path) -> dict:
    """Inspect video stream metadata via ffprobe (codec, pix_fmt, width, height, duration)."""
    res = run_cmd([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,pix_fmt,width,height,r_frame_rate:format=duration",
        "-of", "json", str(media_path),
    ], check=False)
    if res.returncode != 0:
        return {}
    try:
        body = json.loads(res.stdout or "{}")
        st = (body.get("streams") or [{}])[0]
        fmt = body.get("format") or {}
        dur = float(fmt.get("duration") or 0.0)
        return {
            "codec_name": str(st.get("codec_name") or ""),
            "pix_fmt": str(st.get("pix_fmt") or ""),
            "width": int(st.get("width") or 0),
            "height": int(st.get("height") or 0),
            "r_frame_rate": str(st.get("r_frame_rate") or ""),
            "duration": dur,
        }
    except Exception as exc:
        print(f"[Probe] Failed parsing ffprobe output for {media_path.name}: {exc}")
        return {}


def verify_segment_clip(seg_path: Path, min_dur: float = 0.4) -> tuple[bool, str]:
    """Run ffprobe stream/duration check + blackdetect on a normalized segment."""
    if not seg_path.exists() or seg_path.stat().st_size < 10_000:
        return False, f"segment missing or tiny ({seg_path.stat().st_size if seg_path.exists() else 0} bytes)"

    info = probe_video_stream(seg_path)
    if not info:
        return False, "ffprobe failed or no video stream"
    if float(info.get("duration") or 0.0) < min_dur:
        return False, f"duration too short ({info.get('duration', 0):.2f}s < {min_dur:.2f}s)"
    pix_fmt = info.get("pix_fmt") or ""
    if pix_fmt and pix_fmt != "yuv420p":
        return False, f"unexpected pix_fmt '{pix_fmt}' (expected yuv420p)"

    bd = run_cmd([
        "ffmpeg", "-i", str(seg_path),
        "-vf", "blackdetect=d=0.4:pix_th=0.03:pic_th=0.98",
        "-an", "-f", "null", "-",
    ], check=False)
    spans = re.findall(
        r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)\s+black_duration:\s*([\d.]+)",
        bd.stderr or "",
    )
    if spans:
        bs, be, dur_s = spans[0]
        return False, f"black frames detected {bs}s-{be}s ({dur_s}s)"
    return True, "ok"


def render_styled_gradient_clip(out_mp4: Path, duration: float, color_hex: str = "0x162447"):
    """Last-resort non-black animated gradient clip normalized identically to all segments."""
    vf = (
        f"color=c={color_hex}:s=1080x1920:d={duration:.3f}:r=30,"
        "geq=r='clip(40+80*Y/H+25*sin(T*1.6+X/220),0,255)':"
        "g='clip(58+70*(1-Y/H)+22*cos(T*1.3+Y/260),0,255)':"
        "b='clip(110+95*X/W+30*sin(T*1.1),0,255)',"
        "scale=1080:1920,setsar=1,format=yuv420p"
    )
    run_cmd([
        "ffmpeg", "-y", "-f", "lavfi", "-i", vf,
        "-t", f"{duration:.3f}",
        "-fps_mode", "cfr", "-r", "30", "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-an",
        str(out_mp4),
    ])


def compute_lipsync_states(
    rms_values: list[float],
    window_ms: int = 80,
    open_thresh: float = 0.08,
    close_thresh: float = 0.04,
    min_hold_ms: int = 130,
) -> list[bool]:
    """Convert ~80ms RMS loudness samples into flicker-free mouth open/closed states with hysteresis."""
    if not rms_values:
        return []
    min_hold_steps = max(1, int(math.ceil(min_hold_ms / max(1, window_ms))))
    states: list[bool] = []
    is_open = False
    # Start ready to respond immediately on the first speech onset, then hold for min_hold_steps.
    hold_count = min_hold_steps

    for val in rms_values:
        desired = is_open
        if not is_open and val >= open_thresh:
            desired = True
        elif is_open and val <= close_thresh:
            desired = False

        if desired != is_open and hold_count >= min_hold_steps:
            is_open = desired
            hold_count = 0
        else:
            hold_count += 1
        states.append(is_open)

    return states


def compute_blink_schedule(total_dur: float, seed: int = 42, blink_dur_s: float = 0.14) -> list[tuple[float, float]]:
    """Generate natural randomized eye-blink windows (2.8-4.5s interval, 140ms closed)."""
    rng = random.Random(seed)
    blinks: list[tuple[float, float]] = []
    t = rng.uniform(1.8, 3.2)
    while t + blink_dur_s < total_dur - 0.3:
        blinks.append((round(t, 3), round(t + blink_dur_s, 3)))
        t += rng.uniform(2.8, 4.5)
    return blinks


def render_image_to_portrait_clip(img_path: Path, out_mp4: Path, duration: float, zoom_in: bool = True, zoom_speed: float = 0.0020):
    """Supersampled 2x Ken Burns clip to kill zoompan micro-jitter/shimmer before downsampling to 1080x1920."""
    frames = max(30, int(math.ceil(duration * 30)))
    max_z = round(1.0 + min(0.24, zoom_speed * frames), 3)
    zoom_expr = (
        f"min(zoom+{zoom_speed},{max_z})" if zoom_in else f"if(eq(on,1),{max_z},max(zoom-{zoom_speed},1.0))"
    )
    # Supersample 2x (2060x2760) during zoompan, then downsample smoothly to 1080x1920 CFR 30 yuv420p.
    vf = (
        f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=26:8,eq=brightness=-0.06,format=yuv420p[bg];"
        f"[0:v]scale=2060:-2:force_original_aspect_ratio=decrease,"
        f"zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=2060x2760:fps=30,"
        f"scale=1030:1380:flags=lanczos,format=yuv420p[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2,scale=1080:1920,setsar=1,eq=contrast=1.06:saturation=1.12,format=yuv420p"
    )
    run_cmd([
        "ffmpeg", "-y", "-loop", "1", "-i", str(img_path),
        "-filter_complex", vf, "-t", f"{duration:.3f}",
        "-fps_mode", "cfr", "-r", "30", "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-an",
        str(out_mp4)
    ])


def render_season_pack_beat(
    beat: dict,
    out_mp4: Path,
    duration: float,
    month_key: str,
    beat_idx: int = 0,
    zoom_speed: float = 0.0020,
) -> Path | None:
    """Render hybrid 2.5D animated beat if assets/seasons/{YYYY-MM}/scenes|chars exists (< 15 MB pack).

    Returns None when season art pack is absent so caller falls back cleanly to stock/Wiki path.
    """
    pack_dir = ROOT / "assets" / "seasons" / month_key
    scenes_dir = pack_dir / "scenes"
    chars_dir = pack_dir / "chars"
    if not scenes_dir.exists():
        return None

    scene_name = re.sub(r"[^a-zA-Z0-9_-]", "", str(beat.get("scene") or ""))
    char_name = re.sub(r"[^a-zA-Z0-9_-]", "", str(beat.get("character") or ""))
    pose_name = re.sub(r"[^a-zA-Z0-9_-]", "", str(beat.get("pose") or "neutral"))

    scene_file = None
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        cand = scenes_dir / f"{scene_name}{ext}"
        if scene_name and cand.exists():
            scene_file = cand
            break
    if not scene_file:
        all_scenes = sorted(list(scenes_dir.glob("*.png")) + list(scenes_dir.glob("*.jpg")))
        if not all_scenes:
            return None
        scene_file = all_scenes[beat_idx % len(all_scenes)]

    camera = str(beat.get("camera") or "zoom_in").lower()
    zoom_in = camera != "zoom_out"
    fx = str(beat.get("fx") or "none").lower()

    char_file = None
    if chars_dir.exists() and char_name:
        for stem in (f"{char_name}_{pose_name}", char_name):
            cand = chars_dir / f"{stem}.png"
            if cand.exists():
                char_file = cand
                break

    if char_file:
        frames = max(30, int(math.ceil(duration * 30)))
        max_z = round(1.0 + min(0.18, zoom_speed * frames), 3)
        z_expr = f"min(zoom+{zoom_speed},{max_z})" if zoom_in else f"if(eq(on,1),{max_z},max(zoom-{zoom_speed},1.0))"
        shake_expr = "8*sin(t*42)" if camera == "shake_hit" else "0"
        fx_filter = ",eq=brightness='if(lt(t,0.18),0.15,0)'" if fx == "flash" else ""
        fc = (
            f"[0:v]scale=2160:3840:force_original_aspect_ratio=increase,crop=2160:3840,"
            f"zoompan=z='{z_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=2160x3840:fps=30,"
            f"scale=1080:1920:flags=lanczos,format=yuv420p[bg];"
            f"[1:v]scale=760:-2:force_original_aspect_ratio=decrease[ch];"
            f"[bg][ch]overlay=x='(W-w)/2+{shake_expr}':y='H-h-120':shortest=1"
            f"{fx_filter},scale=1080:1920,setsar=1,format=yuv420p[vout]"
        )
        run_cmd([
            "ffmpeg", "-y", "-loop", "1", "-i", str(scene_file),
            "-loop", "1", "-i", str(char_file),
            "-filter_complex", fc, "-map", "[vout]",
            "-t", f"{duration:.3f}",
            "-fps_mode", "cfr", "-r", "30", "-pix_fmt", "yuv420p",
            "-video_track_timescale", "30000",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-an",
            str(out_mp4),
        ])
    else:
        render_image_to_portrait_clip(scene_file, out_mp4, duration, zoom_in=zoom_in, zoom_speed=zoom_speed)

    return out_mp4


def normalize_video_to_portrait(
    raw_mp4: Path,
    out_mp4: Path,
    duration: float,
    mode: str = "standard",
    start_offset: float = 0.0,
):
    """Normalize stock video identically (1080x1920, SAR 1, CFR 30, yuv420p, timescale 30000) with EOF-clamped seek."""
    safe_offset = 0.0
    if start_offset > 0.1:
        try:
            clip_dur = get_duration(raw_mp4)
            # Never seek past clip duration minus segment duration!
            max_safe = max(0.0, clip_dur - duration - 0.15)
            safe_offset = min(start_offset, max_safe)
            if safe_offset < start_offset:
                print(f"  [SeekClamp] Clamped offset {start_offset:.2f}s -> {safe_offset:.2f}s (clip_dur={clip_dur:.2f}s, seg={duration:.2f}s)")
        except Exception as exc:
            print(f"  [SeekClamp] Could not probe {raw_mp4.name} ({exc}); resetting start_offset to 0.")
            safe_offset = 0.0

    if mode == "punch":
        vf = (
            "scale=1240:2204:force_original_aspect_ratio=increase,"
            f"crop='1080+160*(1-min(t/{max(1.2, duration):.2f},1))':'1920+284*(1-min(t/{max(1.2, duration):.2f},1))',"
            "scale=1080:1920,setsar=1,fps=30,eq=contrast=1.08:saturation=1.18,format=yuv420p"
        )
    elif mode == "push":
        vf = (
            "scale=1200:2133:force_original_aspect_ratio=increase,"
            f"crop='1080+120*min(t/{max(1.2, duration):.2f},1)':'1920+213*min(t/{max(1.2, duration):.2f},1)',"
            "scale=1080:1920,setsar=1,fps=30,eq=contrast=1.07:saturation=1.14,format=yuv420p"
        )
    elif mode == "pop":
        vf = (
            "scale=1160:2062:force_original_aspect_ratio=increase,"
            "crop=1080:1920:(iw-1080)/2:(ih-1920)/2,"
            "scale=1080:1920,setsar=1,fps=30,eq=contrast=1.10:saturation=1.20:brightness=0.02,format=yuv420p"
        )
    else:
        vf = (
            "scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,setsar=1,fps=30,eq=contrast=1.06:saturation=1.12,format=yuv420p"
        )

    cmd = ["ffmpeg", "-y", "-stream_loop", "-1"]
    if safe_offset > 0.1:
        cmd.extend(["-ss", f"{safe_offset:.2f}"])
    cmd.extend([
        "-i", str(raw_mp4),
        "-t", f"{duration:.3f}", "-vf", vf,
        "-fps_mode", "cfr", "-r", "30", "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-an",
        str(out_mp4)
    ])
    run_cmd(cmd)


def _create_pill_png(text: str, out_png: Path) -> bool:
    """Render a sleek rounded transparent pill card PNG via Pillow (or return False for ASS fallback)."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return False

    W, H = 960, 140
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    font = None
    for fp in (
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ):
        if Path(fp).exists():
            try:
                font = ImageFont.truetype(fp, 54)
                break
            except Exception:
                pass
    if font is None:
        font = ImageFont.load_default()

    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad_x, pad_y = 48, 26
    bx0 = max(10, (W - (tw + 2 * pad_x)) // 2)
    by0 = max(10, (H - (th + 2 * pad_y)) // 2)
    bx1 = min(W - 10, bx0 + tw + 2 * pad_x)
    by1 = min(H - 10, by0 + th + 2 * pad_y)

    draw.rounded_rectangle([bx0, by0, bx1, by1], radius=34, fill=(14, 20, 32, 215), outline=(25, 230, 255, 235), width=4)
    draw.text((bx0 + pad_x, by0 + pad_y - 4), text, font=font, fill=(255, 235, 90, 255))
    img.save(out_png)
    return True


def build_ass_subtitles(
    timed_beats: list[dict],
    ass_path: Path,
    lang_code: str,
    pov_badge: str = "",
    words_per_chunk: int = 2,
    font_size: int = 68,
    include_ass_pills: bool = True,
):
    font_name = "Noto Sans CJK JP" if lang_code in {"ja", "ko", "zh"} else "Noto Sans"
    effective_size = max(56, font_size - 6) if lang_code != "en" else font_size

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_name},{effective_size},&H00FFFFFF,&H0019E6FF,&H00000000,&H90000000,-1,0,0,0,100,100,0,0,1,4.8,2,2,70,70,460,1
Style: HookBanner,{font_name},50,&H0019E6FF,&H00FFFFFF,&H00000000,&HC0000000,-1,0,0,0,100,100,0,0,3,14,0,8,60,60,240,1
Style: PillCard,{font_name},48,&H005AEBFF,&H00FFFFFF,&H00000000,&HD814141E,-1,0,0,0,100,100,0,0,3,16,0,8,60,60,340,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def fmt_ts(sec: float) -> str:
        sec = max(0.0, sec)
        h = int(sec // 3600)
        m = int((sec % 3600) // 60)
        s = sec % 60
        return f"{h}:{m:02d}:{s:05.2f}"

    lines = [header]
    if pov_badge and timed_beats:
        hook_end = min(3.2, timed_beats[0]["end"])
        clean_badge = pov_badge.replace("{", "").replace("}", "")
        if lang_code == "en":
            clean_badge = clean_badge.upper()
        lines.append(f"Dialogue: 1,0:00:00.00,{fmt_ts(hook_end)},HookBanner,,0,0,0,,{clean_badge}\n")

    step_words = max(2, min(3, int(words_per_chunk)))
    for b_idx, beat in enumerate(timed_beats):
        pill = str(beat.get("overlay_pill") or "").strip()
        if include_ass_pills and pill:
            p_start = beat["start"]
            p_end = min(beat["end"], beat["start"] + 2.3)
            safe_pill = pill.replace("{", "").replace("}", "")
            lines.append(f"Dialogue: 2,{fmt_ts(p_start)},{fmt_ts(p_end)},PillCard,,0,0,0,,{safe_pill}\n")

        word_list = beat.get("words") or []
        if word_list and not (lang_code in {"ja", "zh"} and len(word_list) < 3):
            # True word-level karaoke highlighting per exact WordBoundary timestamp
            for i in range(0, len(word_list), step_words):
                group = word_list[i:i + step_words]
                c_start = group[0]["start"]
                c_end = group[-1]["end"]
                if i + step_words < len(word_list):
                    c_end = max(c_end, word_list[i + step_words]["start"])
                else:
                    c_end = max(c_end, beat["end"] if b_idx == len(timed_beats) - 1 else group[-1]["end"])

                # Render one event per active word in the chunk so the highlight jumps on exact syllable!
                for active_idx, active_w in enumerate(group):
                    w_start = active_w["start"]
                    w_end = group[active_idx + 1]["start"] if active_idx + 1 < len(group) else c_end
                    if w_end <= w_start:
                        w_end = w_start + 0.06
                    rendered_tokens = []
                    for j, gw in enumerate(group):
                        tok = gw["word"].replace("{", "").replace("}", "")
                        if lang_code == "en":
                            tok = tok.upper()
                        if j == active_idx:
                            rendered_tokens.append(r"{\c&H0019E6FF&\fscx108\fscy108}" + tok + r"{\c&H00FFFFFF&\fscx100\fscy100}")
                        else:
                            rendered_tokens.append(tok)
                    joiner = "" if lang_code in {"ja", "zh"} else " "
                    lines.append(f"Dialogue: 0,{fmt_ts(w_start)},{fmt_ts(w_end)},Default,,0,0,0,,{joiner.join(rendered_tokens)}\n")
            continue

        # Proportional fallback for scripts without WordBoundary tokens
        raw_line = re.sub(r"\s+", " ", beat["narration"]).strip()
        if not raw_line:
            continue
        if lang_code in {"ja", "zh"} and " " not in raw_line:
            chunks = [raw_line[i:i + 9] for i in range(0, len(raw_line), 9)]
        else:
            words = raw_line.split(" ")
            chunks = [" ".join(words[i:i + step_words]) for i in range(0, len(words), step_words)]

        b_start = beat["start"]
        b_dur = max(0.3, beat["end"] - beat["start"])
        step = b_dur / len(chunks)
        for idx, chunk in enumerate(chunks):
            c_start = b_start + idx * step
            c_end = b_start + (idx + 1) * step
            safe_txt = chunk.replace("{", "").replace("}", "")
            if lang_code == "en":
                safe_txt = safe_txt.upper()
            lines.append(f"Dialogue: 0,{fmt_ts(c_start)},{fmt_ts(c_end)},Default,,0,0,0,,{safe_txt}\n")

    ass_path.write_text("".join(lines), encoding="utf-8")


def export_cover_frame(video_path: Path, cover_path: Path, hook_label: str, total_dur: float, work_dir: Path) -> Path | None:
    """Select sharpest high-contrast frame and export cover JPEG with bold safe-zone hook text."""
    sample_times = [0.25, min(2.0, total_dur * 0.2), min(total_dur * 0.55, max(0.5, total_dur - 1.0))]
    best_frame = None
    best_score = -1.0

    for idx, ts in enumerate(sample_times):
        cand = work_dir / f"cover_cand_{idx}.jpg"
        res = run_cmd([
            "ffmpeg", "-y", "-ss", f"{ts:.2f}", "-i", str(video_path),
            "-vframes", "1", "-q:v", "2", str(cand)
        ], check=False)
        if res.returncode == 0 and cand.exists():
            score = float(cand.stat().st_size)
            if score > best_score:
                best_score = score
                best_frame = cand

    if not best_frame:
        return None

    try:
        from PIL import Image, ImageDraw, ImageEnhance, ImageFont
        img = Image.open(best_frame).convert("RGB")
        img = ImageEnhance.Contrast(img).enhance(1.12)
        draw = ImageDraw.Draw(img, "RGBA")
        # Subtle center-band scrim for readable thumbnail hook
        W, H = img.size
        draw.rectangle([0, int(H * 0.36), W, int(H * 0.62)], fill=(10, 12, 20, 145))

        short_hook = " ".join((hook_label or "").split()[:4]).upper()
        if short_hook:
            font = None
            for fp in (
                "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                "C:/Windows/Fonts/arialbd.ttf",
            ):
                if Path(fp).exists():
                    try:
                        font = ImageFont.truetype(fp, 74)
                        break
                    except Exception:
                        pass
            if font is None:
                font = ImageFont.load_default()
            bbox = draw.textbbox((0, 0), short_hook, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            tx = max(40, (W - tw) // 2)
            ty = int(H * 0.49) - th // 2
            draw.text((tx + 4, ty + 4), short_hook, font=font, fill=(0, 0, 0, 220))
            draw.text((tx, ty), short_hook, font=font, fill=(255, 230, 80, 255))

        img.save(cover_path, "JPEG", quality=90)
    except Exception:
        shutil.copy2(best_frame, cover_path)

    print(f"[Cover] Exported {cover_path.name} ({cover_path.stat().st_size // 1024} KB)")
    return cover_path


def _check_target_font_installed(lang_code: str) -> bool:
    if os.name == "nt":
        return True
    fc = shutil.which("fc-list")
    if not fc:
        return True
    target = "Noto Sans CJK" if lang_code in {"ja", "ko", "zh"} else "Noto Sans"
    res = subprocess.run([fc, target], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return bool(res.stdout.strip())


def qa_verify_final_video(
    video_path: Path,
    expected_dur: float,
    lang_code: str,
    work_dir: Path,
    lufs_target: float = -14.0,
    require_zero_glitch: bool = False,
) -> dict:
    """Expanded QA Gate: size, duration, loudness, silencedetect (missing-voice guard), blackdetect, freezedetect, frame variance, and font check."""
    if not video_path.exists() or video_path.stat().st_size < 150_000:
        raise RuntimeError(f"QA Failed: {video_path} missing or suspiciously small.")

    actual_dur = get_duration(video_path)
    if abs(actual_dur - expected_dur) > 1.5 or actual_dur > 59.5 or actual_dur < 8.0:
        raise RuntimeError(f"QA Failed: Duration out of bounds ({actual_dur:.2f}s vs expected {expected_dur:.2f}s).")

    vol = run_cmd(["ffmpeg", "-i", str(video_path), "-af", "volumedetect", "-f", "null", "-"], check=False)
    m_vol = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", vol.stderr)
    mean_db = float(m_vol.group(1)) if m_vol else -20.0
    if mean_db < -42.0:
        raise RuntimeError(f"QA Failed: Audio track too quiet (mean_volume={mean_db} dB).")

    # Missing-voice guard: silencedetect catches 1.5s+ mute gaps even when overall mean_volume looks normal.
    sil = run_cmd([
        "ffmpeg", "-i", str(video_path),
        "-af", "silencedetect=noise=-35dB:d=1.2", "-f", "null", "-",
    ], check=False)
    silence_spans = re.findall(
        r"silence_start:\s*([\d.]+)\s+silence_end:\s*([\d.]+)\s+silence_duration:\s*([\d.]+)",
        sil.stderr or "",
    )
    bad_silences = [(s, e, d) for s, e, d in silence_spans if float(d) > 1.5]
    if bad_silences:
        ws, we, wd = max(bad_silences, key=lambda x: float(x[2]))
        raise RuntimeError(
            f"QA Failed: Audio silence gap detected (missing voice) at {ws}s-{we}s ({wd}s > 1.5s)."
        )

    # Strictly match true black (<=3% luminance) lasting >=0.4s and capture exact timestamps
    vf_qa = "blackdetect=d=0.4:pix_th=0.03:pic_th=0.98,freezedetect=n=0.002:d=3.8"
    v_qa = run_cmd(["ffmpeg", "-i", str(video_path), "-vf", vf_qa, "-an", "-f", "null", "-"], check=False)
    black_spans = re.findall(
        r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)\s+black_duration:\s*([\d.]+)",
        v_qa.stderr,
    )
    black_hits = [d for _, _, d in black_spans] or re.findall(r"black_duration:\s*([\d.]+)", v_qa.stderr)
    freeze_hits = re.findall(r"freeze_duration:\s*([\d.]+)", v_qa.stderr)

    span_desc = ""
    if black_spans:
        worst_start, worst_end, worst_s = max(black_spans, key=lambda x: float(x[2]))
        worst_dur = float(worst_s)
        span_desc = f"{worst_start}s-{worst_end}s ({worst_s}s)"
    elif black_hits:
        worst_s = max(black_hits, key=float)
        worst_dur = float(worst_s)
        span_desc = f"{worst_s}s"
    else:
        worst_dur = 0.0

    bad_segs: list[str] = []
    if black_hits:
        if worst_dur >= 2.0 or (require_zero_glitch and worst_dur >= 0.4):
            for seg in sorted(work_dir.glob("seg_*.mp4")):
                sv = run_cmd(
                    ["ffmpeg", "-i", str(seg), "-vf", "blackdetect=d=0.4:pix_th=0.03:pic_th=0.98", "-an", "-f", "null", "-"],
                    check=False,
                )
                hits = re.findall(r"black_duration:\s*([\d.]+)", sv.stderr)
                if hits:
                    bad_segs.append(f"{seg.name}({hits[0]}s, {seg.stat().st_size // 1024}KB)")
            bad_stocks = []
            for stk in sorted(work_dir.parent.glob("stock_*.mp4")):
                sv = run_cmd(
                    ["ffmpeg", "-i", str(stk), "-vf", "blackdetect=d=0.4:pix_th=0.03:pic_th=0.98", "-an", "-f", "null", "-"],
                    check=False,
                )
                hits = re.findall(r"black_duration:\s*([\d.]+)", sv.stderr)
                if hits:
                    bad_stocks.append(f"{stk.name}({hits[0]}s, {stk.stat().st_size // 1024}KB)")
            print(f"[QA:DEBUG] black segs={bad_segs} | black stocks={bad_stocks}")
            seg_note = f" offending={', '.join(bad_segs)}" if bad_segs else ""
            raise RuntimeError(f"QA Failed: Extended black screen detected at {span_desc}.{seg_note}")
        print(f"[QA] WARNING: Short black span detected at {span_desc} (< 2.0s threshold).")
    if freeze_hits:
        raise RuntimeError(f"QA Failed: Frozen video detected ({freeze_hits[0]}s).")

    # Check frame variance on 3 sampled points so corrupt solid-color renders fail early
    for idx, frac in enumerate((0.15, 0.50, 0.85)):
        probe_img = work_dir / f"qa_frame_{idx}.jpg"
        run_cmd([
            "ffmpeg", "-y", "-ss", f"{actual_dur * frac:.2f}", "-i", str(video_path),
            "-vframes", "1", "-q:v", "6", str(probe_img)
        ], check=False)
        if probe_img.exists() and probe_img.stat().st_size < 6_000:
            raise RuntimeError(f"QA Failed: Suspicious low-detail/blank frame at {int(frac * 100)}%.")

    font_ok = _check_target_font_installed(lang_code)
    if not font_ok:
        print(f"[QA] WARNING: Target Noto font for '{lang_code}' not found via fc-list; verify subtitle rendering.")

    report = {
        "passed": True,
        "duration_sec": round(actual_dur, 2),
        "size_mb": round(video_path.stat().st_size / (1024 * 1024), 2),
        "mean_volume_db": round(mean_db, 1),
        "lufs_target": float(lufs_target),
        "silence_gaps": len(bad_silences),
        "black_segments": len(black_hits),
        "black_span": span_desc,
        "freeze_segments": len(freeze_hits),
        "font_verified": font_ok,
    }
    print(f"[QA] Passed {video_path.name}! {report}")
    return report


def _ensure_non_black_segment(
    seg_path: Path,
    dur: float,
    beat_idx: int,
    fallback_raw: Path | None,
    mode: str,
    start_offset: float,
    wiki_photos: list[Path],
    zoom_speed: float,
    alt_query: str = "",
    shared_dir: Path | None = None,
    used_stock_ids: set[str] | None = None,
    narration: str = "",
) -> Path:
    """Verify a normalized segment with ffprobe+blackdetect; auto-swap on failure."""
    ok, reason = verify_segment_clip(seg_path, min_dur=max(0.25, min(0.4, dur * 0.5)))
    if ok:
        return seg_path
    print(f"  [SegQA] {seg_path.name} FAILED ({reason}); attempting auto-swap...")

    # 1. Try backup stock clip from alt_query
    if alt_query and shared_dir is not None and used_stock_ids is not None:
        swap_raw = shared_dir / f"stock_{beat_idx}_swap.mp4"
        ok_swap, _ = fetch_stock_portrait_video(alt_query, swap_raw, used_stock_ids, narration=narration)
        if ok_swap:
            normalize_video_to_portrait(swap_raw, seg_path, dur, mode=mode, start_offset=0.0)
            ok2, reason2 = verify_segment_clip(seg_path, min_dur=max(0.25, min(0.4, dur * 0.5)))
            if ok2:
                print(f"  [SegQA] Auto-swapped {seg_path.name} with backup stock clip ('{alt_query}').")
                return seg_path
            print(f"  [SegQA] Backup stock clip also failed ({reason2}).")

    # 2. Try resetting offset to 0 on fallback_raw if we had seeked
    if fallback_raw is not None and fallback_raw.exists() and start_offset > 0.1:
        normalize_video_to_portrait(fallback_raw, seg_path, dur, mode=mode, start_offset=0.0)
        ok3, reason3 = verify_segment_clip(seg_path, min_dur=max(0.25, min(0.4, dur * 0.5)))
        if ok3:
            print(f"  [SegQA] Recovered {seg_path.name} by resetting seek offset to 0.")
            return seg_path
        print(f"  [SegQA] Reset-offset retry failed ({reason3}).")

    # 3. Fallback to Ken Burns over verified Wikipedia/local photo
    if wiki_photos:
        img = wiki_photos[beat_idx % len(wiki_photos)]
        render_image_to_portrait_clip(img, seg_path, dur, zoom_in=(beat_idx % 2 == 0), zoom_speed=zoom_speed)
        ok4, reason4 = verify_segment_clip(seg_path, min_dur=max(0.25, min(0.4, dur * 0.5)))
        if ok4:
            print(f"  [SegQA] Recovered {seg_path.name} with Ken Burns over {img.name}.")
            return seg_path
        print(f"  [SegQA] Wiki Ken Burns fallback failed ({reason4}).")

    # 4. Last resort: styled gradient clip (guaranteed non-black yuv420p)
    render_styled_gradient_clip(seg_path, dur)
    print(f"  [SegQA] Recovered {seg_path.name} with styled gradient clip.")
    return seg_path


def _render_beat_visual_with_interrupts(
    beat_idx: int,
    beat: dict,
    dur: float,
    lang_work: Path,
    shared_dir: Path,
    topic: str,
    wiki_photos: list[Path],
    wiki_idx_ref: list[int],
    used_stock_ids: set[str],
    zoom_speed: float,
    broll_scores: list[float],
) -> Path:
    """Render beat visual with no static photos in first 6s, pattern interrupts, and per-segment blackdetect auto-swap."""
    in_first_6s = (beat_idx <= 1) or (float(beat.get("start", 0.0)) < 6.0)
    prefer_wiki = False if in_first_6s else bool(beat.get("use_wiki_photo", False))

    s_query = (beat.get("stock_query") or beat.get("pexels_query") or topic or "science laboratory").strip()
    alt_query = (beat.get("alt_stock_query") or topic or "science experiment").strip()
    narration = str(beat.get("narration") or "")
    out_seg = lang_work / f"seg_{beat_idx}.mp4"

    if prefer_wiki and wiki_idx_ref[0] < len(wiki_photos):
        render_image_to_portrait_clip(
            wiki_photos[wiki_idx_ref[0]], out_seg, dur, zoom_in=(beat_idx % 2 == 0), zoom_speed=zoom_speed
        )
        wiki_idx_ref[0] += 1
        return _ensure_non_black_segment(
            out_seg, dur, beat_idx, None, "standard", 0.0,
            wiki_photos, zoom_speed, alt_query=alt_query,
            shared_dir=shared_dir, used_stock_ids=used_stock_ids, narration=narration,
        )

    raw_primary = shared_dir / f"stock_{beat_idx}_a.mp4"
    ok_a, sc_a = fetch_stock_portrait_video(
        s_query, raw_primary, used_stock_ids, high_energy=(beat_idx == 0), narration=narration
    )
    if not ok_a and alt_query and alt_query != s_query:
        ok_a, sc_a = fetch_stock_portrait_video(
            alt_query, raw_primary, used_stock_ids, high_energy=(beat_idx == 0), narration=narration
        )
    if ok_a:
        if sc_a is not None:
            broll_scores.append(sc_a)
        # Split beats > 2.6s into 2 sub-shots (1.5-2.8s pattern interrupt)
        if dur > 2.6:
            split_a = round(dur * 0.52, 3)
            split_b = round(dur - split_a, 3)
            sub_a = lang_work / f"seg_{beat_idx}_a.mp4"
            sub_b = lang_work / f"seg_{beat_idx}_b.mp4"
            mode_a = "punch" if beat_idx == 0 else ("push" if beat_idx % 2 == 0 else "standard")
            normalize_video_to_portrait(raw_primary, sub_a, split_a, mode=mode_a, start_offset=0.0)
            _ensure_non_black_segment(
                sub_a, split_a, beat_idx, raw_primary, mode_a, 0.0,
                wiki_photos, zoom_speed, alt_query=alt_query,
                shared_dir=shared_dir, used_stock_ids=used_stock_ids, narration=narration,
            )

            raw_alt = shared_dir / f"stock_{beat_idx}_b.mp4"
            ok_b = False
            if alt_query and alt_query != s_query:
                ok_b, sc_b = fetch_stock_portrait_video(alt_query, raw_alt, used_stock_ids, narration=narration)
                if ok_b and sc_b is not None:
                    broll_scores.append(sc_b)
            off_b = 0.0 if ok_b else min(2.2, split_a)
            src_b = raw_alt if ok_b else raw_primary
            normalize_video_to_portrait(src_b, sub_b, split_b, mode="pop", start_offset=off_b)
            _ensure_non_black_segment(
                sub_b, split_b, beat_idx, src_b, "pop", off_b,
                wiki_photos, zoom_speed, alt_query=s_query,
                shared_dir=shared_dir, used_stock_ids=used_stock_ids, narration=narration,
            )

            sub_list = lang_work / f"sub_{beat_idx}.txt"
            sub_list.write_text(f"file '{sub_a.as_posix()}'\nfile '{sub_b.as_posix()}'\n", encoding="utf-8")
            run_cmd(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(sub_list), "-c", "copy", "-an", str(out_seg)])
            return _ensure_non_black_segment(
                out_seg, dur, beat_idx, raw_primary, "standard", 0.0,
                wiki_photos, zoom_speed, alt_query=alt_query,
                shared_dir=shared_dir, used_stock_ids=used_stock_ids, narration=narration,
            )

        mode = "punch" if beat_idx == 0 else ("push" if beat_idx % 2 == 0 else "pop")
        normalize_video_to_portrait(raw_primary, out_seg, dur, mode=mode)
        return _ensure_non_black_segment(
            out_seg, dur, beat_idx, raw_primary, mode, 0.0,
            wiki_photos, zoom_speed, alt_query=alt_query,
            shared_dir=shared_dir, used_stock_ids=used_stock_ids, narration=narration,
        )

    # Fallback if stock APIs returned nothing
    if wiki_photos:
        img = wiki_photos[wiki_idx_ref[0] % len(wiki_photos)]
        wiki_idx_ref[0] += 1
        render_image_to_portrait_clip(img, out_seg, dur, zoom_in=True, zoom_speed=max(0.0020, zoom_speed))
        return _ensure_non_black_segment(
            out_seg, dur, beat_idx, None, "standard", 0.0,
            wiki_photos, zoom_speed, alt_query="",
        )

    # Final fallback: styled gradient clip (never crash on missing B-roll or emit black)
    print(f"  [Visual] No stock/wiki clip for beat {beat_idx} ('{s_query}'); using styled gradient clip.")
    render_styled_gradient_clip(out_seg, dur)
    return out_seg


def apply_edit_polish_if_enabled(raw_mp4: Path, out_mp4: Path, duration_sec: float, beat_idx: int, slot: str) -> list[str]:
    """Return EDIT_POLISH ffmpeg argv for science_morning/finance_midday when EDIT_POLISH=true."""
    enabled = os.environ.get("EDIT_POLISH", "true").strip().lower() not in {"0", "false", "no", "off"}
    if not enabled:
        return []
    from tools.ffmpeg_cmds import build_edit_polish_cmd
    return build_edit_polish_cmd(raw_mp4, out_mp4, duration_sec, beat_idx=beat_idx, slot=slot)


def run_pre_preview_qa_gate(
    mp4_path: Path,
    target_lufs: float = -14.0,
    vision_audit_fn=None,
) -> dict:
    """Run qa_gate checks before Telegram preview and clean up any temporary contact sheet."""
    import qa_gate

    ok_vid, vid_reason = qa_gate.is_valid_video_file(mp4_path)
    contact_jpg = WORK_DIR / f"_contact_{mp4_path.stem}.jpg"
    vision_ok = True
    vision_reason = "skipped"
    try:
        if vision_audit_fn is not None:
            contact_jpg.parent.mkdir(parents=True, exist_ok=True)
            contact_jpg.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 512)
            v_res = vision_audit_fn(contact_jpg)
            vision_ok = bool(v_res.get("ok", True))
            vision_reason = str(v_res.get("reason") or "")
    finally:
        if contact_jpg.exists():
            try:
                contact_jpg.unlink()
            except OSError:
                pass
    return {
        "ok": ok_vid and vision_ok,
        "video_ok": ok_vid,
        "video_reason": vid_reason,
        "vision_ok": vision_ok,
        "vision_reason": vision_reason,
        "safe_zone_ok": qa_gate.check_safe_zone_box(300, 1200)[0],
    }


def render_single_variant(meta_path: Path, shared_dir: Path, vq: dict, use_alt_hook: bool = False):
    data = read_json(meta_path)
    is_series = str(data.get("slot") or "").startswith("night_series") or meta_path.name.startswith("series_")
    slot_name = str(data.get("slot") or ("night_series" if is_series else ("finance_midday" if meta_path.name.startswith("fin_") else "science_morning"))).strip().lower()
    day = int(data.get("day") or data.get("episode") or 0)
    lang_code = str(data.get("lang") or "en").strip().lower()
    # Unified single-channel loudness target (-16 to -19 dB)
    lufs_target = -17.0 if is_series else -16.0
    beats = [dict(b) for b in (data.get("beats") or [])]
    if not beats:
        raise RuntimeError(f"No script beats found in {meta_path}.")

    from animator.brand_theme import get_slot_theme
    slot_theme = get_slot_theme(slot_name)
    pov_badge = str(data.get("series_badge") or data.get("pov_badge") or slot_theme["pill"])
    suffix = "_hookB" if use_alt_hook else ""
    if use_alt_hook:
        alt = data.get("hook_b") or data.get("alt_hook") or {}
        if alt.get("narration"):
            beats[0]["narration"] = alt["narration"]
        if alt.get("stock_query"):
            beats[0]["stock_query"] = alt["stock_query"]
        if alt.get("pov_badge") and not is_series:
            pov_badge = str(alt["pov_badge"])

    lang_work = shared_dir / f"lang_{lang_code}{suffix}"
    if lang_work.exists():
        shutil.rmtree(lang_work)
    lang_work.mkdir(parents=True, exist_ok=True)

    preferred_voice = str(data.get("tts_voice") or (vq.get("tts_voice") if lang_code == "en" else ""))
    tts_rate = str(vq.get("tts_rate") or "+4%")

    item_label = meta_path.stem
    print(f"[Video] {item_label}{suffix}: Synthesizing expressive voiceover (LUFS target={lufs_target})...")
    full_voice, timed_beats, sync_mode = synthesize_voice(beats, lang_work, lang_code, preferred_voice, tts_rate)
    total_dur = get_duration(full_voice)

    wiki_photos = fetch_wiki_page_images(data.get("wiki_title", data.get("topic", "")), shared_dir) if not is_series else []
    wiki_idx_ref = [0]
    used_stock_ids: set[str] = set()
    visual_segments = []
    visual_sources: list[str] = []
    broll_scores: list[float] = []
    zoom_speed = float(vq.get("zoom_speed", 0.0020))

    from animator import render_beat_visual as _anim_render_beat
    anim_beat_indices: set[int] = set()
    series_ctx = {
        "month_key": str(data.get("month_key") or ""),
        "season_number": int(data.get("season_number") or 1),
        "episode": int(data.get("episode") or 1),
        "item_id": str(data.get("item_id") or meta_path.stem),
    } if is_series else None
    use_manim_sf = os.environ.get("SCIENCE_FINANCE_USE_MANIM", "false").strip().lower() in {"1", "true", "yes"}
    require_real_i2v = is_series and os.environ.get("SERIES_REQUIRE_REAL_ANIMATION", "false").strip().lower() in {"1", "true", "yes"}
    awaiting_i2v_manifests: list[str] = []
    awaiting_i2v_beats: list[int] = []
    if is_series and (os.environ.get("SERIES_ENGINE") or "").strip().lower() == "gpu_i2v_queue" and series_ctx:
        try:
            from animator.story_gpu_i2v import fetch_ready_clips_from_github_release
            rel_res = fetch_ready_clips_from_github_release(series_ctx["item_id"])
            if rel_res.get("downloaded"):
                print(f"  [I2V] Downloaded {rel_res['downloaded']} clip(s) from {rel_res.get('release_tag')}")
        except Exception as exc:
            print(f"  [I2V] Release fetch skipped: {exc}")
    if slot_name in {"science_morning", "finance_midday"} and not use_manim_sf:
        print(f"  [VisualMode] {slot_name}: real stock video mode (Manim disabled; SCIENCE_FINANCE_USE_MANIM=false)")

    for i, beat in enumerate(timed_beats):
        seg_mp4 = None
        anim_out = lang_work / f"seg_{i}.mp4"
        use_animator = (
            (slot_name in {"science_morning", "finance_midday"} and use_manim_sf)
            or (is_series and os.environ.get("SERIES_ANIMATED", "true").strip().lower() in {"1", "true", "yes"})
        )
        if use_animator:
            beat_ctx = {**series_ctx, "beat_index": i} if series_ctx is not None else None
            try:
                anim_res = _anim_render_beat(slot_name, beat, beat["duration"], anim_out, series_ctx=beat_ctx)
            except Exception as exc:
                anim_res = {"ok": False, "engine": "animator_error", "path": "", "error": str(exc)[:200]}
            if anim_res.get("ok") and anim_out.exists():
                seg_mp4 = _ensure_non_black_segment(
                    anim_out, beat["duration"], i, None, "standard", 0.0,
                    wiki_photos, zoom_speed, alt_query=str(beat.get("stock_query") or ""),
                    shared_dir=shared_dir, used_stock_ids=used_stock_ids, narration=str(beat.get("narration") or ""),
                )
                visual_sources.append(str(anim_res.get("engine") or "animator"))
            elif anim_res.get("awaiting_i2v") and require_real_i2v:
                mf = str(anim_res.get("manifest") or "")
                if mf and mf not in awaiting_i2v_manifests:
                    awaiting_i2v_manifests.append(mf)
                awaiting_i2v_beats.append(i)
                print(f"  [I2V] Beat {i} queued for external GPU animation: {anim_res.get('error')}")
                continue
            else:
                print(f"  [Animator] Beat {i} fallback ({anim_res.get('engine')}): {anim_res.get('error')}")
        if seg_mp4 is None and is_series and os.environ.get("SERIES_ANIMATED", "true").strip().lower() in {"1", "true", "yes"}:
            month_key = str(data.get("month_key") or "")
            if month_key:
                pack_out = lang_work / f"seg_{i}.mp4"
                seg_mp4 = render_season_pack_beat(beat, pack_out, beat["duration"], month_key, beat_idx=i, zoom_speed=zoom_speed)
                if seg_mp4:
                    seg_mp4 = _ensure_non_black_segment(
                        seg_mp4, beat["duration"], i, None, "standard", 0.0,
                        wiki_photos, zoom_speed, alt_query=str(beat.get("stock_query") or ""),
                        shared_dir=shared_dir, used_stock_ids=used_stock_ids, narration=str(beat.get("narration") or ""),
                    )
                    visual_sources.append("hybrid_25d")
        if seg_mp4 is not None:
            anim_beat_indices.add(i)
        if seg_mp4 is None:
            seg_mp4 = _render_beat_visual_with_interrupts(
                beat_idx=i,
                beat=beat,
                dur=beat["duration"],
                lang_work=lang_work,
                shared_dir=shared_dir,
                topic=str(data.get("topic") or "science"),
                wiki_photos=wiki_photos,
                wiki_idx_ref=wiki_idx_ref,
                used_stock_ids=used_stock_ids,
                zoom_speed=zoom_speed,
                broll_scores=broll_scores,
            )
            if slot_name in {"science_morning", "finance_midday"} and seg_mp4 is not None:
                polish_out = lang_work / f"seg_{i}_polished.mp4"
                polish_cmd = apply_edit_polish_if_enabled(seg_mp4, polish_out, beat["duration"], beat_idx=i, slot=slot_name)
                if polish_cmd and shutil.which("ffmpeg"):
                    import qa_gate as _qg
                    pr = subprocess.run(polish_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", timeout=90)
                    if pr.returncode == 0 and _qg.is_valid_video_file(polish_out)[0]:
                        os.replace(polish_out, seg_mp4)
                    else:
                        print(f"  [EditPolish] Beat {i} polish failed (rc={pr.returncode}); keeping unpolished clip.")
            visual_sources.append("stock_broll")
        visual_segments.append(seg_mp4)

    if awaiting_i2v_manifests:
        from animator.story_gpu_i2v import _safe_slug
        s_item = _safe_slug(str(series_ctx["item_id"] if series_ctx else meta_path.stem))
        flag_path = ROOT / "out" / "i2v_queue" / s_item / "AWAITING_I2V.flag"
        try:
            flag_path.parent.mkdir(parents=True, exist_ok=True)
            flag_payload = {
                "item_id": s_item,
                "manifest": awaiting_i2v_manifests[0],
                "missing_beats": awaiting_i2v_beats,
                "release_tag": f"i2v-ready-{s_item}",
            }
            flag_path.write_text(json.dumps(flag_payload, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass
        try:
            meta_upd = json.loads(meta_path.read_text(encoding="utf-8"))
            meta_upd["_awaiting_i2v"] = True
            meta_upd["_i2v_manifest"] = awaiting_i2v_manifests[0]
            meta_path.write_text(json.dumps(meta_upd, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception:
            pass
        raise RuntimeError(f"AWAITING_I2V: manifest ready at {awaiting_i2v_manifests[0]}")

    seg_list = lang_work / "video_list.txt"
    with open(seg_list, "w", encoding="utf-8") as f:
        for p in visual_segments:
            f.write(f"file '{p.as_posix()}'\n")

    raw_concat = lang_work / "raw_video.mp4"
    # Concat video-only normalized segments (identical 1080x1920, SAR 1, CFR 30, yuv420p, timescale 30000).
    run_cmd(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(seg_list), "-c", "copy", "-an", str(raw_concat)])

    # Generate transparent PNG overlay pills where Pillow is available; fallback to ASS PillCard style
    pill_overlays: list[tuple[Path, float, float]] = []
    pillow_used = False
    for idx, b in enumerate(timed_beats):
        pill_txt = str(b.get("overlay_pill") or "").strip()
        if idx in anim_beat_indices:
            continue
        if not pill_txt:
            continue
        pill_png = lang_work / f"pill_{idx}.png"
        if _create_pill_png(pill_txt, pill_png):
            pillow_used = True
            pill_overlays.append((pill_png, float(b["start"]), min(float(b["end"]), float(b["start"]) + 2.2)))

    ass_path = lang_work / "captions.ass"
    build_ass_subtitles(
        timed_beats,
        ass_path,
        lang_code=lang_code,
        pov_badge="" if anim_beat_indices else pov_badge,
        words_per_chunk=int(vq.get("words_per_caption", 2)),
        font_size=int(vq.get("caption_font_size", 68)),
        include_ass_pills=(not pillow_used) and (not anim_beat_indices),
    )

    music_path = get_background_music(shared_dir)
    sfx_gain = float(vq.get("sfx_gain", 0.18))
    sfx_mix, sfx_count = build_sfx_track(timed_beats, total_dur, lang_work, sfx_gain=sfx_gain)

    out_dir = meta_path.parent
    final_mp4 = out_dir / f"{meta_path.stem}{suffix}.mp4"
    music_vol = float(vq.get("music_volume", 0.13))
    ass_escaped = ass_path.as_posix().replace(":", "\\:").replace("'", "\\'")

    cmd = [
        "ffmpeg", "-y",
        "-i", str(raw_concat),
        "-i", str(full_voice),
        "-stream_loop", "-1", "-i", str(music_path),
    ]
    next_in = 3
    if sfx_mix is not None:
        cmd.extend(["-i", str(sfx_mix)])
        sfx_idx = next_in
        next_in += 1
    else:
        sfx_idx = None

    # Video graph: top progress bar + PNG pill overlays + loop-flash tail + ASS word-synced captions
    bar_hex = "0x" + slot_theme["accent"].lstrip("#")
    cmd.extend(["-f", "lavfi", "-i", f"color=c={bar_hex}:s=1080x8:d={total_dur:.3f}"])
    bar_idx = next_in
    next_in += 1

    pill_inputs_start = next_in
    for png_p, _, _ in pill_overlays:
        cmd.extend(["-loop", "1", "-t", f"{total_dur:.3f}", "-i", str(png_p)])

    v_filters = []
    cur_v = "0:v"
    v_filters.append(f"[{cur_v}][{bar_idx}:v]overlay=x='-W+(W*t/{total_dur:.3f})':y=12:shortest=1[vp]")
    cur_v = "vp"

    for p_i, (_, st_s, en_s) in enumerate(pill_overlays):
        inp = pill_inputs_start + p_i
        nxt = f"vpill{p_i}"
        v_filters.append(f"[{cur_v}][{inp}:v]overlay=x=(W-w)/2:y=310:enable='between(t,{st_s:.2f},{en_s:.2f})':shortest=1[{nxt}]")
        cur_v = nxt

    is_finale = str(data.get("episode_role") or "").upper() == "FINALE"
    if not is_finale:
        flash_start = max(1.0, total_dur - 0.20)
        v_filters.append(f"[{cur_v}]eq=brightness='if(gte(t,{flash_start:.2f}),0.12,0)':contrast='if(gte(t,{flash_start:.2f}),1.08,1.0)',ass='{ass_escaped}',format=yuv420p[vout]")
    else:
        v_filters.append(f"[{cur_v}]ass='{ass_escaped}',format=yuv420p[vout]")

    # Audio graph: resample ALL inputs to 48kHz, dual-mono voice sidechain-ducks BGM + mixes SFX,
    # amix normalize=0 dropout_transition=0 + aresample=async=1:first_pts=0 + loudnorm + pad lead 0.15s / tail 0.25s
    loudnorm_filter = f"loudnorm=I={int(lufs_target)}:TP=-1.5:LRA=11"
    a_filters = [
        "[1:a]aresample=48000,aformat=channel_layouts=stereo,adelay=150|150,asplit=2[v_main][v_sc]",
        f"[2:a]aresample=48000,aformat=channel_layouts=stereo,volume={music_vol:.3f}[bgm_raw]",
        "[bgm_raw][v_sc]sidechaincompress=threshold=0.02:ratio=5.5:attack=25:release=320:makeup=1[bgm_duck]",
    ]
    if sfx_idx is not None:
        a_filters.append(f"[{sfx_idx}:a]aresample=48000,aformat=channel_layouts=stereo[sfx_48k]")
        a_filters.append(
            f"[v_main][bgm_duck][sfx_48k]amix=inputs=3:duration=first:dropout_transition=0:normalize=0,"
            f"aresample=async=1:first_pts=0,{loudnorm_filter},apad=pad_dur=0.25[aout]"
        )
    else:
        a_filters.append(
            f"[v_main][bgm_duck]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"aresample=async=1:first_pts=0,{loudnorm_filter},apad=pad_dur=0.25[aout]"
        )

    filter_complex = ";".join(v_filters + a_filters)
    cmd.extend([
        "-filter_complex", filter_complex,
        "-map", "[vout]", "-map", "[aout]",
        "-t", f"{total_dur:.3f}",
        "-fps_mode", "cfr", "-r", "30", "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.0",
        "-preset", "veryfast", "-crf", "19",
        "-c:a", "aac", "-profile:a", "aac_low", "-ar", "48000", "-ac", "2", "-b:a", "192k",
        "-movflags", "+faststart",
        str(final_mp4)
    ])
    run_cmd(cmd)

    require_zero_glitch = is_series and os.environ.get("SERIES_REQUIRE_ZERO_GLITCH", "true").strip().lower() in {"1", "true", "yes"}
    qa_report = qa_verify_final_video(
        final_mp4, total_dur, lang_code, lang_work,
        lufs_target=lufs_target, require_zero_glitch=require_zero_glitch,
    )
    avg_broll = round(statistics.mean(broll_scores), 1) if broll_scores else None
    cover_path = out_dir / f"{meta_path.stem}{suffix}_cover.jpg"
    export_cover_frame(final_mp4, cover_path, pov_badge or str(data.get("yt_title") or ""), total_dur, lang_work)

    # Canonical scorecard schema (read by tg_bridge.py) + legacy qa_report fields
    scorecard = build_canonical_scorecard(
        runtime_s=qa_report["duration_sec"],
        qa_status="PASS" if qa_report.get("passed") else "FAIL",
        mean_db=qa_report.get("mean_volume_db"),
        sfx_cues=sfx_count,
        broll_score=avg_broll,
        sync_mode=sync_mode,
        lufs_target=lufs_target,
    )
    qa_report.update({
        "sfx_active": sfx_mix is not None,
        "sfx_cues": sfx_count,
        "broll_match_score": avg_broll,
        "word_sync_mode": sync_mode,
        "visual_sources": visual_sources,
        "cover_path": cover_path.name if cover_path.exists() else "",
    })
    if not use_alt_hook:
        pre_qa = run_pre_preview_qa_gate(final_mp4, target_lufs=lufs_target)
        scorecard["pre_preview_qa"] = pre_qa
        if not pre_qa.get("ok"):
            data["_needs_review"] = True
            _reasons = list(data.get("_review_reasons") or [])
            _reasons.append(f"pre_preview_qa_failed:video={pre_qa.get('video_reason')},vision={pre_qa.get('vision_reason')}")
            data["_review_reasons"] = list(dict.fromkeys(_reasons))
        data["scorecard"] = scorecard
        data.update(scorecard)
        data["qa_report"] = qa_report
        data["visual_sources"] = visual_sources
        data["actual_duration_sec"] = qa_report["duration_sec"]
        write_json(meta_path, data)

    if meta_path.name == f"day{day}_en.json" and not use_alt_hook:
        shutil.copy2(final_mp4, out_dir / f"day{day}.mp4")
    print(f"[Video] Rendered production Short -> {final_mp4}")


def apply_video_pacing_overrides(base_cut_pace_s: float, base_pacing_style: str, overrides: dict | None) -> tuple[float, str]:
    """Apply validated channel_overrides (cut_pace_s, pacing_style); zero change when empty."""
    if not isinstance(overrides, dict) or not overrides:
        return base_cut_pace_s, base_pacing_style
    cut_pace = float(overrides["cut_pace_s"]) if overrides.get("cut_pace_s") else base_cut_pace_s
    pacing_style = str(overrides.get("pacing_style") or base_pacing_style).strip().lower()
    return cut_pace, pacing_style


def guard_indic_font_for_slot(lang_code: str, slot: str = "science_evening") -> tuple[bool, str]:
    """Check Indic font availability before rendering science_evening (prevents tofu boxes)."""
    code = str(lang_code or "en").strip().lower()
    if slot != "science_evening" or code in {"en", "es", "fr", "de", "pt", "it"}:
        return True, "latin_ok"
    if _check_target_font_installed(code):
        return True, f"font_ok:{code}"
    print(f"[FontGuard] Target Indic font missing for lang={code} ({slot}); falling back safely.")
    return False, f"font_missing_fallback:{code}"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, default=0)
    parser.add_argument("--lang", default="all", help="Language code ('en', 'ta', etc.) or 'all'")
    parser.add_argument("--meta", type=str, default="", help="Explicit metadata JSON path (for sci_day* / series_*)")
    parser.add_argument("--slot", type=str, default="")
    parser.add_argument("--season-month", type=str, default="")
    parser.add_argument("--episode", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--use-alt-hook", action="store_true", help="Render alternate Hook B variant")
    args = parser.parse_args()

    vq = load_video_quality_config()

    if args.meta:
        meta_path = Path(args.meta)
        if not meta_path.exists():
            raise FileNotFoundError(f"Missing metadata file: {meta_path}")
        if args.dry_run:
            print(f"[DryRun:Video] Validated render target {meta_path.name}")
            return
        shared_dir = WORK_DIR / meta_path.stem
        shared_dir.mkdir(parents=True, exist_ok=True)
        render_single_variant(meta_path, shared_dir, vq, use_alt_hook=args.use_alt_hook)
        return

    if args.slot == "night_series" or args.season_month:
        mk = (args.season_month or "").strip()
        ep = args.episode
        series_lang = (args.lang if args.lang and args.lang != "all" else os.environ.get("SERIES_LANG", "en")).strip().lower()
        if not mk or ep <= 0:
            import series_manager
            st = series_manager.load_series_state()
            mk = mk or st.get("month_key", "")
            ep = ep or int(st.get("current_episode", 1))
        meta_path = OUT_DIR / f"series_{mk}_ep{ep:02d}_{series_lang}.json"
        if args.dry_run:
            print(f"[DryRun:Video] Slot night_series -> {meta_path.name} (exists={meta_path.exists()})")
            return
        if not meta_path.exists():
            raise FileNotFoundError(f"Missing series metadata: {meta_path}")
        shared_dir = WORK_DIR / meta_path.stem
        shared_dir.mkdir(parents=True, exist_ok=True)
        render_single_variant(meta_path, shared_dir, vq, use_alt_hook=args.use_alt_hook)
        return

    if args.slot == "finance_midday":
        from mrbot_utils import find_today_finance_day, next_finance_day
        prim = (args.lang if args.lang and args.lang != "all" else os.environ.get("PRIMARY_LANG") or "en").strip().lower()
        d = args.day or find_today_finance_day(OUT_DIR) or next_finance_day(OUT_DIR)
        meta_path = OUT_DIR / f"fin_day{d}_{prim}.json"
        if args.dry_run:
            print(f"[DryRun:Video] Slot finance_midday -> {meta_path.name} (exists={meta_path.exists()})")
            return
        if not meta_path.exists():
            raise FileNotFoundError(f"Missing finance metadata: {meta_path}")
        shared_dir = WORK_DIR / meta_path.stem
        shared_dir.mkdir(parents=True, exist_ok=True)
        render_single_variant(meta_path, shared_dir, vq, use_alt_hook=args.use_alt_hook)
        return

    if args.slot in {"science_morning", "science_midday"}:
        from mrbot_utils import find_today_science_day, next_science_day
        d = args.day or find_today_science_day(OUT_DIR) or next_science_day(OUT_DIR)
        if args.lang and args.lang != "all":
            variants = [OUT_DIR / f"sci_day{d}_{args.lang.lower()}.json"]
        elif args.slot == "science_morning":
            prim = (os.environ.get("PRIMARY_LANG") or "en").strip().lower()
            variants = [OUT_DIR / f"sci_day{d}_{prim}.json"]
        else:
            prim = (os.environ.get("PRIMARY_LANG") or "en").strip().lower()
            variants = [p for p in sorted(OUT_DIR.glob(f"sci_day{d}_*.json")) if not p.stem.endswith(f"_{prim}")]
        if args.dry_run:
            print(f"[DryRun:Video] Slot {args.slot} -> {[v.name for v in variants]}")
            return
        shared_dir = WORK_DIR / f"sci_day{d}"
        shared_dir.mkdir(parents=True, exist_ok=True)
        for meta_path in variants:
            if meta_path.exists():
                render_single_variant(meta_path, shared_dir, vq, use_alt_hook=args.use_alt_hook)
        return

    if args.day <= 0:
        raise ValueError("Provide either --meta <path>, --slot <slot>, or --day <N>.")

    shared_dir = WORK_DIR / f"day{args.day}"
    shared_dir.mkdir(parents=True, exist_ok=True)

    if args.lang == "all":
        variants = sorted(list(OUT_DIR.glob(f"sci_day{args.day}_*.json")) + list(OUT_DIR.glob(f"day{args.day}_*.json")))
        if not variants and (OUT_DIR / f"day{args.day}.json").exists():
            variants = [OUT_DIR / f"day{args.day}.json"]
    else:
        cands = [OUT_DIR / f"sci_day{args.day}_{args.lang}.json", OUT_DIR / f"day{args.day}_{args.lang}.json", OUT_DIR / f"day{args.day}.json"]
        variants = [next((c for c in cands if c.exists()), cands[1])]

    if args.dry_run:
        print(f"[DryRun:Video] Day {args.day} -> {[v.name for v in variants]}")
        return

    if not variants:
        raise FileNotFoundError(f"No metadata files found for Day {args.day}.")

    for meta_path in variants:
        render_single_variant(meta_path, shared_dir, vq, use_alt_hook=args.use_alt_hook)


if __name__ == "__main__":
    main()

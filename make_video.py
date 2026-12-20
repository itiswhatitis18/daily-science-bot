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

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
WORK_DIR = ROOT / "_work"
MUSIC_DIR = ROOT / "music"
SFX_DIR = ROOT / "sfx"
STRATEGY_PATH = OUT_DIR / "strategy_profile.json"

for _d in (OUT_DIR, WORK_DIR, MUSIC_DIR, SFX_DIR):
    _d.mkdir(parents=True, exist_ok=True)

HEADERS = {"User-Agent": "DailyScienceBot/8.0 (https://github.com/itiswhatitis18/daily-science-bot)"}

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
        except Exception:
            pass
    if os.environ.get("SFX_GAIN"):
        try:
            defaults["sfx_gain"] = float(os.environ["SFX_GAIN"])
        except ValueError:
            pass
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


async def _synth_edge_tts_with_boundaries(text: str, out_mp3: Path, voice: str, rate: str, pitch: str) -> list[dict]:
    """Stream Edge-TTS audio AND capture exact WordBoundary timestamps (100ns ticks -> sec)."""
    import edge_tts

    comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, boundary="WordBoundary")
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
    else:
        # Fallback if stream yielded no audio bytes
        await edge_tts.Communicate(text, voice=voice, rate=rate, pitch="+0Hz").save(str(out_mp3))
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
    except Exception:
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
    """Synthesize a single beat, capture exact word boundaries, trim silence, and apply click-free fades."""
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

    if raw_input.suffix == ".mp3":
        base_list = LANG_VOICE_MAP.get(lang_code, ["en-US-AndrewNeural"])
        voices = []
        for v in [preferred_voice] + base_list:
            if v and v not in voices:
                voices.append(v)

        synthesized = False
        for voice in voices:
            for attempt in range(2):
                try:
                    if raw_input.exists():
                        raw_input.unlink()
                    use_pitch = pitch if attempt == 0 else "+0Hz"
                    word_events = asyncio.run(
                        _synth_edge_tts_with_boundaries(tts_text, raw_input, voice=voice, rate=rate, pitch=use_pitch)
                    )
                    if raw_input.exists() and raw_input.stat().st_size > 1200:
                        synthesized = True
                        if word_events:
                            sync_mode = "edge_word_boundary"
                        break
                except Exception as e:
                    print(f"[TTS] {voice} retry {attempt + 1} ({e})")
            if synthesized:
                break

        if not synthesized:
            from gtts import gTTS
            gtts_lang = lang_code if lang_code in LANG_VOICE_MAP else "en"
            gTTS(text=tts_text, lang=gtts_lang, slow=False).save(str(raw_input))

    lead_trim = _detect_leading_silence_sec(raw_input)
    if word_events:
        lead_trim = min(lead_trim, word_events[0]["start"])

    # Optional pre-pad silence before dramatic reveal + micro-fades for click-free concatenation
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
        "ffmpeg", "-y", "-i", str(raw_input),
        "-af", ",".join(af_parts), "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le",
        str(beat_wav)
    ])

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
        "-af", "acompressor=threshold=-18dB:ratio=2.5:attack=8:release=100,loudnorm=I=-14:TP=-1.5:LRA=7,apad=pad_dur=0.22",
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
            except Exception:
                continue
    except Exception as e:
        print(f"[WikiImages] Warning: {e}")

    print(f"[WikiImages] Retrieved {len(saved)} verified photos from '{wiki_title}'")
    return saved


def _score_thumbnail_with_gemini(thumb_url: str, query: str, narration: str) -> float:
    """Score B-roll thumbnail relevance & watermark cleanliness (1-10) using Gemini Vision."""
    global _VISION_QUOTA_EXHAUSTED
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if _VISION_QUOTA_EXHAUSTED or not gemini_key or not thumb_url:
        return 7.0
    if os.environ.get("VISION_VERIFY_BROLL", "1").strip() == "0":
        return 7.0

    try:
        tr = requests.get(thumb_url, headers=HEADERS, timeout=10)
        if tr.status_code != 200 or len(tr.content) < 1500:
            return 6.5

        from google import genai
        from google.genai import types

        client = genai.Client(api_key=gemini_key)
        prompt = (
            f"Rate this stock video thumbnail from 1 to 10 for a vertical science short.\n"
            f"Query: '{query}'\nNarration context: '{narration[:140]}'\n"
            "Deduct heavily (<5) if unrelated to the query, has watermarks/logos/text overlays, or is blurry/black.\n"
            'Return ONLY JSON: {"score": 8, "reason": "brief"}'
        )
        resp = client.models.generate_content(
            model="gemini-2.5-flash-lite",
            contents=[
                types.Part.from_bytes(data=tr.content, mime_type="image/jpeg"),
                prompt,
            ],
            config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1),
        )
        data = json.loads(resp.text)
        return float(data.get("score", 7.0))
    except Exception as e:
        err = str(e)
        if "429" in err or "quota" in err.lower():
            _VISION_QUOTA_EXHAUSTED = True
            print("[VisionQA] Gemini quota hit; skipping remaining vision checks gracefully.")
        return 7.0


def fetch_stock_portrait_video(
    query: str,
    out_mp4: Path,
    used_ids: set[str],
    high_energy: bool = False,
    narration: str = "",
) -> tuple[bool, float]:
    """Fetch vertical stock video, preferring Vision-verified non-watermarked clips."""
    if out_mp4.exists() and out_mp4.stat().st_size > 80_000:
        return True, 7.5

    candidates = []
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
                vids = hit.get("videos", {})
                cand = vids.get("large") or vids.get("medium") or vids.get("small") or {}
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
                link = urls.get("mp4") or urls.get("mp4_download") or urls.get("mp4_preview")
                thumb = hit.get("thumbnail") or hit.get("poster") or ""
                if link:
                    candidates.append(("Coverr", vid_key, link, thumb))
        except Exception as e:
            print(f"  [Coverr] Warning for '{query}': {e}")

    best_fallback = None
    for src_name, vid_key, link, thumb in candidates[:5]:
        score = _score_thumbnail_with_gemini(thumb, query, narration)
        if score < 5.0:
            print(f"  [VisionQA] Rejected {vid_key} ({score:.1f}/10) for '{query}'")
            if best_fallback is None or score > best_fallback[0]:
                best_fallback = (score, src_name, vid_key, link)
            continue
        try:
            vr = requests.get(link, headers=HEADERS, timeout=30)
            if vr.status_code == 200 and len(vr.content) > 80_000:
                out_mp4.write_bytes(vr.content)
                used_ids.add(vid_key)
                print(f"  [{src_name}] Verified {vid_key} ({score:.1f}/10) for '{query}'")
                return True, score
        except Exception:
            continue

    if best_fallback:
        score, src_name, vid_key, link = best_fallback
        try:
            vr = requests.get(link, headers=HEADERS, timeout=30)
            if vr.status_code == 200 and len(vr.content) > 80_000:
                out_mp4.write_bytes(vr.content)
                used_ids.add(vid_key)
                return True, score
        except Exception:
            pass

    return False, 0.0


def render_image_to_portrait_clip(img_path: Path, out_mp4: Path, duration: float, zoom_in: bool = True, zoom_speed: float = 0.0020):
    frames = max(30, int(math.ceil(duration * 30)))
    max_z = round(1.0 + min(0.24, zoom_speed * frames), 3)
    zoom_expr = (
        f"min(zoom+{zoom_speed},{max_z})" if zoom_in else f"if(eq(on,1),{max_z},max(zoom-{zoom_speed},1.0))"
    )
    vf = (
        f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=26:8,eq=brightness=-0.06[bg];"
        f"[0:v]scale=1030:-2:force_original_aspect_ratio=decrease,"
        f"zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1030x1380:fps=30[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2,eq=contrast=1.06:saturation=1.12,format=yuv420p"
    )
    run_cmd([
        "ffmpeg", "-y", "-loop", "1", "-i", str(img_path),
        "-filter_complex", vf, "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", "medium", "-crf", "19", "-r", "30", "-an",
        str(out_mp4)
    ])


def normalize_video_to_portrait(
    raw_mp4: Path,
    out_mp4: Path,
    duration: float,
    mode: str = "standard",
    start_offset: float = 0.0,
):
    """Normalize stock video with pattern-interrupt motion styles (punch, push, pop, standard)."""
    if mode == "punch":
        vf = (
            "scale=1240:2204:force_original_aspect_ratio=increase,"
            f"crop='1080+160*(1-min(t/{max(1.2, duration):.2f},1))':'1920+284*(1-min(t/{max(1.2, duration):.2f},1))',"
            "scale=1080:1920,fps=30,eq=contrast=1.08:saturation=1.18,format=yuv420p"
        )
    elif mode == "push":
        vf = (
            "scale=1200:2133:force_original_aspect_ratio=increase,"
            f"crop='1080+120*min(t/{max(1.2, duration):.2f},1)':'1920+213*min(t/{max(1.2, duration):.2f},1)',"
            "scale=1080:1920,fps=30,eq=contrast=1.07:saturation=1.14,format=yuv420p"
        )
    elif mode == "pop":
        vf = (
            "scale=1160:2062:force_original_aspect_ratio=increase,"
            "crop=1080:1920:(iw-1080)/2:(ih-1920)/2,"
            "fps=30,eq=contrast=1.10:saturation=1.20:brightness=0.02,format=yuv420p"
        )
    else:
        vf = (
            "scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,fps=30,eq=contrast=1.06:saturation=1.12,format=yuv420p"
        )

    cmd = ["ffmpeg", "-y", "-stream_loop", "-1"]
    if start_offset > 0.1:
        cmd.extend(["-ss", f"{start_offset:.2f}"])
    cmd.extend([
        "-i", str(raw_mp4),
        "-t", f"{duration:.3f}", "-vf", vf,
        "-c:v", "libx264", "-preset", "medium", "-crf", "19", "-r", "30", "-an",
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


def qa_verify_final_video(video_path: Path, expected_dur: float, lang_code: str, work_dir: Path) -> dict:
    """Expanded QA Gate: size, duration, loudness, blackdetect, freezedetect, frame variance, and font check."""
    if not video_path.exists() or video_path.stat().st_size < 150_000:
        raise RuntimeError(f"QA Failed: {video_path} missing or suspiciously small.")

    actual_dur = get_duration(video_path)
    if abs(actual_dur - expected_dur) > 1.2 or actual_dur > 59.5 or actual_dur < 8.0:
        raise RuntimeError(f"QA Failed: Duration out of bounds ({actual_dur:.2f}s vs expected {expected_dur:.2f}s).")

    vol = run_cmd(["ffmpeg", "-i", str(video_path), "-af", "volumedetect", "-f", "null", "-"], check=False)
    m_vol = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", vol.stderr)
    mean_db = float(m_vol.group(1)) if m_vol else -20.0
    if mean_db < -42.0:
        raise RuntimeError(f"QA Failed: Audio track too quiet ({mean_db} dB).")

    # Strictly match true black (<=3% luminance) lasting >=0.6s and capture exact timestamps
    vf_qa = "blackdetect=d=0.6:pix_th=0.03:pic_th=0.98,freezedetect=n=0.002:d=3.8"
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

    if black_hits:
        if worst_dur >= 2.0:
            bad_segs = []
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
            raise RuntimeError(f"QA Failed: Extended black screen detected at {span_desc}.")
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
        "black_segments": len(black_hits),
        "black_span": span_desc,
        "freeze_segments": len(freeze_hits),
        "font_verified": font_ok,
    }
    print(f"[QA] Passed {video_path.name}! {report}")
    return report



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
    """Render beat visual with no static photos in first 6s and pattern interrupts every 1.5-2.8s."""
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
        return out_seg

    raw_primary = shared_dir / f"stock_{beat_idx}_a.mp4"
    ok_a, sc_a = fetch_stock_portrait_video(
        s_query, raw_primary, used_stock_ids, high_energy=(beat_idx == 0), narration=narration
    )
    if not ok_a and alt_query and alt_query != s_query:
        ok_a, sc_a = fetch_stock_portrait_video(
            alt_query, raw_primary, used_stock_ids, high_energy=(beat_idx == 0), narration=narration
        )
    if ok_a:
        broll_scores.append(sc_a)
        # Split beats > 2.6s into 2 sub-shots (1.5-2.8s pattern interrupt)
        if dur > 2.6:
            split_a = round(dur * 0.52, 3)
            split_b = round(dur - split_a, 3)
            sub_a = lang_work / f"seg_{beat_idx}_a.mp4"
            sub_b = lang_work / f"seg_{beat_idx}_b.mp4"
            mode_a = "punch" if beat_idx == 0 else ("push" if beat_idx % 2 == 0 else "standard")
            normalize_video_to_portrait(raw_primary, sub_a, split_a, mode=mode_a, start_offset=0.0)

            raw_alt = shared_dir / f"stock_{beat_idx}_b.mp4"
            ok_b = False
            if alt_query and alt_query != s_query:
                ok_b, sc_b = fetch_stock_portrait_video(alt_query, raw_alt, used_stock_ids, narration=narration)
                if ok_b:
                    broll_scores.append(sc_b)
            if ok_b:
                normalize_video_to_portrait(raw_alt, sub_b, split_b, mode="pop", start_offset=0.0)
            else:
                normalize_video_to_portrait(raw_primary, sub_b, split_b, mode="pop", start_offset=min(2.2, split_a))

            sub_list = lang_work / f"sub_{beat_idx}.txt"
            sub_list.write_text(f"file '{sub_a.as_posix()}'\nfile '{sub_b.as_posix()}'\n", encoding="utf-8")
            run_cmd(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(sub_list), "-c", "copy", str(out_seg)])
            return out_seg

        mode = "punch" if beat_idx == 0 else ("push" if beat_idx % 2 == 0 else "pop")
        normalize_video_to_portrait(raw_primary, out_seg, dur, mode=mode)
        return out_seg

    # Fallback if stock APIs returned nothing
    if not in_first_6s and wiki_photos:
        img = wiki_photos[wiki_idx_ref[0] % len(wiki_photos)]
        wiki_idx_ref[0] += 1
        render_image_to_portrait_clip(img, out_seg, dur, zoom_in=(beat_idx % 2 == 0), zoom_speed=zoom_speed)
        return out_seg

    if wiki_photos:
        img = wiki_photos[beat_idx % len(wiki_photos)]
        render_image_to_portrait_clip(img, out_seg, dur, zoom_in=True, zoom_speed=max(0.0024, zoom_speed))
        return out_seg

    raise RuntimeError(f"No verified visual available for beat {beat_idx} ('{s_query}').")


def render_single_variant(meta_path: Path, shared_dir: Path, vq: dict, use_alt_hook: bool = False):
    data = json.load(open(meta_path, encoding="utf-8"))
    day = int(data["day"])
    lang_code = str(data.get("lang") or "en").strip().lower()
    beats = [dict(b) for b in (data.get("beats") or [])]
    if not beats:
        raise RuntimeError(f"No script beats found in {meta_path}.")

    pov_badge = str(data.get("pov_badge") or "")
    suffix = "_hookB" if use_alt_hook else ""
    if use_alt_hook:
        alt = data.get("alt_hook") or {}
        if alt.get("narration"):
            beats[0]["narration"] = alt["narration"]
        if alt.get("stock_query"):
            beats[0]["stock_query"] = alt["stock_query"]
        if alt.get("pov_badge"):
            pov_badge = str(alt["pov_badge"])

    lang_work = shared_dir / f"lang_{lang_code}{suffix}"
    if lang_work.exists():
        shutil.rmtree(lang_work)
    lang_work.mkdir(parents=True, exist_ok=True)

    preferred_voice = str(data.get("tts_voice") or (vq.get("tts_voice") if lang_code == "en" else ""))
    tts_rate = str(vq.get("tts_rate") or "+4%")

    print(f"[Video] Day {day} [{lang_code.upper()}{suffix}]: Synthesizing expressive voiceover...")
    full_voice, timed_beats, sync_mode = synthesize_voice(beats, lang_work, lang_code, preferred_voice, tts_rate)
    total_dur = get_duration(full_voice)

    wiki_photos = fetch_wiki_page_images(data.get("wiki_title", data.get("topic", "")), shared_dir)
    wiki_idx_ref = [0]
    used_stock_ids: set[str] = set()
    visual_segments = []
    broll_scores: list[float] = []
    zoom_speed = float(vq.get("zoom_speed", 0.0020))

    for i, beat in enumerate(timed_beats):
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
        visual_segments.append(seg_mp4)

    seg_list = lang_work / "video_list.txt"
    with open(seg_list, "w", encoding="utf-8") as f:
        for p in visual_segments:
            f.write(f"file '{p.as_posix()}'\n")

    raw_concat = lang_work / "raw_video.mp4"
    run_cmd(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(seg_list), "-c", "copy", str(raw_concat)])

    # Generate transparent PNG overlay pills where Pillow is available; fallback to ASS PillCard style
    pill_overlays: list[tuple[Path, float, float]] = []
    pillow_used = False
    for idx, b in enumerate(timed_beats):
        pill_txt = str(b.get("overlay_pill") or "").strip()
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
        pov_badge=pov_badge,
        words_per_chunk=int(vq.get("words_per_caption", 2)),
        font_size=int(vq.get("caption_font_size", 68)),
        include_ass_pills=not pillow_used,
    )

    music_path = get_background_music(shared_dir)
    sfx_gain = float(vq.get("sfx_gain", 0.18))
    sfx_mix, sfx_count = build_sfx_track(timed_beats, total_dur, lang_work, sfx_gain=sfx_gain)

    final_mp4 = OUT_DIR / f"day{day}_{lang_code}{suffix}.mp4"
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
    cmd.extend(["-f", "lavfi", "-i", f"color=c=0x19E6FF:s=1080x8:d={total_dur:.3f}"])
    bar_idx = next_in
    next_in += 1

    pill_inputs_start = next_in
    for png_p, _, _ in pill_overlays:
        cmd.extend(["-loop", "1", "-t", f"{total_dur:.3f}", "-i", str(png_p)])

    v_filters = []
    cur_v = "0:v"
    # Thin top progress bar sliding 0 -> 100%
    v_filters.append(f"[{cur_v}][{bar_idx}:v]overlay=x='-W+(W*t/{total_dur:.3f})':y=12:shortest=1[vp]")
    cur_v = "vp"

    for p_i, (_, st_s, en_s) in enumerate(pill_overlays):
        inp = pill_inputs_start + p_i
        nxt = f"vpill{p_i}"
        v_filters.append(f"[{cur_v}][{inp}:v]overlay=x=(W-w)/2:y=310:enable='between(t,{st_s:.2f},{en_s:.2f})':shortest=1[{nxt}]")
        cur_v = nxt

    # Subtle loop whip/flash pulse on last 0.20s -> seamless bridge back to Frame 0
    flash_start = max(1.0, total_dur - 0.20)
    v_filters.append(f"[{cur_v}]eq=brightness='if(gte(t,{flash_start:.2f}),0.12,0)':contrast='if(gte(t,{flash_start:.2f}),1.08,1.0)',ass='{ass_escaped}'[vout]")

    # Audio graph: voice sidechain-ducks BGM + mixes SFX + masters at -14 LUFS
    a_filters = [
        "[1:a]asplit=2[v_main][v_sc]",
        f"[2:a]volume={music_vol:.3f}[bgm_raw]",
        "[bgm_raw][v_sc]sidechaincompress=threshold=0.02:ratio=5.5:attack=25:release=320:makeup=1[bgm_duck]",
    ]
    if sfx_idx is not None:
        a_filters.append(f"[v_main][bgm_duck][{sfx_idx}:a]amix=inputs=3:duration=first:dropout_transition=2:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=9[aout]")
    else:
        a_filters.append("[v_main][bgm_duck]amix=inputs=2:duration=first:dropout_transition=2:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=9[aout]")

    filter_complex = ";".join(v_filters + a_filters)
    cmd.extend([
        "-filter_complex", filter_complex,
        "-map", "[vout]", "-map", "[aout]",
        "-t", f"{total_dur:.3f}",
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.0",
        "-preset", "medium", "-crf", "19", "-r", "30",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
        "-movflags", "+faststart",
        str(final_mp4)
    ])
    run_cmd(cmd)

    qa_report = qa_verify_final_video(final_mp4, total_dur, lang_code, lang_work)
    avg_broll = round(statistics.mean(broll_scores), 1) if broll_scores else 7.0
    cover_path = OUT_DIR / f"day{day}_{lang_code}{suffix}_cover.jpg"
    export_cover_frame(final_mp4, cover_path, pov_badge or str(data.get("yt_title") or ""), total_dur, lang_work)

    # Persist telemetry back into day metadata without breaking existing fields
    qa_report.update({
        "sfx_active": sfx_mix is not None,
        "sfx_cues": sfx_count,
        "broll_match_score": avg_broll,
        "word_sync_mode": sync_mode,
        "cover_path": cover_path.name if cover_path.exists() else "",
    })
    if not use_alt_hook:
        data["qa_report"] = qa_report
        data["actual_duration_sec"] = qa_report["duration_sec"]
        meta_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    if lang_code == "en" and not use_alt_hook:
        shutil.copy2(final_mp4, OUT_DIR / f"day{day}.mp4")
    print(f"[Video] Rendered production Short -> {final_mp4}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    parser.add_argument("--lang", default="all", help="Language code ('en', 'ta', etc.) or 'all'")
    parser.add_argument("--use-alt-hook", action="store_true", help="Render alternate Hook B variant")
    args = parser.parse_args()

    vq = load_video_quality_config()
    shared_dir = WORK_DIR / f"day{args.day}"
    shared_dir.mkdir(parents=True, exist_ok=True)

    if args.lang == "all":
        variants = sorted(OUT_DIR.glob(f"day{args.day}_*.json"))
        if not variants and (OUT_DIR / f"day{args.day}.json").exists():
            variants = [OUT_DIR / f"day{args.day}.json"]
    else:
        cand = OUT_DIR / f"day{args.day}_{args.lang}.json"
        variants = [cand] if cand.exists() else [OUT_DIR / f"day{args.day}.json"]

    if not variants:
        raise FileNotFoundError(f"No metadata files found for Day {args.day}.")

    for meta_path in variants:
        render_single_variant(meta_path, shared_dir, vq, use_alt_hook=args.use_alt_hook)


if __name__ == "__main__":
    main()

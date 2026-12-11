import argparse
import asyncio
import json
import math
import os
import random
import re
import shutil
import subprocess
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
WORK_DIR = ROOT / "_work"
MUSIC_DIR = ROOT / "music"
STRATEGY_PATH = OUT_DIR / "strategy_profile.json"
OUT_DIR.mkdir(parents=True, exist_ok=True)
WORK_DIR.mkdir(parents=True, exist_ok=True)
MUSIC_DIR.mkdir(parents=True, exist_ok=True)

HEADERS = {"User-Agent": "DailyScienceBot/6.0 (https://github.com/itiswhatitis18/daily-science-bot)"}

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
    "es": ["es-ES-AlvaroNeural", "es-MX-JorgeNeural"],
    "pt": ["pt-BR-AntonioNeural", "pt-BR-FranciscaNeural"],
    "fr": ["fr-FR-HenriNeural", "fr-FR-DeniseNeural"],
    "de": ["de-DE-ConradNeural", "de-DE-KatjaNeural"],
    "ar": ["ar-EG-ShakirNeural", "ar-AE-FatimaNeural"],
}


def load_video_quality_config() -> dict:
    defaults = {
        "tts_voice": "en-US-AndrewNeural",
        "tts_rate": "+3%",
        "music_volume": 0.14,
        "words_per_caption": 2,
        "caption_font_size": 66,
        "zoom_speed": 0.0016,
        "prefer_stock_video_ratio": 0.75,
    }
    if STRATEGY_PATH.exists():
        try:
            st = json.load(open(STRATEGY_PATH, encoding="utf-8"))
            vq = st.get("video_quality_upgrades") or {}
            defaults.update({k: v for k, v in vq.items() if v is not None})
        except Exception:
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


async def _synth_edge_tts_single(text: str, out_mp3: Path, voice: str, rate: str):
    import edge_tts
    comm = edge_tts.Communicate(text, voice=voice, rate=rate, pitch="+0Hz")
    await comm.save(str(out_mp3))


def _try_edge_full(full_text: str, out_mp3: Path, lang_code: str, preferred_voice: str, rate: str) -> bool:
    base_list = LANG_VOICE_MAP.get(lang_code, ["en-US-AndrewNeural"])
    voices = []
    for v in [preferred_voice] + base_list:
        if v and v not in voices:
            voices.append(v)

    for voice in voices:
        try:
            asyncio.run(_synth_edge_tts_single(full_text, out_mp3, voice=voice, rate=rate))
            if out_mp3.exists() and out_mp3.stat().st_size > 3000:
                print(f"[TTS] Synthesized ({lang_code}) narration with {voice} (rate={rate})")
                return True
        except Exception as e:
            print(f"[TTS] {voice} unavailable ({e}), trying next...")
    return False


def synthesize_voice(beats: list[dict], work_dir: Path, lang_code: str, preferred_voice: str, rate: str) -> tuple[Path, list[dict]]:
    cleaned_beats = []
    for b in beats:
        t = re.sub(r"\s+", " ", b.get("narration", "")).strip()
        if t:
            if t[-1] not in ".!?।。！？":
                t += "."
            cleaned_beats.append({**b, "narration": t})
    if not cleaned_beats:
        raise RuntimeError("No narration text found in beats.")

    full_text = "  ".join(b["narration"] for b in cleaned_beats)
    full_mp3 = work_dir / f"full_voice_{lang_code}.mp3"

    if not _try_edge_full(full_text, full_mp3, lang_code, preferred_voice, rate):
        from gtts import gTTS
        gtts_lang = lang_code if lang_code in LANG_VOICE_MAP else "en"
        gTTS(text=full_text, lang=gtts_lang, slow=False).save(str(full_mp3))
        print(f"[TTS] Synthesized ({lang_code}) narration with gTTS")

    full_voice = work_dir / f"full_voice_{lang_code}.wav"
    run_cmd([
        "ffmpeg", "-y", "-i", str(full_mp3),
        "-af", "acompressor=threshold=-20dB:ratio=3:attack=10:release=120,apad=pad_dur=0.35",
        "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le",
        str(full_voice)
    ])
    total_dur = get_duration(full_voice)
    if total_dur < 2.0:
        raise RuntimeError(f"Synthesized voice too short ({total_dur:.2f}s).")

    weights = [max(4, len(b["narration"])) for b in cleaned_beats]
    total_w = sum(weights)
    cursor = 0.0
    timed_beats = []
    for i, (b, w) in enumerate(zip(cleaned_beats, weights)):
        dur = (total_dur * w) / total_w
        if i == len(cleaned_beats) - 1:
            dur = max(0.5, total_dur - cursor)
        timed_beats.append({
            **b,
            "start": cursor,
            "end": cursor + dur,
            "duration": dur,
        })
        cursor += dur

    return full_voice, timed_beats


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
                    "-t", "120", "-ar", "44100", "-ac", "2", str(cached)
                ])
                if cached.exists() and cached.stat().st_size > 30_000:
                    return cached
        except Exception as e:
            print(f"[Music] Fallback download warning: {e}")

    run_cmd([
        "ffmpeg", "-y", "-f", "lavfi",
        "-i", "anoisesrc=color=pink:amplitude=0.012:d=90",
        "-af", "lowpass=f=300", "-ar", "44100", "-ac", "2", str(cached)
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
            params={
                "action": "query",
                "titles": wiki_title,
                "prop": "images",
                "imlimit": 25,
                "format": "json",
            },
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


def fetch_stock_portrait_video(query: str, out_mp4: Path, used_ids: set[str]) -> bool:
    if out_mp4.exists() and out_mp4.stat().st_size > 80_000:
        return True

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
                    "per_page": 12,
                    "safesearch": "true",
                },
                timeout=15,
            )
            r.raise_for_status()
            for hit in r.json().get("hits", []):
                vid_key = f"px_{hit.get('id')}"
                if vid_key in used_ids:
                    continue
                vids = hit.get("videos", {})
                cand = vids.get("large") or vids.get("medium") or vids.get("small") or {}
                link = cand.get("url")
                if not link:
                    continue
                vr = requests.get(link, headers=HEADERS, timeout=30)
                if vr.status_code == 200 and len(vr.content) > 80_000:
                    out_mp4.write_bytes(vr.content)
                    used_ids.add(vid_key)
                    print(f"  [Pixabay] Downloaded HD vertical clip {vid_key} for '{query}'")
                    return True
        except Exception as e:
            print(f"  [Pixabay] Warning for '{query}': {e}")

    coverr_key = os.environ.get("COVERR_API_KEY", "").strip()
    if coverr_key:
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
                if not link:
                    continue
                vr = requests.get(link, headers=HEADERS, timeout=30)
                if vr.status_code == 200 and len(vr.content) > 80_000:
                    out_mp4.write_bytes(vr.content)
                    used_ids.add(vid_key)
                    print(f"  [Coverr] Downloaded clip {vid_key} for '{query}'")
                    return True
        except Exception as e:
            print(f"  [Coverr] Warning for '{query}': {e}")

    return False


def render_image_to_portrait_clip(img_path: Path, out_mp4: Path, duration: float, zoom_in: bool = True, zoom_speed: float = 0.0016):
    frames = max(30, int(math.ceil(duration * 30)))
    max_z = round(1.0 + min(0.22, zoom_speed * frames), 3)
    zoom_expr = (
        f"min(zoom+{zoom_speed},{max_z})" if zoom_in else f"if(eq(on,1),{max_z},max(zoom-{zoom_speed},1.0))"
    )
    vf = (
        f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=26:8,eq=brightness=-0.06[bg];"
        f"[0:v]scale=1030:-2:force_original_aspect_ratio=decrease,"
        f"zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1030x1380:fps=30[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2,eq=contrast=1.04:saturation=1.08,format=yuv420p"
    )
    run_cmd([
        "ffmpeg", "-y", "-loop", "1", "-i", str(img_path),
        "-filter_complex", vf, "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", "medium", "-crf", "19", "-r", "30", "-an",
        str(out_mp4)
    ])


def normalize_video_to_portrait(raw_mp4: Path, out_mp4: Path, duration: float):
    vf = (
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,fps=30,eq=contrast=1.04:saturation=1.08,format=yuv420p"
    )
    run_cmd([
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(raw_mp4),
        "-t", f"{duration:.3f}", "-vf", vf,
        "-c:v", "libx264", "-preset", "medium", "-crf", "19", "-r", "30", "-an",
        str(out_mp4)
    ])


def build_ass_subtitles(timed_beats: list[dict], ass_path: Path, lang_code: str, words_per_chunk: int = 2, font_size: int = 66):
    font_name = "Noto Sans CJK JP" if lang_code in {"ja", "ko", "zh"} else "Noto Sans"
    effective_size = max(54, font_size - 6) if lang_code != "en" else font_size

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_name},{effective_size},&H00FFFFFF,&H0000FFFF,&H00000000,&H90000000,-1,0,0,0,100,100,0,0,1,4.5,2,2,70,70,430,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def fmt_ts(sec: float) -> str:
        h = int(sec // 3600)
        m = int((sec % 3600) // 60)
        s = sec % 60
        return f"{h}:{m:02d}:{s:05.2f}"

    lines = [header]
    step_words = max(2, min(3, int(words_per_chunk)))
    for beat in timed_beats:
        raw_line = re.sub(r"\s+", " ", beat["narration"]).strip()
        if not raw_line:
            continue
        if lang_code == "ja" and " " not in raw_line:
            chunks = [raw_line[i:i + 10] for i in range(0, len(raw_line), 10)]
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
            parts = safe_txt.split(" ")
            if len(parts) > 1:
                styled = " ".join(parts[:-1]) + r" {\c&H0019E6FF&}" + parts[-1] + r"{\c&H00FFFFFF&}"
            else:
                styled = r"{\c&H0019E6FF&}" + safe_txt + r"{\c&H00FFFFFF&}"
            lines.append(f"Dialogue: 0,{fmt_ts(c_start)},{fmt_ts(c_end)},Default,,0,0,0,,{styled}\n")

    ass_path.write_text("".join(lines), encoding="utf-8")


def qa_verify_final_video(video_path: Path, expected_dur: float):
    if not video_path.exists() or video_path.stat().st_size < 150_000:
        raise RuntimeError(f"QA Failed: {video_path} missing or suspiciously small.")

    actual_dur = get_duration(video_path)
    if abs(actual_dur - expected_dur) > 1.2:
        raise RuntimeError(f"QA Failed: Duration mismatch ({actual_dur:.2f}s vs expected {expected_dur:.2f}s).")

    vol = run_cmd([
        "ffmpeg", "-i", str(video_path), "-af", "volumedetect", "-f", "null", "-"
    ], check=False)
    m = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", vol.stderr)
    if m and float(m.group(1)) < -42.0:
        raise RuntimeError(f"QA Failed: Audio track too quiet ({m.group(1)} dB).")
    print(f"[QA] Passed {video_path.name}! Duration={actual_dur:.2f}s, MeanVolume={m.group(1) if m else 'OK'} dB")


def render_single_variant(meta_path: Path, shared_dir: Path, vq: dict):
    data = json.load(open(meta_path, encoding="utf-8"))
    day = int(data["day"])
    lang_code = str(data.get("lang") or "en").strip().lower()
    beats = data.get("beats", [])
    if not beats:
        raise RuntimeError(f"No script beats found in {meta_path}.")

    lang_work = shared_dir / f"lang_{lang_code}"
    if lang_work.exists():
        shutil.rmtree(lang_work)
    lang_work.mkdir(parents=True, exist_ok=True)

    preferred_voice = str(data.get("tts_voice") or (vq.get("tts_voice") if lang_code == "en" else ""))
    tts_rate = str(vq.get("tts_rate") or "+3%")

    print(f"[Video] Day {day} [{lang_code.upper()}]: Synthesizing voiceover...")
    full_voice, timed_beats = synthesize_voice(beats, lang_work, lang_code, preferred_voice, tts_rate)
    total_dur = get_duration(full_voice)

    wiki_photos = fetch_wiki_page_images(data.get("wiki_title", data.get("topic", "")), shared_dir)
    wiki_idx = 0
    used_stock_ids: set[str] = set()
    visual_segments = []
    zoom_speed = float(vq.get("zoom_speed", 0.0016))

    for i, beat in enumerate(timed_beats):
        seg_mp4 = lang_work / f"seg_{i}.mp4"
        dur = beat["duration"]
        prefer_wiki = bool(beat.get("use_wiki_photo", False))
        s_query = (
            beat.get("stock_query")
            or beat.get("pexels_query")
            or data.get("topic")
            or "science laboratory"
        ).strip()

        rendered = False
        if prefer_wiki and wiki_idx < len(wiki_photos):
            render_image_to_portrait_clip(
                wiki_photos[wiki_idx], seg_mp4, dur, zoom_in=(i % 2 == 0), zoom_speed=zoom_speed
            )
            wiki_idx += 1
            rendered = True
        else:
            raw_vid = shared_dir / f"stock_{i}.mp4"
            if fetch_stock_portrait_video(s_query, raw_vid, used_stock_ids):
                normalize_video_to_portrait(raw_vid, seg_mp4, dur)
                rendered = True
            elif wiki_idx < len(wiki_photos):
                render_image_to_portrait_clip(
                    wiki_photos[wiki_idx], seg_mp4, dur, zoom_in=(i % 2 == 0), zoom_speed=zoom_speed
                )
                wiki_idx += 1
                rendered = True
            elif wiki_photos:
                render_image_to_portrait_clip(
                    wiki_photos[i % len(wiki_photos)], seg_mp4, dur, zoom_in=(i % 2 == 0), zoom_speed=zoom_speed
                )
                rendered = True

        if not rendered:
            raise RuntimeError(f"No verified visual available for beat {i} ('{s_query}').")
        visual_segments.append(seg_mp4)

    seg_list = lang_work / "video_list.txt"
    with open(seg_list, "w", encoding="utf-8") as f:
        for p in visual_segments:
            f.write(f"file '{p.as_posix()}'\n")

    raw_concat = lang_work / "raw_video.mp4"
    run_cmd([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", str(seg_list), "-c", "copy", str(raw_concat)
    ])

    ass_path = lang_work / "captions.ass"
    build_ass_subtitles(
        timed_beats,
        ass_path,
        lang_code=lang_code,
        words_per_chunk=int(vq.get("words_per_caption", 2)),
        font_size=int(vq.get("caption_font_size", 66)),
    )

    music_path = get_background_music(shared_dir)
    final_mp4 = OUT_DIR / f"day{day}_{lang_code}.mp4"
    music_vol = float(vq.get("music_volume", 0.14))

    ass_escaped = ass_path.as_posix().replace(":", "\\:")
    filter_complex = (
        f"[0:v]ass='{ass_escaped}'[vout];"
        f"[2:a]volume={music_vol}[bgm];"
        f"[1:a][bgm]amix=inputs=2:duration=first:dropout_transition=2:normalize=0,"
        f"loudnorm=I=-14:TP=-1.5:LRA=11[aout]"
    )

    run_cmd([
        "ffmpeg", "-y",
        "-i", str(raw_concat),
        "-i", str(full_voice),
        "-stream_loop", "-1", "-i", str(music_path),
        "-filter_complex", filter_complex,
        "-map", "[vout]", "-map", "[aout]",
        "-t", f"{total_dur:.3f}",
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.0",
        "-preset", "medium", "-crf", "19", "-r", "30",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
        "-movflags", "+faststart",
        str(final_mp4)
    ])

    qa_verify_final_video(final_mp4, total_dur)
    if lang_code == "en":
        shutil.copy2(final_mp4, OUT_DIR / f"day{day}.mp4")
    print(f"[Video] Rendered production Short -> {final_mp4}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    parser.add_argument("--lang", default="all", help="Language code ('en', 'ta', etc.) or 'all'")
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
        render_single_variant(meta_path, shared_dir, vq)


if __name__ == "__main__":
    main()

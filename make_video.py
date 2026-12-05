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
OUT_DIR.mkdir(parents=True, exist_ok=True)
WORK_DIR.mkdir(parents=True, exist_ok=True)
MUSIC_DIR.mkdir(parents=True, exist_ok=True)

HEADERS = {"User-Agent": "DailyScienceBot/2.2 (https://github.com/itiswhatitis18/daily-science-bot)"}
DEFAULT_MUSIC_VOLUME = 0.24

BAD_IMAGE_TERMS = (
    ".svg", ".gif", "icon", "logo", "flag", "map", "chart", "diagram",
    "commons-logo", "wikidata", "wikisource", "ambox", "edit-clear",
    "padlock", "question_book", "symbol", "signature", "coat_of_arms"
)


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


async def _synth_edge_tts(text: str, out_mp3: Path, voice: str = "en-US-AndrewNeural"):
    import edge_tts
    comm = edge_tts.Communicate(text, voice=voice, rate="+4%")
    await comm.save(str(out_mp3))


def synthesize_voice(beats: list[dict], work_dir: Path) -> tuple[Path, list[dict]]:
    """Synthesize each beat cleanly and concatenate with tiny natural pauses so caption timing is exact."""
    beat_clips = []
    timed_beats = []
    cursor = 0.0
    pause_sec = 0.14

    silence_wav = work_dir / "pause.wav"
    run_cmd([
        "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
        "-t", str(pause_sec), str(silence_wav)
    ])

    for i, beat in enumerate(beats):
        text = re.sub(r"\s+", " ", beat.get("narration", "")).strip()
        if not text:
            continue
        raw_mp3 = work_dir / f"voice_{i}.mp3"
        norm_wav = work_dir / f"voice_{i}.wav"

        try:
            asyncio.run(_synth_edge_tts(text, raw_mp3))
            if not raw_mp3.exists() or raw_mp3.stat().st_size < 1000:
                raise RuntimeError("Empty edge-tts output")
        except Exception as e:
            print(f"[TTS] Falling back to gTTS for beat {i}: {e}")
            from gtts import gTTS
            gTTS(text=text, lang="en").save(str(raw_mp3))

        run_cmd([
            "ffmpeg", "-y", "-i", str(raw_mp3),
            "-ar", "44100", "-ac", "2", "-af", "silenceremove=1:0:-50dB",
            str(norm_wav)
        ])
        dur = get_duration(norm_wav)
        if dur < 0.4:
            raise RuntimeError(f"Beat {i} voiceover too short ({dur:.2f}s)")

        beat_clips.append(norm_wav)
        timed_beats.append({
            **beat,
            "start": cursor,
            "end": cursor + dur + (pause_sec if i < len(beats) - 1 else 0.0),
            "duration": dur + (pause_sec if i < len(beats) - 1 else 0.0),
        })
        cursor += dur
        if i < len(beats) - 1:
            beat_clips.append(silence_wav)
            cursor += pause_sec

    concat_list = work_dir / "voice_list.txt"
    with open(concat_list, "w", encoding="utf-8") as f:
        for p in beat_clips:
            f.write(f"file '{p.as_posix()}'\n")

    full_voice = work_dir / "full_voice.wav"
    run_cmd([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", str(concat_list), "-c:a", "pcm_s16le", str(full_voice)
    ])
    return full_voice, timed_beats


def get_background_music(work_dir: Path) -> Path:
    """Use local repo music/*.mp3 if available; otherwise fetch a verified CC0 instrumental track."""
    local_tracks = sorted(
        list(MUSIC_DIR.glob("*.mp3")) + list(MUSIC_DIR.glob("*.wav")) + list(MUSIC_DIR.glob("*.m4a"))
    )
    if local_tracks:
        chosen = random.choice(local_tracks)
        print(f"[Music] Using repository track: {chosen.name}")
        return chosen

    cached = work_dir / "bg_ambient.mp3"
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
                raw_ogg = work_dir / "bg_raw.ogg"
                raw_ogg.write_bytes(r.content)
                run_cmd([
                    "ffmpeg", "-y", "-ss", "3", "-i", str(raw_ogg),
                    "-t", "90", "-ar", "44100", "-ac", "2", str(cached)
                ])
                if cached.exists() and cached.stat().st_size > 30_000:
                    print("[Music] Downloaded fallback CC0 instrumental track")
                    return cached
        except Exception as e:
            print(f"[Music] Fallback download warning: {e}")

    run_cmd([
        "ffmpeg", "-y", "-f", "lavfi",
        "-i", "anoisesrc=color=pink:amplitude=0.015:d=60",
        "-af", "lowpass=f=320", "-ar", "44100", "-ac", "2", str(cached)
    ])
    return cached


def fetch_wiki_page_images(wiki_title: str, work_dir: Path) -> list[Path]:
    """Fetch high-resolution photos directly from the matched Wikipedia page's own media list."""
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
                    out_p = work_dir / f"wiki_photo_{idx}.jpg"
                    out_p.write_bytes(img_resp.content)
                    saved.append(out_p)
            except Exception:
                continue
    except Exception as e:
        print(f"[WikiImages] Warning: {e}")

    print(f"[WikiImages] Retrieved {len(saved)} verified photos from '{wiki_title}'")
    return saved


def fetch_stock_portrait_video(query: str, out_mp4: Path, used_ids: set[str]) -> bool:
    """Fetch vertical HD stock video from Pixabay first, then Coverr as fallback."""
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
                    "per_page": 10,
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
                cand = vids.get("medium") or vids.get("large") or vids.get("small") or {}
                link = cand.get("url")
                if not link:
                    continue
                vr = requests.get(link, headers=HEADERS, timeout=30)
                if vr.status_code == 200 and len(vr.content) > 80_000:
                    out_mp4.write_bytes(vr.content)
                    used_ids.add(vid_key)
                    print(f"  [Pixabay] Downloaded vertical clip {vid_key} for '{query}'")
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


def render_image_to_portrait_clip(img_path: Path, out_mp4: Path, duration: float, zoom_in: bool = True):
    """Render static Wikipedia photo into 1080x1920 30fps vertical clip with blurred backdrop + Ken Burns motion."""
    frames = max(30, int(math.ceil(duration * 30)))
    zoom_expr = (
        "min(zoom+0.0012,1.14)" if zoom_in else "if(eq(on,1),1.14,max(zoom-0.0012,1.0))"
    )
    vf = (
        f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=24:6[bg];"
        f"[0:v]scale=1020:-2:force_original_aspect_ratio=decrease,"
        f"zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1020x1360:fps=30[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p"
    )
    run_cmd([
        "ffmpeg", "-y", "-loop", "1", "-i", str(img_path),
        "-filter_complex", vf, "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-r", "30", "-an",
        str(out_mp4)
    ])


def normalize_video_to_portrait(raw_mp4: Path, out_mp4: Path, duration: float):
    """Trim/loop stock video clip to exact beat duration at 1080x1920 30fps."""
    vf = (
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,fps=30,format=yuv420p"
    )
    run_cmd([
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(raw_mp4),
        "-t", f"{duration:.3f}", "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-an",
        str(out_mp4)
    ])


def build_ass_subtitles(timed_beats: list[dict], ass_path: Path):
    """Create high-contrast word-grouped ASS captions in the safe center-lower Shorts zone."""
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,DejaVu Sans,64,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,2,2,70,70,430,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def fmt_ts(sec: float) -> str:
        h = int(sec // 3600)
        m = int((sec % 3600) // 60)
        s = sec % 60
        return f"{h}:{m:02d}:{s:05.2f}"

    lines = [header]
    for beat in timed_beats:
        words = re.sub(r"\s+", " ", beat["narration"]).strip().split(" ")
        if not words:
            continue
        chunks = [" ".join(words[i:i + 3]) for i in range(0, len(words), 3)]
        b_start = beat["start"]
        b_dur = max(0.3, beat["end"] - beat["start"])
        step = b_dur / len(chunks)
        for idx, chunk in enumerate(chunks):
            c_start = b_start + idx * step
            c_end = b_start + (idx + 1) * step
            safe_txt = chunk.replace("{", "").replace("}", "").upper()
            parts = safe_txt.split(" ")
            if len(parts) > 1:
                styled = " ".join(parts[:-1]) + r" {\c&H0019E6FF&}" + parts[-1] + r"{\c&H00FFFFFF&}"
            else:
                styled = r"{\c&H0019E6FF&}" + safe_txt + r"{\c&H00FFFFFF&}"
            lines.append(f"Dialogue: 0,{fmt_ts(c_start)},{fmt_ts(c_end)},Default,,0,0,0,,{styled}\n")

    ass_path.write_text("".join(lines), encoding="utf-8")


def qa_verify_final_video(video_path: Path, expected_dur: float):
    """Automated QA gate: fail build if video is missing, truncated, or silent."""
    if not video_path.exists() or video_path.stat().st_size < 150_000:
        raise RuntimeError("QA Failed: Final MP4 missing or suspiciously small.")

    actual_dur = get_duration(video_path)
    if abs(actual_dur - expected_dur) > 1.2:
        raise RuntimeError(f"QA Failed: Duration mismatch ({actual_dur:.2f}s vs expected {expected_dur:.2f}s).")

    vol = run_cmd([
        "ffmpeg", "-i", str(video_path), "-af", "volumedetect", "-f", "null", "-"
    ], check=False)
    m = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", vol.stderr)
    if m and float(m.group(1)) < -42.0:
        raise RuntimeError(f"QA Failed: Audio track too quiet ({m.group(1)} dB).")
    print(f"[QA] Passed! Duration={actual_dur:.2f}s, MeanVolume={m.group(1) if m else 'OK'} dB")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=int, required=True)
    args = parser.parse_args()

    meta_path = OUT_DIR / f"day{args.day}.json"
    if not meta_path.exists():
        raise FileNotFoundError(f"Missing {meta_path}. Run make_script.py first.")

    data = json.load(open(meta_path, encoding="utf-8"))
    beats = data.get("beats", [])
    if not beats:
        raise RuntimeError("No script beats found in metadata.")

    day_work = WORK_DIR / f"day{args.day}"
    if day_work.exists():
        shutil.rmtree(day_work)
    day_work.mkdir(parents=True, exist_ok=True)

    print(f"[Video] Day {args.day}: Synthesizing uninterrupted voiceover...")
    full_voice, timed_beats = synthesize_voice(beats, day_work)
    total_dur = get_duration(full_voice)

    wiki_photos = fetch_wiki_page_images(data.get("wiki_title", data.get("topic", "")), day_work)
    wiki_idx = 0
    used_stock_ids: set[str] = set()
    visual_segments = []

    for i, beat in enumerate(timed_beats):
        seg_mp4 = day_work / f"seg_{i}.mp4"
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
            render_image_to_portrait_clip(wiki_photos[wiki_idx], seg_mp4, dur, zoom_in=(i % 2 == 0))
            wiki_idx += 1
            rendered = True
        else:
            raw_vid = day_work / f"stock_{i}.mp4"
            if fetch_stock_portrait_video(s_query, raw_vid, used_stock_ids):
                normalize_video_to_portrait(raw_vid, seg_mp4, dur)
                rendered = True
            elif wiki_idx < len(wiki_photos):
                render_image_to_portrait_clip(wiki_photos[wiki_idx], seg_mp4, dur, zoom_in=(i % 2 == 0))
                wiki_idx += 1
                rendered = True
            elif wiki_photos:
                render_image_to_portrait_clip(wiki_photos[i % len(wiki_photos)], seg_mp4, dur, zoom_in=(i % 2 == 0))
                rendered = True

        if not rendered:
            raise RuntimeError(f"No verified visual available for beat {i} ('{s_query}').")
        visual_segments.append(seg_mp4)

    seg_list = day_work / "video_list.txt"
    with open(seg_list, "w", encoding="utf-8") as f:
        for p in visual_segments:
            f.write(f"file '{p.as_posix()}'\n")

    raw_concat = day_work / "raw_video.mp4"
    run_cmd([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", str(seg_list), "-c", "copy", str(raw_concat)
    ])

    ass_path = day_work / "captions.ass"
    build_ass_subtitles(timed_beats, ass_path)

    music_path = get_background_music(day_work)
    final_mp4 = OUT_DIR / f"day{args.day}.mp4"

    ass_escaped = ass_path.as_posix().replace(":", "\\:")
    filter_complex = (
        f"[0:v]ass='{ass_escaped}'[vout];"
        f"[2:a]volume={DEFAULT_MUSIC_VOLUME}[bgm];"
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
        "-c:v", "libx264", "-preset", "medium", "-crf", "20",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(final_mp4)
    ])

    qa_verify_final_video(final_mp4, total_dur)
    print(f"[Video] Rendered production Short -> {final_mp4}")


if __name__ == "__main__":
    main()

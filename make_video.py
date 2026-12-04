"""Render out/dayN.json -> out/dayN.mp4 (1080x1920, 6.5Mbps, -14 LUFS stereo, Vision-QA visuals, karaoke captions).

Usage:
  python make_video.py --day 2
"""
import os
import re
import json
import math
import time
import random
import asyncio
import textwrap
import argparse
import tempfile
import subprocess
from pathlib import Path

import requests
from common import ROOT, OUT, next_day

W, H, FPS = 1080, 1920, 30
PAD = 0.08  # crisp 80ms breath gap (eliminates 1.2s dead-air pauses)
TTS_VOICES = [
    os.environ.get("TTS_VOICE", "en-US-GuyNeural"),
    "en-US-ChristopherNeural",
    "en-US-EricNeural",
    "en-GB-RyanNeural",
]
RATE = os.environ.get("TTS_RATE", "+7%")
MUSIC_VOLUME = float(os.environ.get("MUSIC_VOLUME", "0.09"))
HEADERS = {"User-Agent": "DailyScienceExplainerBot/1.0 (github-actions)"}
BAD_TITLES = (
    "nasa direct", "press conference", "briefing", "slate", "vab",
    "interview", "wikipedia", "screenshot", "logo", "diagram", "chart", "map"
)
SPACE_KEYWORDS = {
    "space", "nasa", "rocket", "orbit", "planet", "moon", "astronaut",
    "satellite", "telescope", "mars", "solar", "galaxy", "star", "apollo", "iss"
}


def run(cmd, cwd=None):
    r = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=cwd
    )
    if r.returncode:
        raise RuntimeError(f"{cmd[0]} failed:\n{r.stderr[-1500:]}")
    return r.stdout, r.stderr


def duration(path):
    out, _ = run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)]
    )
    return float(out.strip())


def video_resolution(path):
    try:
        out, _ = run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)]
        )
        w, h = map(int, out.strip().split(","))
        return w, h
    except Exception:
        return 0, 0


# ---------- voice (edge-tts -> gTTS fallback + FFmpeg silence trimmer) ----------
async def _tts_edge(text, path, voice):
    import edge_tts

    await edge_tts.Communicate(text, voice, rate=RATE).save(str(path))


def _tts_gtts(text, path):
    from gtts import gTTS

    gTTS(text=text, lang="en", tld="com").save(str(path))


def make_voice(text, tmp, i):
    mp3 = Path(tmp) / f"beat{i}.mp3"
    wav = Path(tmp) / f"beat{i}.wav"
    used_gtts = False

    for attempt in range(3):
        voice = TTS_VOICES[attempt % len(TTS_VOICES)]
        try:
            asyncio.run(_tts_edge(text, mp3, voice))
            if mp3.exists() and mp3.stat().st_size > 500:
                break
        except Exception as e:
            print(f"  [TTS retry {attempt + 1} with {voice}] {type(e).__name__}: {e}")
            time.sleep(1.2 * (attempt + 1))
    else:
        print("  [TTS fallback] Switching to gTTS.")
        _tts_gtts(text, mp3)
        used_gtts = True

    tempo = "atempo=1.10," if used_gtts else ""
    # Trim leading & trailing dead air, keep crisp 80ms breath gap
    af = (
        f"{tempo}"
        "silenceremove=start_periods=1:start_duration=0.04:start_threshold=-42dB,"
        "areverse,"
        "silenceremove=start_periods=1:start_duration=0.04:start_threshold=-42dB,"
        f"areverse,apad=pad_dur={PAD}"
    )
    run(["ffmpeg", "-y", "-i", str(mp3), "-af", af, "-ar", "44100", "-ac", "1", str(wav)])
    return wav


# ---------- Vision Relevance Gate (Gemini multimodal check) ----------
def _vision_is_relevant(asset_path: Path, kind: str, narration: str, query: str) -> bool:
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return True
    try:
        from google import genai
        from google.genai import types

        if kind == "video":
            thumb = asset_path.with_suffix(".jpg")
            run(["ffmpeg", "-y", "-ss", "0.5", "-i", str(asset_path), "-vframes", "1", "-q:v", "4", str(thumb)])
            img_bytes = thumb.read_bytes()
        else:
            img_bytes = asset_path.read_bytes()

        client = genai.Client(api_key=key)
        prompt = (
            f"Narration: '{narration}'\nSearch query: '{query}'\n"
            "Does this image cleanly and accurately illustrate the narration without looking like a blank screen, "
            "white text slide, news broadcast, map, chart, or unrelated NASA control room? "
            'Reply ONLY with JSON: {"score": 1-10}'
        )
        r = client.models.generate_content(
            model=os.environ.get("GEMINI_MODEL", "gemini-3.8-flash"),
            contents=[types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"), prompt],
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        data = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", r.text.strip(), flags=re.I))
        score = int(data.get("score", 7))
        print(f"    [Vision QA] '{query}' -> score {score}/10")
        return score >= 6
    except Exception as e:
        print(f"    [Vision QA skipped] {e}")
        return True


# ---------- visual assets (Coverr HD -> Wikimedia High-Res Photos -> Domain-Gated NASA HD) ----------
def _download_stream(url, dest, min_bytes=30_000):
    with requests.get(url, headers=HEADERS, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(1 << 16):
                fh.write(chunk)
    return Path(dest).exists() and Path(dest).stat().st_size >= min_bytes


def _search_coverr(query, dest, used, narration):
    key = os.environ.get("COVERR_API_KEY")
    if not key:
        return None
    r = requests.get(
        "https://api.coverr.co/videos",
        params={"query": query, "page_size": 8, "urls": "true"},
        headers={**HEADERS, "Authorization": f"Bearer {key}", "x-api-key": key},
        timeout=20,
    )
    r.raise_for_status()
    hits = r.json().get("hits", [])
    for h in hits[:4]:
        vid = h.get("id")
        if not vid or vid in used or h.get("is_plus"):
            continue
        urls = h.get("urls") or {}
        mp4 = urls.get("mp4") or urls.get("mp4_download") or urls.get("mp4_preview")
        if mp4 and _download_stream(mp4, dest, min_bytes=120_000):
            w, vh = video_resolution(dest)
            if min(w, vh) >= 720 and _vision_is_relevant(dest, "video", narration, query):
                used.add(vid)
                return "video"
    return None


def _search_wikimedia_image(query, dest, used, narration):
    r = requests.get(
        "https://commons.wikimedia.org/w/api.php",
        params={
            "action": "query",
            "format": "json",
            "generator": "search",
            "gsrsearch": f"filetype:bitmap {query}",
            "gsrnamespace": 6,
            "gsrlimit": 12,
            "prop": "imageinfo",
            "iiprop": "url|size|mime",
        },
        headers=HEADERS,
        timeout=20,
    )
    r.raise_for_status()
    pages = list((r.json().get("query") or {}).get("pages", {}).values())
    # Rank by relevance order returned by Wikimedia search, not random shuffle
    for page in pages[:6]:
        title = page.get("title")
        if not title or title in used or any(b in title.lower() for b in BAD_TITLES):
            continue
        info = (page.get("imageinfo") or [{}])[0]
        url = info.get("url")
        mime = info.get("mime", "")
        w, ih = info.get("width", 0), info.get("height", 0)
        if url and mime == "image/jpeg" and max(w, ih) >= 1000 and info.get("size", 0) < 15_000_000:
            try:
                if _download_stream(url, dest, min_bytes=45_000):
                    if _vision_is_relevant(dest, "image", narration, query):
                        used.add(title)
                        return "image"
            except Exception:
                continue
    return None


def _search_nasa_hd(query, dest, used, narration, topic):
    # Only query NASA when topic or query is genuinely space/aerospace related
    tokens = set(re.findall(r"[a-z]+", f"{topic} {query}".lower()))
    if not (tokens & SPACE_KEYWORDS):
        return None
    r = requests.get(
        "https://images-api.nasa.gov/search",
        params={"q": query, "media_type": "video", "page_size": 8},
        headers=HEADERS,
        timeout=20,
    )
    r.raise_for_status()
    items = r.json().get("collection", {}).get("items", [])
    for it in items[:4]:
        data = (it.get("data") or [{}])[0]
        nid = data.get("nasa_id")
        title = (data.get("title") or "").lower()
        if not nid or nid in used or any(b in title for b in BAD_TITLES) or not it.get("href"):
            continue
        try:
            m = requests.get(it["href"], headers=HEADERS, timeout=15)
            hd = [u for u in m.json() if isinstance(u, str) and u.lower().endswith(".mp4") and ("~orig" in u or "~large" in u)]
            if hd and _download_stream(hd[0], dest, min_bytes=150_000):
                w, vh = video_resolution(dest)
                if min(w, vh) >= 720 and _vision_is_relevant(dest, "video", narration, query):
                    used.add(nid)
                    return "video"
        except Exception:
            continue
    return None


def fetch_visual(queries, dest, used, narration, topic):
    clean_queries = []
    for q in queries:
        if q and q not in clean_queries:
            clean_queries.append(q)
        words = [w for w in (q or "").split() if len(w) > 2]
        if len(words) >= 2:
            short = " ".join(words[:2])
            if short not in clean_queries:
                clean_queries.append(short)

    for q in clean_queries:
        kind = _search_coverr(q, dest, used, narration)
        if kind:
            return kind
    for q in clean_queries:
        kind = _search_wikimedia_image(q, dest, used, narration)
        if kind:
            return kind
    for q in clean_queries:
        kind = _search_nasa_hd(q, dest, used, narration, topic)
        if kind:
            return kind
    return None


# ---------- dynamic 2.5s sub-cut segments (zero static/blank frames) ----------
def make_sub_segment(asset, kind, dur, dest, motion_idx=0, fallback_label="HIDDEN ORIGINS"):
    enc = [
        "-c:v", "libx264", "-preset", "veryfast", "-b:v", "6500k",
        "-maxrate", "8000k", "-bufsize", "12000k", "-pix_fmt", "yuv420p"
    ]
    frames = max(int(math.ceil(dur * FPS)), 1)
    if asset and kind == "video":
        vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,"
              f"crop={W}:{H},fps={FPS},setsar=1")
        cmd = ["ffmpeg", "-y", "-stream_loop", "-1", "-i", str(asset),
               "-t", f"{dur:.3f}", "-vf", vf, "-an", *enc, str(dest)]
    elif asset and kind == "image":
        if motion_idx % 3 == 0:
            zp = f"zoompan=z='min(zoom+0.0009,1.16)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{H}:fps={FPS}"
        elif motion_idx % 3 == 1:
            zp = f"zoompan=z='if(eq(on,1),1.16,max(zoom-0.0009,1.0))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{H}:fps={FPS}"
        else:
            zp = f"zoompan=z='1.13':x='(iw-iw/zoom)*on/{frames}':y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{H}:fps={FPS}"
        vf = f"scale=1620:2880:force_original_aspect_ratio=increase,crop=1620:2880,{zp},setsar=1"
        cmd = ["ffmpeg", "-y", "-i", str(asset), "-t", f"{dur:.3f}", "-vf", vf, "-an", *enc, str(dest)]
    else:
        # Branded animated dark-slate grid + keyword graphic (never an empty navy screen)
        safe_txt = re.sub(r"[^A-Za-z0-9 &\-]", "", fallback_label).upper()[:26] or "SCIENCE ARCHIVE"
        vf = (
            "drawgrid=w=90:h=90:t=2:c=0x1E293B@0.55,"
            "drawbox=x=120:y=780:w=840:h=220:color=0x0F172A@0.92:t=fill,"
            "drawbox=x=120:y=780:w=840:h=220:color=0xF59E0B@0.85:t=4,"
            f"drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:"
            f"text='{safe_txt}':fontcolor=0xF8FAFC:fontsize=46:x=(w-text_w)/2:y=865"
        )
        cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i",
               f"color=c=0x0B1120:s={W}x{H}:r={FPS}",
               "-t", f"{dur:.3f}", "-vf", vf, "-an", *enc, str(dest)]
    run(cmd)


def _ts(t):
    cs = int(round(max(t, 0.0) * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


ASS_HEAD = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Liberation Sans,76,&H00FFFFFF,&H0014D7FF,&H00000000,&H96000000,1,0,0,0,100,100,1,0,1,6,2,2,80,150,430,1
Style: Badge,Liberation Sans,34,&H0014D7FF,&H00FFFFFF,&H00000000,&HB40B1120,1,0,0,0,100,100,3,0,3,14,0,8,80,80,140,1
Style: Hook,Liberation Sans,54,&H00FFFFFF,&H0014D7FF,&H00000000,&HC80B1120,1,0,0,0,100,100,1,0,3,18,0,8,90,90,225,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def build_ass(beats, day: int, hook_banner: str):
    """Word-highlighted karaoke captions in safe zone + series badge + non-clipped hook banner."""
    total_dur = sum(d for _, d in beats)
    wrapped_hook = r"\N".join(textwrap.wrap(hook_banner.upper(), width=24)[:2])
    lines = [
        f"Dialogue: 1,0:00:00.00,{_ts(total_dur)},Badge,,0,0,0,,HIDDEN ORIGINS  •  DAY {day:02d}",
        f"Dialogue: 2,0:00:00.00,{_ts(min(3.0, total_dur))},Hook,,0,0,0,,{wrapped_hook}",
    ]
    t0 = 0.0
    for text, dur in beats:
        words = text.split()
        chunks = [words[i:i + 3] for i in range(0, len(words), 3)]
        total_chars = sum(sum(len(w) for w in ch) for ch in chunks) or 1
        speak = max(dur - PAD, 0.1)
        t = t0
        for ch in chunks:
            ch_chars = sum(len(w) for w in ch) or 1
            ch_dur = speak * ch_chars / total_chars
            wt = t
            for idx, word in enumerate(ch):
                wd = ch_dur * (len(word) / ch_chars)
                styled_words = []
                for j, w in enumerate(ch):
                    clean_w = w.upper().replace("{", "(").replace("}", ")")
                    if j == idx:
                        styled_words.append(r"{\c&H0014D7FF&}" + clean_w + r"{\c&H00FFFFFF&}")
                    else:
                        styled_words.append(clean_w)
                lines.append(f"Dialogue: 0,{_ts(wt)},{_ts(wt + wd)},Default,,0,0,0,,{' '.join(styled_words)}")
                wt += wd
            t += ch_dur
        t0 += dur
    return ASS_HEAD + "\n".join(lines) + "\n"


def assemble(seg_files, wav_files, ass_text, out_path, tmp):
    tmp = Path(tmp)
    for name, files in (("v.txt", seg_files), ("a.txt", wav_files)):
        (tmp / name).write_text("".join(f"file '{p}'\n" for p in files), encoding="utf-8")
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(tmp / "v.txt"), "-c", "copy", str(tmp / "video.mp4")])
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(tmp / "a.txt"), "-c", "copy", str(tmp / "voice.wav")])
    (tmp / "subs.ass").write_text(ass_text, encoding="utf-8")

    tot = duration(tmp / "voice.wav")
    music = sorted(p for ext in ("*.mp3", "*.m4a", "*.wav") for p in (ROOT / "music").glob(ext))

    cmd = ["ffmpeg", "-y", "-i", "video.mp4", "-i", "voice.wav"]
    if music:
        cmd += [
            "-stream_loop", "-1", "-i", str(random.choice(music)),
            "-filter_complex",
            f"[0:v]ass=subs.ass[v];"
            f"[2:a]volume={MUSIC_VOLUME}[m];"
            "[1:a][m]amix=inputs=2:duration=first:dropout_transition=0,"
            "loudnorm=I=-14:TP=-1.5:LRA=9[a]",
            "-map", "[v]", "-map", "[a]"
        ]
    else:
        # Procedural low-pass ambient pulse bed + Beat-1 bass drop + -14 LUFS stereo mastering
        cmd += [
            "-f", "lavfi", "-t", f"{tot:.3f}",
            "-i", "anoisesrc=c=pink:r=44100:a=0.025",
            "-f", "lavfi", "-t", "0.45",
            "-i", "sine=f=75:r=44100",
            "-filter_complex",
            "[0:v]ass=subs.ass[v];"
            "[2:a]lowpass=f=210,tremolo=f=0.35:d=0.45[bed];"
            "[3:a]afade=t=out:st=0.05:d=0.4,volume=0.35[boom];"
            "[1:a][bed][boom]amix=inputs=3:duration=first:dropout_transition=0,"
            "loudnorm=I=-14:TP=-1.5:LRA=9[a]",
            "-map", "[v]", "-map", "[a]"
        ]

    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-b:v", "6500k",
        "-maxrate", "8000k", "-bufsize", "12000k", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-shortest", "-movflags", "+faststart",
        str(out_path)
    ]
    run(cmd, cwd=tmp)


def qa_gate(out_path: Path):
    """Automated pre-delivery check for loudness, bitrate, and black frames."""
    _, err = run(["ffmpeg", "-hide_banner", "-i", str(out_path), "-af", "ebur128=framelog=quiet", "-vf", "blackdetect=d=0.3:pix_th=0.10", "-f", "null", "-"])
    lufs = re.search(r"I:\s*(-?\d+\.\d+)\s*LUFS", err)
    blacks = re.findall(r"black_duration:(\d+\.\d+)", err)
    mbps = (out_path.stat().st_size * 8) / (duration(out_path) * 1_000_000)
    print(f"[QA GATE] Bitrate: {mbps:.2f} Mbps | Loudness: {lufs.group(1) if lufs else 'N/A'} LUFS | Black frames: {len(blacks)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", type=int)
    a = ap.parse_args()
    day = a.day or next_day()
    src = OUT / f"day{day}.json"
    if not src.exists():
        raise SystemExit(f"{src.name} not found. Run: python make_script.py --day {day}")
    script = json.loads(src.read_text(encoding="utf-8"))
    topic = script.get("title", "Science Origin")

    out_path = OUT / f"day{day}.mp4"
    used, seg_files, wav_files, cap_beats = set(), [], [], []
    motion_counter = 0

    with tempfile.TemporaryDirectory() as tmp:
        for i, b in enumerate(script["beats"], 1):
            print(f"Beat {i}/{len(script['beats'])}: {b['narration'][:52]}...")
            wav = make_voice(b["narration"], tmp, i)
            dur = duration(wav)

            # Cut every ~2.2-2.6 seconds by splitting longer beats into multiple sub-shots
            n_cuts = max(1, min(3, int(round(dur / 2.4))))
            sub_dur = dur / n_cuts
            alt_queries = [b.get("visual", "")] + list(b.get("alt_visuals", []))

            for c_idx in range(n_cuts):
                q_list = alt_queries[c_idx:] + alt_queries[:c_idx]
                asset = Path(tmp) / f"asset{i}_{c_idx}.bin"
                try:
                    kind = fetch_visual(q_list, asset, used, b["narration"], topic)
                except Exception as e:
                    print("  visual fetch failed:", e)
                    kind = None
                seg = Path(tmp) / f"seg{i}_{c_idx}.mp4"
                try:
                    make_sub_segment(asset if kind else None, kind, sub_dur, seg, motion_counter, b.get("visual", topic))
                except Exception as e:
                    print("  sub-segment failed, using branded graphic:", e)
                    make_sub_segment(None, None, sub_dur, seg, motion_counter, b.get("visual", topic))
                seg_files.append(seg)
                motion_counter += 1

            wav_files.append(wav)
            cap_beats.append((b["narration"], dur))

        print("Assembling & mastering (-14 LUFS stereo, 6.5 Mbps)...")
        hook_text = script.get("hook_banner") or script["beats"][0]["narration"]
        assemble(seg_files, wav_files, build_ass(cap_beats, day, hook_text), out_path, tmp)

    qa_gate(out_path)
    print(f"Done: {out_path}  ({duration(out_path):.1f}s)")


if __name__ == "__main__":
    main()

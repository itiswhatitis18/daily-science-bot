"""Render out/dayN.json -> out/dayN.mp4 (1080x1920, voiceover, captions, music).

Usage:
  python make_video.py            # next day according to the ledger
  python make_video.py --day 5
"""
import os
import json
import time
import random
import asyncio
import argparse
import tempfile
import subprocess
from pathlib import Path

import requests
from common import ROOT, OUT, next_day

W, H, FPS = 1080, 1920, 30
PAD = 0.2  # seconds of silence after each beat
TTS_VOICES = [
    os.environ.get("TTS_VOICE", "en-US-GuyNeural"),
    "en-US-ChristopherNeural",
    "en-US-EricNeural",
    "en-GB-RyanNeural",
]
RATE = os.environ.get("TTS_RATE", "+4%")
MUSIC_VOLUME = float(os.environ.get("MUSIC_VOLUME", "0.08"))
HEADERS = {"User-Agent": "DailyScienceExplainerBot/1.0 (github-actions)"}


def run(cmd, cwd=None):
    r = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=cwd
    )
    if r.returncode:
        raise RuntimeError(f"{cmd[0]} failed:\n{r.stderr[-1500:]}")
    return r.stdout


def duration(path):
    out = run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)]
    )
    return float(out.strip())


# ---------- voice (edge-tts with voice rotation -> keyless gTTS fallback) ----------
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
            time.sleep(1.5 * (attempt + 1))
    else:
        print("  [TTS fallback] Edge TTS blocked on runner IP; switching to gTTS.")
        _tts_gtts(text, mp3)
        used_gtts = True

    af = f"atempo=1.08,apad=pad_dur={PAD}" if used_gtts else f"apad=pad_dur={PAD}"
    run(["ffmpeg", "-y", "-i", str(mp3), "-af", af,
         "-ar", "44100", "-ac", "1", str(wav)])
    return wav


# ---------- stock footage (NASA primary -> Wikimedia fallback) ----------
def _download_stream(url, dest):
    with requests.get(url, headers=HEADERS, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(1 << 16):
                fh.write(chunk)
    return Path(dest).stat().st_size > 10_000


def _search_nasa(query, dest, used):
    r = requests.get(
        "https://images-api.nasa.gov/search",
        params={"q": query, "media_type": "video", "page_size": 10},
        headers=HEADERS,
        timeout=20,
    )
    r.raise_for_status()
    items = r.json().get("collection", {}).get("items", [])
    candidates = []
    for it in items:
        data = (it.get("data") or [{}])[0]
        nid = data.get("nasa_id")
        if nid and nid not in used and it.get("href"):
            candidates.append((nid, it["href"]))
    random.shuffle(candidates)
    for nid, manifest_url in candidates[:5]:
        try:
            m = requests.get(manifest_url, headers=HEADERS, timeout=15)
            if m.status_code != 200:
                continue
            mp4s = [u for u in m.json() if isinstance(u, str) and u.lower().endswith(".mp4")]
            chosen = next((u for u in mp4s if "~medium" in u or "~mobile" in u), mp4s[0] if mp4s else None)
            if chosen and _download_stream(chosen, dest):
                used.add(nid)
                return True
        except Exception:
            continue
    return False


def _search_wikimedia(query, dest, used):
    r = requests.get(
        "https://commons.wikimedia.org/w/api.php",
        params={
            "action": "query",
            "format": "json",
            "generator": "search",
            "gsrsearch": f"filetype:video {query}",
            "gsrnamespace": 6,
            "gsrlimit": 8,
            "prop": "imageinfo",
            "iiprop": "url|size",
        },
        headers=HEADERS,
        timeout=20,
    )
    r.raise_for_status()
    pages = list((r.json().get("query") or {}).get("pages", {}).values())
    random.shuffle(pages)
    for page in pages[:5]:
        title = page.get("title")
        info = (page.get("imageinfo") or [{}])[0]
        url = info.get("url")
        if title and title not in used and url and 10_000 < info.get("size", 0) < 35_000_000:
            try:
                if _download_stream(url, dest):
                    used.add(title)
                    return True
            except Exception:
                continue
    return False


def fetch_clip(query, dest, used):
    words = query.split()
    queries = list(dict.fromkeys([query, " ".join(words[:2]), words[0] if words else "science"]))
    for q in queries:
        if q and _search_nasa(q, dest, used):
            return True
    for q in queries:
        if q and _search_wikimedia(q, dest, used):
            return True
    return False


# ---------- video pieces ----------
def make_segment(clip, dur, dest):
    enc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"]
    if clip:
        vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,"
              f"crop={W}:{H},fps={FPS},setsar=1")
        cmd = ["ffmpeg", "-y", "-stream_loop", "-1", "-i", str(clip),
               "-t", f"{dur:.3f}", "-vf", vf, "-an", *enc, str(dest)]
    else:  # fallback: plain dark background
        cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i",
               f"color=c=0x101828:s={W}x{H}:r={FPS}",
               "-t", f"{dur:.3f}", *enc, str(dest)]
    run(cmd)


def _ts(t):
    cs = int(round(t * 100))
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
Style: Default,Liberation Sans,84,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,7,2,2,60,60,520,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def build_ass(beats):
    """beats: list of (text, seconds). Captions show 3 words at a time."""
    lines, t0 = [], 0.0
    for text, dur in beats:
        words = text.split()
        chunks = [" ".join(words[i:i + 3]) for i in range(0, len(words), 3)]
        total = sum(len(c) for c in chunks) or 1
        speak = max(dur - PAD, 0.1)
        t = t0
        for c in chunks:
            d = speak * len(c) / total
            clean = c.upper().replace("{", "(").replace("}", ")")
            lines.append(f"Dialogue: 0,{_ts(t)},{_ts(t + d)},Default,,0,0,0,,{clean}")
            t += d
        t0 += dur
    return ASS_HEAD + "\n".join(lines) + "\n"


def assemble(seg_files, wav_files, ass_text, out_path, tmp):
    tmp = Path(tmp)
    for name, files in (("v.txt", seg_files), ("a.txt", wav_files)):
        (tmp / name).write_text("".join(f"file '{p}'\n" for p in files), encoding="utf-8")
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(tmp / "v.txt"),
         "-c", "copy", str(tmp / "video.mp4")])
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(tmp / "a.txt"),
         "-c", "copy", str(tmp / "voice.wav")])
    (tmp / "subs.ass").write_text(ass_text, encoding="utf-8")

    music = sorted(p for ext in ("*.mp3", "*.m4a", "*.wav") for p in (ROOT / "music").glob(ext))
    cmd = ["ffmpeg", "-y", "-i", "video.mp4", "-i", "voice.wav"]
    if music:
        cmd += ["-stream_loop", "-1", "-i", str(random.choice(music)),
                "-filter_complex",
                f"[0:v]ass=subs.ass[v];[2:a]volume={MUSIC_VOLUME}[m];"
                "[1:a][m]amix=inputs=2:duration=first:dropout_transition=0,"
                "volume=2,alimiter=limit=0.95[a]",
                "-map", "[v]", "-map", "[a]"]
    else:
        cmd += ["-vf", "ass=subs.ass", "-map", "0:v", "-map", "1:a"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "160k", "-shortest", "-movflags", "+faststart",
            str(out_path)]
    run(cmd, cwd=tmp)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", type=int)
    a = ap.parse_args()
    day = a.day or next_day()
    src = OUT / f"day{day}.json"
    if not src.exists():
        raise SystemExit(f"{src.name} not found. Run: python make_script.py --day {day}")
    script = json.loads(src.read_text(encoding="utf-8"))

    out_path = OUT / f"day{day}.mp4"
    used, seg_files, wav_files, cap_beats = set(), [], [], []
    with tempfile.TemporaryDirectory() as tmp:
        for i, b in enumerate(script["beats"], 1):
            print(f"Beat {i}/{len(script['beats'])}: {b['narration'][:50]}...")
            wav = make_voice(b["narration"], tmp, i)
            dur = duration(wav)
            clip = Path(tmp) / f"clip{i}.bin"
            try:
                ok = fetch_clip(b["visual"], clip, used)
            except Exception as e:
                print("  stock footage failed:", e)
                ok = False
            seg = Path(tmp) / f"seg{i}.mp4"
            if ok:
                try:
                    make_segment(clip, dur, seg)
                except Exception as e:
                    print("  clip render failed, using fallback background:", e)
                    make_segment(None, dur, seg)
            else:
                make_segment(None, dur, seg)
            seg_files.append(seg)
            wav_files.append(wav)
            cap_beats.append((b["narration"], dur))
        print("Assembling...")
        assemble(seg_files, wav_files, build_ass(cap_beats), out_path, tmp)
    print(f"Done: {out_path}  ({duration(out_path):.1f}s)")


if __name__ == "__main__":
    main()

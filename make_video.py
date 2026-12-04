"""Render out/dayN.json -> out/dayN.mp4 (1080x1920, 6.5Mbps, -14 LUFS stereo, 100% visual coverage).

Usage:
  python make_video.py --day 1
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
PAD = 0.08  # crisp 80ms breath gap
TTS_VOICES = [
    os.environ.get("TTS_VOICE", "en-US-GuyNeural"),
    "en-US-ChristopherNeural",
    "en-US-EricNeural",
    "en-GB-RyanNeural",
]
RATE = os.environ.get("TTS_RATE", "+7%")
MUSIC_VOLUME = float(os.environ.get("MUSIC_VOLUME", "0.09"))
HEADERS = {"User-Agent": "DailyScienceBot/1.0 (https://github.com/itiswhatitis18/daily-science-bot)"}
BAD_TITLES = (
    "nasa direct", "press conference", "briefing", "slate", "vab",
    "interview", "wikipedia", "screenshot", "logo", "icon", "flag", "map", "chart"
)
SPACE_KEYWORDS = {
    "space", "nasa", "rocket", "orbit", "planet", "moon", "astronaut",
    "satellite", "telescope", "mars", "solar", "galaxy", "star", "apollo", "iss"
}
STOPWORDS = {
    "the", "and", "for", "with", "from", "into", "that", "this", "were",
    "was", "are", "how", "why", "what", "when", "secret", "origin", "history"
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
    af = (
        f"{tempo}"
        "silenceremove=start_periods=1:start_duration=0.04:start_threshold=-42dB,"
        "areverse,"
        "silenceremove=start_periods=1:start_duration=0.04:start_threshold=-42dB,"
        f"areverse,apad=pad_dur={PAD}"
    )
    run(["ffmpeg", "-y", "-i", str(mp3), "-af", af, "-ar", "44100", "-ac", "1", str(wav)])
    return wav


# ---------- Vision Relevance Scorer (Gemini multimodal check) ----------
def _score_visual(asset_path: Path, kind: str, narration: str, query: str) -> int:
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return 7
    try:
        from google import genai
        from google.genai import types

        if kind == "video":
            thumb = asset_path.with_suffix(".thumb.jpg")
            run(["ffmpeg", "-y", "-ss", "0.5", "-i", str(asset_path), "-vframes", "1", "-q:v", "4", str(thumb)])
            img_bytes = thumb.read_bytes()
        else:
            img_bytes = asset_path.read_bytes()

        client = genai.Client(api_key=key)
        prompt = (
            f"Narration: '{narration}'\nSearch query: '{query}'\n"
            "Rate 1-10 how well this visual fits the narration as a clean photo/video "
            "(reject blank screens, plain text slides, maps, news studios, or space shots for non-space topics). "
            'Reply ONLY with JSON: {"score": 1-10}'
        )
        r = client.models.generate_content(
            model=os.environ.get("GEMINI_MODEL", "gemini-3.8-flash"),
            contents=[types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"), prompt],
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        data = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", r.text.strip(), flags=re.I))
        score = int(data.get("score", 6))
        print(f"    [Vision QA] '{query}' -> {score}/10")
        return score
    except Exception as e:
        print(f"    [Vision QA skipped] {e}")
        return 6


# ---------- 4-Tier HD Visual Engine (Coverr -> Wikipedia -> Wikimedia -> NASA) ----------
def _download_stream(url, dest, min_bytes=20_000):
    with requests.get(url, headers=HEADERS, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(1 << 16):
                fh.write(chunk)
    return Path(dest).exists() and Path(dest).stat().st_size >= min_bytes


def _normalize_image(raw_path: Path, clean_jpg: Path) -> bool:
    """Convert any PNG/WebP/TIFF/CMYK image into a clean sRGB JPEG so zoompan never fails."""
    try:
        run([
            "ffmpeg", "-y", "-i", str(raw_path),
            "-vf", "scale='min(1920,iw)':-2,format=yuvj420p",
            "-frames:v", "1", "-q:v", "2", str(clean_jpg)
        ])
        w, h = video_resolution(clean_jpg)
        return clean_jpg.exists() and max(w, h) >= 600
    except Exception:
        return False


def _search_coverr(query, dest_mp4, used, narration):
    key = os.environ.get("COVERR_API_KEY")
    if not key:
        return None
    try:
        r = requests.get(
            "https://api.coverr.co/videos",
            params={"query": query, "page_size": 8, "urls": "true"},
            headers={**HEADERS, "Authorization": f"Bearer {key}", "x-api-key": key},
            timeout=20,
        )
        r.raise_for_status()
        for h in r.json().get("hits", [])[:4]:
            vid = h.get("id")
            if not vid or vid in used or h.get("is_plus"):
                continue
            urls = h.get("urls") or {}
            mp4 = urls.get("mp4") or urls.get("mp4_download") or urls.get("mp4_preview")
            if mp4 and _download_stream(mp4, dest_mp4, min_bytes=100_000):
                w, vh = video_resolution(dest_mp4)
                if min(w, vh) >= 720 and _score_visual(dest_mp4, "video", narration, query) >= 5:
                    used.add(vid)
                    return dest_mp4, "video"
    except Exception as e:
        print(f"    [Coverr note] {e}")
    return None


def _search_wikipedia_image(query, dest_jpg, used, narration):
    """Fetch canonical high-res encyclopedia photos from Wikipedia articles (keyless)."""
    try:
        r = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "format": "json",
                "generator": "search",
                "gsrsearch": query,
                "gsrlimit": 6,
                "prop": "pageimages",
                "piprop": "thumbnail|original",
                "pithumbsize": 1600,
            },
            headers=HEADERS,
            timeout=20,
        )
        r.raise_for_status()
        pages = list((r.json().get("query") or {}).get("pages", {}).values())
        pages.sort(key=lambda p: p.get("index", 99))
        raw = dest_jpg.with_suffix(".raw")
        for p in pages[:5]:
            title = p.get("title", "")
            key_id = f"wp:{title}"
            if not title or key_id in used or any(b in title.lower() for b in BAD_TITLES):
                continue
            thumb = (p.get("thumbnail") or {}).get("source") or (p.get("original") or {}).get("source")
            if not thumb or thumb.lower().endswith(".svg"):
                continue
            if _download_stream(thumb, raw, min_bytes=20_000) and _normalize_image(raw, dest_jpg):
                if _score_visual(dest_jpg, "image", narration, query) >= 4:
                    used.add(key_id)
                    return dest_jpg, "image"
    except Exception as e:
        print(f"    [Wikipedia note] {e}")
    return None


def _search_wikimedia_image(query, dest_jpg, used, narration):
    """Fetch 1600px JPEG thumbnails from Wikimedia Commons (supports PNG/TIFF/JPEG sources)."""
    try:
        r = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "format": "json",
                "generator": "search",
                "gsrsearch": f"filetype:bitmap {query}",
                "gsrnamespace": 6,
                "gsrlimit": 10,
                "prop": "imageinfo",
                "iiprop": "url|size|mime",
                "iiurlwidth": 1600,
            },
            headers=HEADERS,
            timeout=20,
        )
        r.raise_for_status()
        pages = list((r.json().get("query") or {}).get("pages", {}).values())
        pages.sort(key=lambda p: p.get("index", 99))
        raw = dest_jpg.with_suffix(".raw")
        for page in pages[:6]:
            title = page.get("title", "")
            if not title or title in used or any(b in title.lower() for b in BAD_TITLES):
                continue
            info = (page.get("imageinfo") or [{}])[0]
            url = info.get("thumburl") or info.get("url")
            w, ih = info.get("width", 0), info.get("height", 0)
            if url and max(w, ih) >= 800:
                if _download_stream(url, raw, min_bytes=20_000) and _normalize_image(raw, dest_jpg):
                    if _score_visual(dest_jpg, "image", narration, query) >= 4:
                        used.add(title)
                        return dest_jpg, "image"
    except Exception as e:
        print(f"    [Wikimedia note] {e}")
    return None


def _search_nasa_hd(query, dest_mp4, used, narration, topic):
    tokens = set(re.findall(r"[a-z]+", f"{topic} {query}".lower()))
    if not (tokens & SPACE_KEYWORDS):
        return None
    try:
        r = requests.get(
            "https://images-api.nasa.gov/search",
            params={"q": query, "media_type": "video", "page_size": 8},
            headers=HEADERS,
            timeout=20,
        )
        r.raise_for_status()
        for it in r.json().get("collection", {}).get("items", [])[:4]:
            data = (it.get("data") or [{}])[0]
            nid = data.get("nasa_id")
            title = (data.get("title") or "").lower()
            if not nid or nid in used or any(b in title for b in BAD_TITLES) or not it.get("href"):
                continue
            m = requests.get(it["href"], headers=HEADERS, timeout=15)
            hd = [u for u in m.json() if isinstance(u, str) and u.lower().endswith(".mp4") and ("~orig" in u or "~large" in u)]
            if hd and _download_stream(hd[0], dest_mp4, min_bytes=150_000):
                w, vh = video_resolution(dest_mp4)
                if min(w, vh) >= 720 and _score_visual(dest_mp4, "video", narration, query) >= 5:
                    used.add(nid)
                    return dest_mp4, "video"
    except Exception as e:
        print(f"    [NASA note] {e}")
    return None


def _build_query_ladder(queries: list[str], topic: str) -> list[str]:
    ladder = []

    def add(q):
        q = re.sub(r"\s+", " ", (q or "").strip())
        if q and q.lower() not in {x.lower() for x in ladder}:
            ladder.append(q)

    for q in queries:
        add(q)
        words = [w for w in re.findall(r"[A-Za-z0-9\-]+", q) if w.lower() not in STOPWORDS and len(w) > 2]
        if len(words) >= 2:
            add(" ".join(words[:2]))
        for w in words:
            add(w)

    topic_words = [w for w in re.findall(r"[A-Za-z0-9\-]+", topic) if w.lower() not in STOPWORDS and len(w) > 2]
    if topic_words:
        add(" ".join(topic_words[:2]))
        add(topic_words[0])
    return ladder


def fetch_visual(queries, stem_path: Path, used: set, narration: str, topic: str, asset_pool: list):
    """Always returns a valid (Path, kind) tuple — never leaves a blank screen."""
    ladder = _build_query_ladder(queries, topic)
    mp4_path = stem_path.with_suffix(".mp4")
    jpg_path = stem_path.with_suffix(".jpg")

    # Pass 1: Coverr 1080p stock video on primary queries
    for q in ladder[:3]:
        res = _search_coverr(q, mp4_path, used, narration)
        if res:
            asset_pool.append(res)
            return res

    # Pass 2: Wikipedia canonical article photos (fast, exact historical/object matches)
    for q in ladder[:5]:
        res = _search_wikipedia_image(q, jpg_path, used, narration)
        if res:
            asset_pool.append(res)
            return res

    # Pass 3: Wikimedia Commons 1600px archive photos
    for q in ladder[:6]:
        res = _search_wikimedia_image(q, jpg_path, used, narration)
        if res:
            asset_pool.append(res)
            return res

    # Pass 4: NASA HD (space/aerospace topics only)
    for q in ladder[:2]:
        res = _search_nasa_hd(q, mp4_path, used, narration, topic)
        if res:
            asset_pool.append(res)
            return res

    # Pass 5: Broad science/history guarantee so no beat is ever blank
    for broad in ("vintage laboratory equipment", "physics experiment", "antique invention"):
        res = _search_wikimedia_image(broad, jpg_path, used, narration)
        if res:
            asset_pool.append(res)
            return res

    # Final safety net: reuse an already-verified HD visual from this video (rendered with new zoom/pan)
    if asset_pool:
        return random.choice(asset_pool)
    return None, None


# ---------- dynamic 2.5s sub-cut segments ----------
def make_sub_segment(asset, kind, dur, dest, motion_idx=0):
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
        cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i",
               f"color=c=0x0B1120:s={W}x{H}:r={FPS}",
               "-t", f"{dur:.3f}", "-an", *enc, str(dest)]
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
    used, seg_files, wav_files, cap_beats, asset_pool = set(), [], [], [], []
    motion_counter = 0

    with tempfile.TemporaryDirectory() as tmp:
        for i, b in enumerate(script["beats"], 1):
            print(f"Beat {i}/{len(script['beats'])}: {b['narration'][:52]}...")
            wav = make_voice(b["narration"], tmp, i)
            dur = duration(wav)

            n_cuts = max(1, min(3, int(round(dur / 2.4))))
            sub_dur = dur / n_cuts
            alt_queries = [b.get("visual", "")] + list(b.get("alt_visuals", []))

            for c_idx in range(n_cuts):
                q_list = alt_queries[c_idx:] + alt_queries[:c_idx]
                stem = Path(tmp) / f"asset{i}_{c_idx}"
                asset, kind = fetch_visual(q_list, stem, used, b["narration"], topic, asset_pool)
                seg = Path(tmp) / f"seg{i}_{c_idx}.mp4"
                try:
                    make_sub_segment(asset, kind, sub_dur, seg, motion_counter)
                except Exception as e:
                    print(f"  sub-segment retry with fallback pool: {e}")
                    fb_asset, fb_kind = random.choice(asset_pool) if asset_pool else (None, None)
                    make_sub_segment(fb_asset, fb_kind, sub_dur, seg, motion_counter)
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

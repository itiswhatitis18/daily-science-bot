"""Pure-Python FFmpeg argv builders (testable without a local ffmpeg binary)."""
from __future__ import annotations

import math
from pathlib import Path

CANVAS_WIDTH = 1080
CANVAS_HEIGHT = 1920
CANVAS_FPS = 30


def clamp_impact_hold_ms(val: int | float | None) -> int:
    try:
        return max(0, min(220, int(val or 0)))
    except (TypeError, ValueError):
        return 0


def build_animate_png_cmd(
    img_path: Path,
    out_mp4: Path,
    duration_sec: float,
    camera: str = "zoom_in",
    fx: str = "none",
    impact_hold_ms: int = 0,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    fps: int = CANVAS_FPS,
) -> list[str]:
    """Build FFmpeg argv to animate a storyboard PNG into a 1080x1920 CFR 30 yuv420p beat MP4."""
    dur = max(0.6, float(duration_sec))
    frames = max(24, int(math.ceil(dur * fps)))
    cam = (camera or "zoom_in").strip().lower()
    fx_low = (fx or "none").strip().lower()
    hold_ms = clamp_impact_hold_ms(impact_hold_ms)
    # Force even dimensions for yuv420p and cap intermediate canvas at 2x
    w = max(2, (int(width) // 2) * 2)
    h = max(2, (int(height) // 2) * 2)
    up_w = w * 2
    up_h = h * 2

    zoom_speed = 0.0018
    max_z = round(1.0 + min(0.20, zoom_speed * frames), 3)
    if cam == "zoom_out":
        z_expr = f"if(eq(on,1),{max_z},max(zoom-{zoom_speed},1.0))"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif cam == "pan_left":
        z_expr = "1.14"
        x_expr = f"(iw-iw/zoom)*(1-on/{frames})"
        y_expr = "ih/2-(ih/zoom/2)"
    elif cam == "pan_right":
        z_expr = "1.14"
        x_expr = f"(iw-iw/zoom)*(on/{frames})"
        y_expr = "ih/2-(ih/zoom/2)"
    elif cam == "shake_hit":
        z_expr = f"min(zoom+0.0022,{round(1.0 + min(0.22, 0.0022 * frames), 3)})"
        x_expr = "iw/2-(iw/zoom/2)+14*sin(on*1.9)*exp(-on/28)"
        y_expr = "ih/2-(ih/zoom/2)+8*cos(on*2.3)*exp(-on/28)"
    else:
        z_expr = f"min(zoom+{zoom_speed},{max_z})"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"

    if hold_ms > 0 and cam != "shake_hit":
        x_expr = f"({x_expr})+8*sin(on*2.6)*exp(-on/10)"
        y_expr = f"({y_expr})+5*cos(on*2.9)*exp(-on/10)"

    fx_chain = ["noise=alls=7:allf=t+u"]
    if hold_ms > 0:
        hold_sec = round(hold_ms / 1000.0, 3)
        fx_chain.append(f"eq=contrast='if(lt(t,{hold_sec}),1.16,1.0)':eval=frame")
    if fx_low == "flash":
        fx_chain.append("eq=brightness='if(lt(t,0.18),0.18,0)':eval=frame")
    elif fx_low == "vignette_pulse":
        fx_chain.append("vignette=angle='PI/4+0.12*sin(t*3.2)'")
    elif fx_low == "rain":
        fx_chain.append("eq=contrast=1.08:saturation=0.92")

    vf = (
        f"scale={up_w}:{up_h}:force_original_aspect_ratio=increase,"
        f"crop={up_w}:{up_h},"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={frames}:s={up_w}x{up_h}:fps={fps},"
        f"scale={w}:{h}:flags=lanczos,"
        f"{','.join(fx_chain)},setsar=1,format=yuv420p"
    )
    return [
        "ffmpeg", "-y", "-loop", "1", "-i", str(img_path),
        "-vf", vf,
        "-t", f"{dur:.3f}",
        "-fps_mode", "cfr", "-r", str(fps), "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-an",
        str(out_mp4),
    ]


def build_normalize_clip_cmd(
    raw_mp4: Path,
    out_mp4: Path,
    duration_sec: float,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    fps: int = CANVAS_FPS,
) -> list[str]:
    """Build FFmpeg argv to normalize any clip to 1080x1920, SAR 1, CFR 30, yuv420p, timescale 30000, -an."""
    dur = max(0.6, float(duration_sec))
    w = max(2, (int(width) // 2) * 2)
    h = max(2, (int(height) // 2) * 2)
    return [
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(raw_mp4),
        "-t", f"{dur:.3f}",
        "-vf", (
            f"scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},setsar=1,fps={fps},format=yuv420p"
        ),
        "-fps_mode", "cfr", "-r", str(fps), "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-an",
        str(out_mp4),
    ]


def build_dry_run_clip_cmd(
    out_mp4: Path,
    color_hex: str,
    duration_sec: float,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    fps: int = CANVAS_FPS,
) -> list[str]:
    dur = max(0.6, float(duration_sec))
    w = max(2, (int(width) // 2) * 2)
    h = max(2, (int(height) // 2) * 2)
    return [
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", f"color=c={color_hex}:s={w}x{h}:r={fps}:d={dur:.3f}",
        "-vf", "noise=alls=4:allf=t+u,setsar=1,format=yuv420p",
        "-fps_mode", "cfr", "-r", str(fps), "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-an",
        str(out_mp4),
    ]


def build_blackdetect_cmd(mp4_path: Path, min_dur: float = 0.1, pic_th: float = 0.98) -> list[str]:
    return [
        "ffmpeg", "-i", str(mp4_path),
        "-vf", f"blackdetect=d={min_dur}:pic_th={pic_th}",
        "-an", "-f", "null", "-",
    ]


def build_freezedetect_cmd(mp4_path: Path, noise: str = "-60dB", min_dur: float = 1.5) -> list[str]:
    return [
        "ffmpeg", "-i", str(mp4_path),
        "-vf", f"freezedetect=n={noise}:d={min_dur}",
        "-an", "-f", "null", "-",
    ]


def build_loudnorm_measure_cmd(media_path: Path, target_i: float = -14.0) -> list[str]:
    return [
        "ffmpeg", "-i", str(media_path),
        "-af", f"loudnorm=I={target_i}:TP=-1.5:LRA=11:print_format=json",
        "-f", "null", "-",
    ]


def build_edit_polish_cmd(
    raw_mp4: Path,
    out_mp4: Path,
    duration_sec: float,
    beat_idx: int = 0,
    slot: str = "science_morning",
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    fps: int = CANVAS_FPS,
) -> list[str]:
    """Build lightweight FFmpeg EDIT_POLISH argv for real stock footage using clamped zoompan (d=1)."""
    dur = max(0.6, float(duration_sec))
    frames = max(18, int(round(dur * fps)))
    w = max(2, (int(width) // 2) * 2)
    h = max(2, (int(height) // 2) * 2)
    # Alternate subtle punch-in vs pull-out using clamped zoompan (never drops below 1.0 or shimmers)
    zoom_in = (beat_idx % 2 == 0)
    if zoom_in:
        z_expr = f"min(1.0+0.08*on/{frames}\\,1.08)"
    else:
        z_expr = f"max(1.08-0.08*on/{frames}\\,1.0)"
    if (slot or "").startswith("finance"):
        grade = "eq=contrast=1.06:saturation=0.96:brightness=0.01"
    else:
        grade = "eq=contrast=1.05:saturation=1.06:brightness=0.0"
    vf = (
        f"scale={w}:{h}:force_original_aspect_ratio=increase,"
        f"crop={w}:{h},"
        f"zoompan=z='{z_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={w}x{h}:fps={fps},"
        f"{grade},vignette=angle=PI/5,setsar=1,fps={fps},format=yuv420p"
    )
    return [
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(raw_mp4),
        "-t", f"{dur:.3f}",
        "-vf", vf,
        "-fps_mode", "cfr", "-r", str(fps), "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-an",
        str(out_mp4),
    ]


_MOOD_EQ_GRADES: dict[str, str] = {
    "warm": "eq=contrast=1.05:saturation=1.10:brightness=0.02",
    "night_neon": "eq=contrast=1.12:saturation=1.18:brightness=-0.03",
    "rainy_blue": "eq=contrast=1.04:saturation=0.86:brightness=-0.02",
    "high_energy": "eq=contrast=1.10:saturation=1.15:brightness=0.01",
    "minimal": "eq=contrast=1.03:saturation=0.92:brightness=0.00",
}


def build_music_audio_polish_cmd(
    in_audio: Path,
    out_m4a: Path,
    duration_s: float,
    target_lufs: float = -14.0,
    fade_in_s: float = 0.15,
    fade_out_s: float = 0.45,
) -> list[str]:
    """Build FFmpeg argv for loop-safe music audio polish (-14 LUFS, micro-fades, AAC 48kHz stereo)."""
    dur = max(1.0, float(duration_s))
    fade_out_start = max(0.0, round(dur - float(fade_out_s), 3))
    af = (
        f"loudnorm=I={target_lufs}:TP=-1.5:LRA=11,"
        f"afade=t=in:st=0:d={float(fade_in_s):.2f},"
        f"afade=t=out:st={fade_out_start:.3f}:d={float(fade_out_s):.2f}"
    )
    return [
        "ffmpeg", "-y", "-i", str(in_audio),
        "-t", f"{dur:.3f}",
        "-af", af,
        "-ar", "48000", "-ac", "2",
        "-c:a", "aac", "-b:a", "192k",
        str(out_m4a),
    ]


def build_music_visual_clip_cmd(
    in_video: Path,
    out_mp4: Path,
    duration_s: float,
    mood: str = "warm",
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    fps: int = CANVAS_FPS,
) -> list[str]:
    """Build FFmpeg argv for mood-graded 1080x1920 CFR 30 yuv420p silent music clip."""
    dur = max(0.6, float(duration_s))
    w = max(2, (int(width) // 2) * 2)
    h = max(2, (int(height) // 2) * 2)
    grade = _MOOD_EQ_GRADES.get((mood or "warm").strip().lower(), _MOOD_EQ_GRADES["warm"])
    vf = (
        f"scale={w}:{h}:force_original_aspect_ratio=increase,"
        f"crop={w}:{h},setsar=1,fps={fps},"
        f"{grade},vignette=angle=PI/5,noise=alls=4:allf=t+u,format=yuv420p"
    )
    return [
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(in_video),
        "-t", f"{dur:.3f}",
        "-vf", vf,
        "-fps_mode", "cfr", "-r", str(fps), "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-an",
        str(out_mp4),
    ]


def build_music_final_mux_cmd(
    video_mp4: Path,
    audio_m4a: Path,
    ass_path: Path | None,
    out_mp4: Path,
    duration_s: float,
) -> list[str]:
    """Build FFmpeg argv to burn optional ASS karaoke lyrics and mux polished audio."""
    dur = max(1.0, float(duration_s))
    cmd = ["ffmpeg", "-y", "-i", str(video_mp4), "-i", str(audio_m4a)]
    if ass_path is not None:
        escaped = str(ass_path).replace("\\", "/").replace(":", "\\:")
        cmd += ["-vf", f"ass='{escaped}'"]
    cmd += [
        "-t", f"{dur:.3f}",
        "-shortest",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(out_mp4),
    ]
    return cmd


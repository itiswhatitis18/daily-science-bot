"""Standalone $0 free GPU Image-to-Video worker for Kaggle Notebooks (with local --dry-run)."""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError:
    requests = None  # type: ignore

CANVAS_WIDTH = 1080
CANVAS_HEIGHT = 1920
CANVAS_FPS = 30
CF_FLUX_MODEL = "@cf/black-forest-labs/flux-1-schnell"


def safe_slug(val: str, fallback: str = "episode") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", (val or "").strip()).strip("._")
    return cleaned or fallback


def detect_gpu() -> dict[str, Any]:
    """Detect CUDA GPU/VRAM via torch or nvidia-smi without crashing on CPU-only machines."""
    info: dict[str, Any] = {"cuda": False, "device": "cpu", "vram_gb": 0.0}
    try:
        import torch  # type: ignore
        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            info["cuda"] = True
            info["device"] = str(props.name)
            info["vram_gb"] = round(float(props.total_memory) / (1024.0 ** 3), 2)
            return info
    except Exception:
        pass
    if shutil.which("nvidia-smi"):
        try:
            res = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10,
            )
            if res.returncode == 0 and res.stdout.strip():
                line = res.stdout.strip().splitlines()[0]
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 2:
                    info["cuda"] = True
                    info["device"] = parts[0]
                    info["vram_gb"] = round(float(parts[1]) / 1024.0, 2)
        except Exception:
            pass
    return info


def check_blackdetect(mp4_path: Path, max_black_sec: float = 0.3) -> tuple[bool, float]:
    """Run FFmpeg blackdetect QA on a rendered clip."""
    if not mp4_path.exists() or mp4_path.stat().st_size <= 10_000:
        return False, 999.0
    if not shutil.which("ffmpeg"):
        return True, 0.0
    cmd = [
        "ffmpeg", "-i", str(mp4_path),
        "-vf", "blackdetect=d=0.1:pic_th=0.98",
        "-an", "-f", "null", "-",
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
    total_black = 0.0
    for m in re.finditer(r"black_duration:([0-9.]+)", res.stderr or ""):
        try:
            total_black += float(m.group(1))
        except ValueError:
            pass
    return total_black <= max_black_sec, round(total_black, 3)


def normalize_clip(raw_mp4: Path, out_mp4: Path, duration_sec: float) -> bool:
    """Normalize video to 1080x1920, SAR 1, CFR 30, yuv420p, timescale 30000, audio stripped."""
    dur = max(0.6, float(duration_sec))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(raw_mp4),
        "-t", f"{dur:.3f}",
        "-vf", (
            f"scale={CANVAS_WIDTH}:{CANVAS_HEIGHT}:force_original_aspect_ratio=increase,"
            f"crop={CANVAS_WIDTH}:{CANVAS_HEIGHT},setsar=1,fps={CANVAS_FPS},format=yuv420p"
        ),
        "-fps_mode", "cfr", "-r", str(CANVAS_FPS), "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-an",
        str(out_mp4),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
    return res.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 10_000


def synthesize_dry_run_clip(out_mp4: Path, beat_index: int, duration_sec: float) -> bool:
    """Synthesize a lightweight non-black test clip using FFmpeg color filter."""
    dur = max(0.6, float(duration_sec))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    color = ("0x0B132B", "0x102542", "0x16324F", "0x1A2B4C")[beat_index % 4]
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", f"color=c={color}:s={CANVAS_WIDTH}x{CANVAS_HEIGHT}:r={CANVAS_FPS}:d={dur:.3f}",
        "-vf", "noise=alls=4:allf=t+u,setsar=1,format=yuv420p",
        "-fps_mode", "cfr", "-r", str(CANVAS_FPS), "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-an",
        str(out_mp4),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
    return res.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 10_000


def _gh_headers(token: str) -> dict[str, str]:
    h = {"Accept": "application/vnd.github+json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def fetch_manifest(repo: str, item_id: str, token: str, manifest_path: str = "") -> dict[str, Any]:
    """Load manifest.json from local path or GitHub repo."""
    if manifest_path:
        p = Path(manifest_path)
        return json.loads(p.read_text(encoding="utf-8"))
    if requests is None:
        raise RuntimeError("requests is required to fetch manifest from GitHub")
    headers = _gh_headers(token)
    if not item_id:
        list_url = f"https://api.github.com/repos/{repo}/contents/out/i2v_queue?ref=main"
        resp = requests.get(list_url, headers=headers, timeout=30)
        resp.raise_for_status()
        dirs = [x["name"] for x in resp.json() if x.get("type") == "dir"]
        if not dirs:
            raise RuntimeError("No queued items found under out/i2v_queue/")
        dirs.sort(reverse=True)
        item_id = dirs[0]
    slug = safe_slug(item_id)
    raw_url = f"https://raw.githubusercontent.com/{repo}/main/out/i2v_queue/{slug}/manifest.json"
    r = requests.get(raw_url, headers=headers if token else {}, timeout=30)
    r.raise_for_status()
    return r.json()


def _generate_anchor_png_cf(prompt: str, out_png: Path) -> bool:
    acct = (os.environ.get("CF_ACCOUNT_ID") or "").strip()
    tok = (os.environ.get("CF_API_TOKEN") or "").strip()
    if not acct or not tok or requests is None:
        return False
    url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/{CF_FLUX_MODEL}"
    resp = requests.post(
        url,
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        json={"prompt": prompt, "steps": 4},
        timeout=90,
    )
    if not resp.ok:
        return False
    b64 = ((resp.json().get("result") or {}).get("image") or "").strip()
    if not b64:
        return False
    out_png.parent.mkdir(parents=True, exist_ok=True)
    out_png.write_bytes(base64.b64decode(b64))
    return True


def _get_or_create_release(repo: str, tag: str, token: str) -> dict[str, Any]:
    headers = _gh_headers(token)
    r = requests.get(f"https://api.github.com/repos/{repo}/releases/tags/{tag}", headers=headers, timeout=30)
    if r.status_code == 200:
        return r.json()
    create = requests.post(
        f"https://api.github.com/repos/{repo}/releases",
        headers=headers,
        json={"tag_name": tag, "name": tag, "body": "Automated free GPU I2V clips", "draft": False, "prerelease": False},
        timeout=30,
    )
    create.raise_for_status()
    return create.json()


def _upload_release_asset(release: dict[str, Any], file_path: Path, token: str) -> None:
    headers = _gh_headers(token)
    name = file_path.name
    for asset in release.get("assets") or []:
        if asset.get("name") == name and asset.get("url"):
            requests.delete(asset["url"], headers=headers, timeout=30)
    upload_url = str(release.get("upload_url") or "").split("{")[0]
    up_headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "video/mp4",
    }
    resp = requests.post(f"{upload_url}?name={name}", headers=up_headers, data=file_path.read_bytes(), timeout=180)
    resp.raise_for_status()


def check_freezedetect(mp4_path: Path, max_freeze_sec: float = 1.5) -> tuple[bool, float]:
    """Run FFmpeg freezedetect QA using shared builder from tools/ffmpeg_cmds.py."""
    if not mp4_path.exists() or mp4_path.stat().st_size <= 10_000:
        return False, 999.0
    if not shutil.which("ffmpeg"):
        return True, 0.0
    from tools.ffmpeg_cmds import build_freezedetect_cmd
    cmd = build_freezedetect_cmd(mp4_path, min_dur=max_freeze_sec)
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", timeout=60)
    max_span = 0.0
    for m in re.finditer(r"freeze_duration:\s*([0-9.]+)", res.stderr or ""):
        try:
            max_span = max(max_span, float(m.group(1)))
        except ValueError:
            pass
    return max_span <= max_freeze_sec, round(max_span, 3)


def _dispatch_workflow(repo: str, token: str, already_dispatched: bool = False) -> bool:
    """Dispatch daily_pipeline.yml with loop-guard preventing self-triggering cycles."""
    if already_dispatched or os.environ.get("I2V_DISPATCH_GUARD", "").strip().lower() in {"1", "true", "yes"}:
        print("[Worker] Dispatch loop-guard active; skipping workflow_dispatch.")
        return False
    url = f"https://api.github.com/repos/{repo}/actions/workflows/daily_pipeline.yml/dispatches"
    resp = requests.post(
        url,
        headers=_gh_headers(token),
        json={"ref": "main", "inputs": {"slot": "night_series"}},
        timeout=30,
    )
    resp.raise_for_status()
    return True


def _run_live_i2v(beat: dict, anchor_png: Path, raw_mp4: Path, backend: str, vram_gb: float, seed: int) -> bool:
    """Dynamically load a free open-source diffusers I2V pipeline based on VRAM (float16 on T4)."""
    try:
        import torch  # type: ignore
        from diffusers.utils import export_to_video, load_image  # type: ignore
    except ImportError:
        print("[Worker] Missing diffusers/torch. Install with: pip install -U diffusers transformers accelerate imageio-ffmpeg")
        return False

    chosen = backend
    if chosen == "auto":
        chosen = "cogvideox" if vram_gb >= 14.0 else "ltx"
    print(f"[Worker] Selected I2V backend={chosen} (vram={vram_gb}GB, seed={seed})")

    try:
        img = load_image(str(anchor_png))
        prompt = str(beat.get("motion_prompt") or beat.get("action_motion") or "smooth stylized 2D animation")
        if chosen == "cogvideox":
            from diffusers import CogVideoXImageToVideoPipeline  # type: ignore
            model_id = "THUDM/CogVideoX-5b-I2V"
            pipe = CogVideoXImageToVideoPipeline.from_pretrained(model_id, torch_dtype=torch.float16)
        elif chosen == "wan":
            from diffusers import WanImageToVideoPipeline  # type: ignore
            model_id = "Wan-AI/Wan2.1-I2V-14B-480P-Diffusers"
            pipe = WanImageToVideoPipeline.from_pretrained(model_id, torch_dtype=torch.float16)
        else:
            from diffusers import LTXImageToVideoPipeline  # type: ignore
            model_id = "Lightricks/LTX-Video"
            pipe = LTXImageToVideoPipeline.from_pretrained(model_id, torch_dtype=torch.float16)
        print(f"[Worker] Loaded model: {model_id}")
        pipe.enable_model_cpu_offload()
        gen = torch.Generator(device="cpu").manual_seed(seed)
        result = pipe(image=img, prompt=prompt, num_frames=49, generator=gen)
        export_to_video(result.frames[0], str(raw_mp4), fps=16)
        return raw_mp4.exists() and raw_mp4.stat().st_size > 10_000
    except Exception as exc:
        print(f"[Worker] Live I2V error: {exc}")
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Free Kaggle GPU I2V Worker")
    parser.add_argument("--repo", default="itiswhatitis18/daily-science-bot")
    parser.add_argument("--item-id", default="")
    parser.add_argument("--manifest-path", default="")
    parser.add_argument("--backend", choices=["auto", "wan", "ltx", "cogvideox"], default="auto")
    parser.add_argument("--max-beats", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--dispatch-workflow", action="store_true")
    parser.add_argument("--output-dir", default="/kaggle/working/i2v_out")
    args = parser.parse_args()

    gpu = detect_gpu()
    print(f"[Worker] Device: {gpu['device']} | CUDA={gpu['cuda']} | VRAM={gpu['vram_gb']} GB")

    token = (os.environ.get("GITHUB_PAT") or os.environ.get("GITHUB_TOKEN") or "").strip()
    manifest = fetch_manifest(args.repo, args.item_id, token, manifest_path=args.manifest_path)
    item_id = safe_slug(str(manifest.get("item_id") or args.item_id or "episode"))
    release_tag = str(manifest.get("release_tag") or f"i2v-ready-{item_id}")
    beats = list(manifest.get("beats") or [])
    if args.max_beats > 0:
        beats = beats[:args.max_beats]
    if not beats:
        print("[Worker] No beats found in manifest.")
        return 1

    out_dir = Path(args.output_dir) / item_id
    out_dir.mkdir(parents=True, exist_ok=True)
    rendered_files: list[Path] = []

    for b in beats:
        idx = int(b.get("beat_index") or 0)
        dur = float(b.get("duration_sec") or 3.5)
        out_mp4 = out_dir / f"beat_{idx}.mp4"
        print(f"[Worker] Processing beat_{idx} (dur={dur:.2f}s, dry_run={args.dry_run})")
        if args.dry_run:
            if shutil.which("ffmpeg"):
                ok = synthesize_dry_run_clip(out_mp4, idx, dur)
                qa_ok, blk_s = check_blackdetect(out_mp4)
                print(f"[Worker] Dry-run beat_{idx}: ffmpeg_ok={ok}, blackdetect_ok={qa_ok} ({blk_s}s)")
                if not ok or not qa_ok:
                    return 1
            else:
                print(f"[Worker] Dry-run beat_{idx}: validated manifest entry (ffmpeg not installed)")
            rendered_files.append(out_mp4)
            continue

        anchor_png = out_dir / f"anchor_{idx}.png"
        if not anchor_png.exists():
            _generate_anchor_png_cf(str(b.get("image_prompt") or ""), anchor_png)
        raw_mp4 = out_dir / f"raw_{idx}.mp4"
        success = False
        for attempt in range(2):
            seed = 1000 + idx * 17 + attempt * 99
            if _run_live_i2v(b, anchor_png, raw_mp4, args.backend, gpu["vram_gb"], seed):
                if normalize_clip(raw_mp4, out_mp4, dur):
                    qa_ok, blk_s = check_blackdetect(out_mp4)
                    fz_ok, fz_s = check_freezedetect(out_mp4)
                    if qa_ok and fz_ok:
                        success = True
                        break
                    print(f"[Worker] beat_{idx} failed QA (black={blk_s}s, freeze={fz_s}s), retrying...")
        if not success:
            print(f"[Worker] beat_{idx} failed after retries.")
            return 1
        rendered_files.append(out_mp4)

    if args.dry_run:
        print(f"[Worker] Dry-run complete. Release tag: {release_tag}")
        print(f"[Worker] Assets: {', '.join(f.name for f in rendered_files)}")
        return 0

    if not token:
        print("[Worker] GITHUB_PAT missing; skipping Release upload.")
        return 1
    rel = _get_or_create_release(args.repo, release_tag, token)
    for f in rendered_files:
        _upload_release_asset(rel, f, token)
        print(f"[Worker] Uploaded {f.name} -> {release_tag}")
    if args.dispatch_workflow:
        if _dispatch_workflow(args.repo, token):
            print("[Worker] Dispatched daily_pipeline.yml (slot=night_series)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

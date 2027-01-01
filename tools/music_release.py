"""GitHub Release audio drop-in helper + audio stream validator (INR 0)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

USER_AGENT = "MrBotMusicRelease/1.0"
MIN_AUDIO_BYTES = 10_000


def safe_release_tag(slug: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(slug or "track").strip()).strip("-")
    return f"music-ready-{clean[:60] or 'track'}"


def validate_audio_file(path: Path, min_s: float = 12.0, max_s: float = 45.0) -> tuple[bool, str, float]:
    """Reject corrupt/HTML files, enforce [min_s, max_s] duration, reject near-silent audio."""
    if not path.exists():
        return False, "missing_audio", 0.0
    size = path.stat().st_size
    if size < MIN_AUDIO_BYTES:
        return False, f"too_small:{size}", 0.0
    try:
        head = path.read_bytes()[:64].lstrip().lower()
        if head.startswith(b"<!doctype") or head.startswith(b"<html") or head.startswith(b"{"):
            return False, "not_binary_audio", 0.0
    except Exception as exc:
        return False, f"read_error:{exc}", 0.0

    dur = 0.0
    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=codec_type,duration",
                "-show_entries", "format=duration",
                "-of", "json", str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        if res.returncode != 0:
            return False, "ffprobe_failed", 0.0
        info = json.loads(res.stdout or "{}")
        streams = info.get("streams") or []
        if not streams:
            return False, "no_audio_stream", 0.0
        raw_dur = (streams[0].get("duration") or (info.get("format") or {}).get("duration") or 0.0)
        dur = float(raw_dur)
        if dur < min_s or dur > max_s:
            return False, f"duration_out_of_range:{dur:.2f}", dur
    except FileNotFoundError:
        return True, "ffprobe_unavailable", dur
    except Exception as exc:
        return False, f"ffprobe_error:{str(exc)[:80]}", dur

    try:
        vol = subprocess.run(
            ["ffmpeg", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
        )
        m = re.search(r"mean_volume:\s*(-?[0-9.]+)\s*dB", vol.stderr or "")
        if m and float(m.group(1)) < -40.0:
            return False, f"near_silent:{m.group(1)}dB", dur
    except FileNotFoundError:
        pass
    except Exception:
        pass

    return True, "ok", round(dur, 3)


def _gh_headers(token: str, content_type: str = "application/json") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "Content-Type": content_type,
    }


def _gh_request(url: str, method: str = "GET", headers: dict[str, str] | None = None, data: bytes | None = None) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw.strip() else {}
        except Exception:
            body = {"raw": raw[:200]}
        return exc.code, body


def upload_audio_to_release(
    slug: str,
    audio_path: Path,
    repo: str | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Create/reuse Release tag music-ready-{slug}, DELETE duplicate asset first (422 guard), upload file."""
    gh_repo = (repo or os.environ.get("GITHUB_REPOSITORY") or "").strip()
    gh_token = (token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if not (gh_repo and gh_token):
        return {"ok": False, "reason": "missing_github_repo_or_token"}
    if not audio_path.exists():
        return {"ok": False, "reason": "audio_file_missing"}

    tag = safe_release_tag(slug)
    api_base = f"https://api.github.com/repos/{gh_repo}"
    hdrs = _gh_headers(gh_token)

    status, rel = _gh_request(f"{api_base}/releases/tags/{tag}", method="GET", headers=hdrs)
    if status == 404:
        payload = json.dumps({"tag_name": tag, "name": tag, "draft": False, "prerelease": False}).encode("utf-8")
        status, rel = _gh_request(f"{api_base}/releases", method="POST", headers=hdrs, data=payload)
    if status not in (200, 201) or not rel.get("upload_url"):
        return {"ok": False, "reason": f"release_create_or_fetch_failed:{status}"}

    asset_name = audio_path.name
    for asset in rel.get("assets") or []:
        if asset.get("name") == asset_name and asset.get("id"):
            _gh_request(f"{api_base}/releases/assets/{asset['id']}", method="DELETE", headers=hdrs)

    upload_url = str(rel["upload_url"]).split("{", 1)[0] + f"?name={asset_name}"
    up_hdrs = _gh_headers(gh_token, content_type="application/octet-stream")
    up_status, up_body = _gh_request(upload_url, method="POST", headers=up_hdrs, data=audio_path.read_bytes())
    if up_status in (200, 201):
        return {"ok": True, "tag": tag, "asset": asset_name, "download_url": up_body.get("browser_download_url", "")}
    return {"ok": False, "reason": f"upload_failed:{up_status}"}


def fetch_audio_from_release(
    slug: str,
    dest_dir: Path,
    repo: str | None = None,
    token: str | None = None,
) -> Path | None:
    """Atomically download audio asset from Release tag music-ready-{slug} (.part -> rename)."""
    gh_repo = (repo or os.environ.get("GITHUB_REPOSITORY") or "").strip()
    gh_token = (token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if not (gh_repo and gh_token):
        return None
    dest_dir.mkdir(parents=True, exist_ok=True)
    tag = safe_release_tag(slug)
    api_base = f"https://api.github.com/repos/{gh_repo}"
    status, rel = _gh_request(f"{api_base}/releases/tags/{tag}", method="GET", headers=_gh_headers(gh_token))
    if status != 200:
        return None
    for asset in rel.get("assets") or []:
        name = str(asset.get("name") or "")
        if not name.lower().endswith((".mp3", ".wav", ".m4a")):
            continue
        target = dest_dir / name
        if target.exists() and target.stat().st_size >= MIN_AUDIO_BYTES:
            return target
        dl_url = asset.get("browser_download_url")
        if not dl_url:
            continue
        part = target.with_suffix(target.suffix + ".part")
        req = urllib.request.Request(dl_url, headers={"User-Agent": USER_AGENT, "Authorization": f"Bearer {gh_token}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                part.write_bytes(resp.read())
            os.replace(part, target)
            return target
        except Exception as exc:
            print(f"[MusicRelease] Download failed for {name}: {exc}")
            if part.exists():
                part.unlink(missing_ok=True)
    return None

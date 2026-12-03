import os
import requests

HEADERS = {"User-Agent": "DailyScienceExplainerBot/1.0 (contact: github-actions)"}


def fetch_nasa_clip(query: str, out_path: str) -> str | None:
    """Search NASA Image & Video Library (no API key) and download an MP4 clip."""
    try:
        r = requests.get(
            "https://images-api.nasa.gov/search",
            params={"q": query, "media_type": "video", "page_size": 5},
            headers=HEADERS,
            timeout=15,
        )
        r.raise_for_status()
        items = r.json().get("collection", {}).get("items", [])
        for item in items:
            manifest_url = item.get("href")
            if not manifest_url:
                continue
            m = requests.get(manifest_url, headers=HEADERS, timeout=15)
            if m.status_code != 200:
                continue
            files = m.json()
            mp4s = [u for u in files if isinstance(u, str) and u.lower().endswith(".mp4")]
            chosen = next((u for u in mp4s if "~medium" in u or "~mobile" in u), mp4s[0] if mp4s else None)
            if chosen:
                vid = requests.get(chosen, headers=HEADERS, timeout=45)
                vid.raise_for_status()
                with open(out_path, "wb") as f:
                    f.write(vid.content)
                return out_path
    except Exception as e:
        print(f"[NASA] '{query}' failed: {e}")
    return None


def fetch_wikimedia_clip(query: str, out_path: str) -> str | None:
    """Keyless fallback to Wikimedia Commons freely licensed videos."""
    try:
        r = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "format": "json",
                "generator": "search",
                "gsrsearch": f"filetype:video {query}",
                "gsrnamespace": 6,
                "gsrlimit": 5,
                "prop": "imageinfo",
                "iiprop": "url|size",
            },
            headers=HEADERS,
            timeout=15,
        )
        r.raise_for_status()
        pages = r.json().get("query", {}).get("pages", {}).values()
        for page in pages:
            info = (page.get("imageinfo") or [{}])[0]
            url = info.get("url")
            if url and info.get("size", 0) < 40_000_000:
                vid = requests.get(url, headers=HEADERS, timeout=45)
                vid.raise_for_status()
                with open(out_path, "wb") as f:
                    f.write(vid.content)
                return out_path
    except Exception as e:
        print(f"[Wikimedia] '{query}' failed: {e}")
    return None


def get_clip_for_beat(query: str, out_path: str) -> str | None:
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    return fetch_nasa_clip(query, out_path) or fetch_wikimedia_clip(query, out_path)

"""Shared helpers: paths, .env loading, ledger database, Groq + Gemini JSON calls."""
import os
import re
import json
import time
import sqlite3
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "out"
OUT.mkdir(exist_ok=True)


def _load_env():
    f = ROOT / ".env"
    if not f.exists():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")


def db():
    con = sqlite3.connect(ROOT / "ledger.db")
    con.execute(
        """CREATE TABLE IF NOT EXISTS videos(
            id INTEGER PRIMARY KEY,
            day INT UNIQUE,
            arc TEXT, topic TEXT, summary TEXT, hook TEXT, script TEXT,
            yt_id TEXT, ig_id TEXT, fb_id TEXT,
            posted_at TEXT DEFAULT CURRENT_TIMESTAMP)"""
    )
    return con


def next_day():
    return db().execute("SELECT COUNT(*) FROM videos").fetchone()[0] + 1


def _parse_json(raw: str):
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE)
    return json.loads(cleaned)


def _ask_groq(prompt: str):
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    # Groq requires the word "json" in messages when response_format is json_object
    safe_prompt = prompt if "json" in prompt.lower() else f"{prompt}\n\nRespond with valid JSON."
    r = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={
            "model": GROQ_MODEL,
            "messages": [{"role": "user", "content": safe_prompt}],
            "response_format": {"type": "json_object"},
            "temperature": 0.7,
        },
        timeout=60,
    )
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"]
    return _parse_json(content)


def _ask_gemini(prompt: str):
    from google import genai
    from google.genai import types

    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set")
    client = genai.Client(api_key=key)
    r = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    return _parse_json(r.text)


def ask_json(prompt, retries=4):
    """Call Groq (free tier) with automatic fallback to Gemini free tier."""
    providers = []
    if os.environ.get("GROQ_API_KEY"):
        providers.append(("Groq", _ask_groq))
    if os.environ.get("GEMINI_API_KEY"):
        providers.append(("Gemini", _ask_gemini))
    if not providers:
        raise SystemExit("Neither GROQ_API_KEY nor GEMINI_API_KEY is set.")

    last = None
    for i in range(retries):
        for name, fn in providers:
            try:
                res = fn(prompt)
                time.sleep(3)  # respect Groq 8,000 TPM free-tier pacing between draft & editor
                return res
            except Exception as e:
                last = f"{name}: {e}"
                print(f"[LLM retry {i+1}] {last}")
        time.sleep(10 * (i + 1))
    raise RuntimeError(f"All LLM providers failed after {retries} tries: {last}")

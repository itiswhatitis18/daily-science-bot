"""Shared helpers: paths, .env loading, ledger database, Gemini JSON calls."""
import os
import json
import time
import sqlite3
from pathlib import Path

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

# Use whichever free "flash" model Google AI Studio currently lists for you.
MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")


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


def ask_json(prompt, retries=4):
    """Call Gemini and return parsed JSON. Retries on rate limits / bad JSON."""
    from google import genai
    from google.genai import types

    if "GEMINI_API_KEY" not in os.environ:
        raise SystemExit("GEMINI_API_KEY is missing. Put it in the .env file.")
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    last = None
    for i in range(retries):
        try:
            r = client.models.generate_content(
                model=MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json"
                ),
            )
            return json.loads(r.text)
        except Exception as e:  # rate limit, bad JSON, network
            last = e
            time.sleep(10 * (i + 1))
    raise RuntimeError(f"Gemini failed after {retries} tries: {last}")

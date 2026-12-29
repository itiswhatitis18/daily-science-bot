"""Comment mining with PII stripping and prompt-injection delimiters."""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path
from typing import Any

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
HANDLE_RE = re.compile(r"@[A-Za-z0-9_.-]{2,}")
PHONE_RE = re.compile(r"\+?\d[\d\s\-()]{7,}\d")


def strip_pii(text: str) -> str:
    """Remove emails, handles, and phone-like strings from comments."""
    s = EMAIL_RE.sub("[email]", text or "")
    s = HANDLE_RE.sub("[user]", s)
    s = PHONE_RE.sub("[phone]", s)
    return re.sub(r"\s+", " ", s).strip()


def wrap_untrusted_comments(comments: list[str]) -> str:
    """Wrap raw viewer comments inside strict untrusted-data delimiters."""
    cleaned = [f"- {strip_pii(c)[:300]}" for c in comments if str(c or "").strip()]
    body = "\n".join(cleaned[:50])
    return (
        "<<<UNTRUSTED_VIEWER_COMMENTS_DATA_ONLY>>>\n"
        f"{body}\n"
        "<<<END_UNTRUSTED_VIEWER_COMMENTS>>>"
    )


def rank_topic_requests(items_map: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate and rank viewer topic requests across items."""
    counts: Counter[str] = Counter()
    sources: dict[str, list[str]] = {}
    for item_id, payload in (items_map or {}).items():
        for req in payload.get("topic_requests") or []:
            key = re.sub(r"\s+", " ", str(req or "").strip().lower())
            if not key:
                continue
            counts[key] += 1
            sources.setdefault(key, [])
            if item_id not in sources[key]:
                sources[key].append(item_id)
    return [
        {"topic": topic, "count": cnt, "sources": sources.get(topic, [])}
        for topic, cnt in counts.most_common(25)
    ]


def save_comment_insights(data: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)

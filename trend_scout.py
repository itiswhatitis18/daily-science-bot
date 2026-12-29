"""Free-source trend scout with per-source error isolation, dedupe, and finance compliance."""
from __future__ import annotations

import re
from typing import Any, Callable

FINANCE_BANNED_TERMS = (
    "guaranteed profit",
    "multibagger",
    "buy now",
    "sure shot",
    "price target",
    "best stock",
    "insider tip",
)


def _norm_tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", (text or "").lower()))


def is_duplicate_topic(candidate: str, past_titles: list[str], overlap_threshold: float = 0.6) -> bool:
    c_toks = _norm_tokens(candidate)
    if not c_toks:
        return True
    for old in past_titles:
        o_toks = _norm_tokens(old)
        if not o_toks:
            continue
        overlap = len(c_toks & o_toks) / max(1, min(len(c_toks), len(o_toks)))
        if overlap >= overlap_threshold:
            return True
    return False


def passes_finance_compliance(title: str) -> bool:
    low = (title or "").lower()
    return not any(term in low for term in FINANCE_BANNED_TERMS)


def scout_topics(
    sources: dict[str, Callable[[], list[str]]],
    past_titles: list[str] | None = None,
    slot: str = "science_morning",
) -> dict[str, Any]:
    """Run each free trend source independently so one 403/429 never aborts scouting."""
    past = list(past_titles or [])
    errors: dict[str, str] = {}
    accepted: list[dict[str, Any]] = []
    seen_local: list[str] = []

    for src_name, fn in sources.items():
        try:
            raw_items = fn() or []
        except Exception as exc:
            errors[src_name] = str(exc)[:160]
            continue
        for item in raw_items:
            title = re.sub(r"\s+", " ", str(item or "").strip())
            if not title:
                continue
            if slot == "finance_midday" and not passes_finance_compliance(title):
                continue
            if is_duplicate_topic(title, past + seen_local):
                continue
            seen_local.append(title)
            accepted.append({
                "topic": title,
                "source": src_name,
                "slot": slot,
                "score": 1.0,
            })

    return {"topics": accepted, "errors": errors}

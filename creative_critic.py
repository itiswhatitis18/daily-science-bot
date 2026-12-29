"""Pre-publish creative critic using active repo GEMINI_MODELS (strict JSON validation)."""
from __future__ import annotations

import json
import os
import re
from typing import Any

from mrbot_utils import GEMINI_MODELS, call_gemini_generate

ENGAGEMENT_BAIT_RE = re.compile(
    r"\b(comment\s+below|like\s+and\s+subscribe|smash\s+that\s+like|drop\s+a\s+comment|tag\s+a\s+friend|follow\s+for\s+part)\b",
    re.IGNORECASE,
)


def _strip_json_fences(raw: str) -> str:
    txt = (raw or "").strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s*```$", "", txt)
    return txt.strip()


def _clamp_score(val: Any) -> float:
    if isinstance(val, str):
        m = re.search(r"(\d+(?:\.\d+)?)", val)
        if m:
            val = m.group(1)
    try:
        num = float(val)
    except (TypeError, ValueError):
        return 0.0
    if num != num or num == float("inf") or num == float("-inf"):
        return 0.0
    return round(max(0.0, min(10.0, num)), 2)


def validate_critic_json(raw_text: str) -> dict[str, Any]:
    """Parse and strictly validate critic JSON output from Gemini."""
    cleaned = _strip_json_fences(raw_text)
    data = json.loads(cleaned)
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    if not isinstance(data, dict):
        raise ValueError("Critic response must be a JSON object")

    rubric_keys = (
        "hook_punch",
        "curiosity_gap",
        "specificity",
        "reading_grade",
        "dm_shareability",
        "engagement_bait_risk",
        "originality_compliance",
        "ending_quality",
    )
    scores: dict[str, float] = {k: _clamp_score(data.get(k)) for k in rubric_keys}
    hard_flags_raw = data.get("hard_flags") if isinstance(data.get("hard_flags"), list) else []
    allowed_flags = {"bait", "unpaid_clickbait", "fact_conflict"}
    hard_flags = sorted({str(f).strip().lower() for f in hard_flags_raw if str(f).strip().lower() in allowed_flags})

    # Higher is better; engagement_bait_risk is inverted (0 risk = 10 quality)
    total = round(
        (
            scores["hook_punch"]
            + scores["curiosity_gap"]
            + scores["specificity"]
            + scores["reading_grade"]
            + scores["dm_shareability"]
            + (10.0 - scores["engagement_bait_risk"])
            + scores["originality_compliance"]
            + scores["ending_quality"]
        )
        / 8.0,
        2,
    )
    return {
        "scores": scores,
        "total_score": total,
        "hard_flags": hard_flags,
        "notes": str(data.get("notes") or "")[:400],
    }


def detect_engagement_bait(text: str) -> bool:
    return bool(ENGAGEMENT_BAIT_RE.search(text or ""))


def evaluate_script(
    script_payload: dict,
    min_score: float | None = None,
    llm_fn=None,
) -> dict[str, Any]:
    """Score a script payload; flags engagement bait locally and optionally calls Gemini."""
    threshold = float(min_score if min_score is not None else (os.environ.get("CRITIC_MIN_SCORE") or "7.0"))
    beats = script_payload.get("beats") or []
    full_text = " ".join(str(b.get("narration") or "") for b in beats if isinstance(b, dict)).strip()
    local_bait = detect_engagement_bait(full_text)

    prompt = (
        "Score this short-form vertical video script strictly from 0 to 10 on each rubric key. "
        "Return ONLY JSON with keys: hook_punch, curiosity_gap, specificity, reading_grade, "
        "dm_shareability, engagement_bait_risk, originality_compliance, ending_quality, "
        "hard_flags (list from ['bait','unpaid_clickbait','fact_conflict']), notes.\n"
        f"TITLE: {script_payload.get('yt_title') or script_payload.get('title') or ''}\n"
        f"SCRIPT:\n{full_text[:2500]}"
    )
    if llm_fn is not None:
        raw_text = llm_fn(prompt)
    else:
        raw_text, _ = call_gemini_generate(contents=prompt, response_mime_type="application/json", models=GEMINI_MODELS)

    parsed = validate_critic_json(raw_text)
    if local_bait and "bait" not in parsed["hard_flags"]:
        parsed["hard_flags"].append("bait")
    parsed["threshold"] = threshold
    parsed["passed"] = (parsed["total_score"] >= threshold) and (len(parsed["hard_flags"]) == 0)
    return parsed

"""Statistically careful experiment engine, bounded patch validator, and auto-rollback."""
from __future__ import annotations

import math
import random
import statistics
from typing import Any

DEFAULT_MIN_N_PER_ARM = 8
ROLLBACK_MIN_N = 6
ROLLBACK_DROP_THRESHOLD = 0.15


def assign_arm(arms: dict[str, dict[str, Any]], epsilon: float = 0.25, rng: random.Random | None = None) -> str:
    """Epsilon-greedy arm assignment excluding malformed entries."""
    names = [k for k in arms.keys() if isinstance(arms[k], dict)]
    if not names:
        raise ValueError("No valid experiment arms provided")
    r = rng or random.Random()
    if r.random() < max(0.0, min(1.0, epsilon)):
        return r.choice(names)
    best_name = names[0]
    best_mean = -1e18
    for name in names:
        n = int(arms[name].get("n") or 0)
        s = float(arms[name].get("score_sum") or 0.0)
        mean = (s / n) if n > 0 else 0.0
        if mean > best_mean:
            best_mean = mean
            best_name = name
    return best_name


def evaluate_experiment(exp: dict[str, Any], min_n_per_arm: int | None = None) -> dict[str, Any]:
    """Never declare a winner below min_n_per_arm; ignores null/NaN scores."""
    min_n = int(min_n_per_arm if min_n_per_arm is not None else (exp.get("min_n_per_arm") or DEFAULT_MIN_N_PER_ARM))
    arms = exp.get("arms") or {}
    if not arms:
        return {"status": "running", "winner": None, "reason": "no_arms"}
    for name, st in arms.items():
        if int(st.get("n") or 0) < min_n:
            return {"status": "running", "winner": None, "reason": f"insufficient_n:{name}"}
    ranked = sorted(
        (
            (float(st.get("score_sum") or 0.0) / max(1, int(st.get("n") or 0)), name)
            for name, st in arms.items()
        ),
        reverse=True,
    )
    return {"status": "concluded", "winner": ranked[0][1], "reason": "ok"}


def should_rollback_patch(
    baseline_median: float | None,
    post_values: list[float | None],
    min_n: int = ROLLBACK_MIN_N,
    drop_threshold: float = ROLLBACK_DROP_THRESHOLD,
) -> tuple[bool, str]:
    """Return (True, reason) if median drops > 15% relative vs valid baseline with n >= 6."""
    if baseline_median is None or not math.isfinite(baseline_median) or baseline_median <= 0:
        return False, "invalid_baseline"
    clean = [float(v) for v in post_values if v is not None and math.isfinite(float(v))]
    if len(clean) < min_n:
        return False, f"insufficient_n:{len(clean)}"
    post_med = float(statistics.median(clean))
    rel_drop = (baseline_median - post_med) / baseline_median
    if rel_drop > drop_threshold:
        return True, f"rolled_back:drop={rel_drop:.3f} (baseline={baseline_median:.2f}, post={post_med:.2f})"
    return False, f"healthy:drop={rel_drop:.3f}"


def group_matching_cohort(
    records: list[dict[str, Any]],
    slot: str,
    snap: str,
    lang: str = "en",
) -> list[dict[str, Any]]:
    """Strictly group records by matching slot + lang + snapshot age, excluding null metrics."""
    out: list[dict[str, Any]] = []
    for r in records:
        if r.get("slot") != slot or r.get("snap") != snap or r.get("lang", "en") != lang:
            continue
        if r.get("metric_value") is None:
            continue
        out.append(r)
    return out

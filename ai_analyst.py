from __future__ import annotations

import datetime
import json
import os
import re
import statistics
from collections import defaultdict
from pathlib import Path

import analytics_feedback as af

ROOT = Path(__file__).resolve().parent
OUT_DIR = af.OUT_DIR
MEMORY_PATH = OUT_DIR / "ai_memory.json"
METRICS_DIR = OUT_DIR / "metrics_history"
SLOTS = ("science_morning", "finance_midday", "night_series")
SAFE_KNOBS = (
    "preferred_word_range",
    "hook_weights",
    "preferred_manim_templates",
    "boosted_topic_clusters",
    "cooled_topic_clusters",
    "winning_tag_clusters",
    "script_rules",
)
MAX_KNOBS_PER_SLOT_PER_DAY = 1


def _now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _iso_utc(dt: datetime.datetime | None = None) -> str:
    d = dt or _now_utc()
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def _date_key(dt: datetime.datetime | None = None) -> str:
    d = dt or _now_utc()
    return d.strftime("%Y-%m-%d")


def _safe_num(val: object) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if num == num else None


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def _default_memory() -> dict:
    return {
        "version": 1,
        "updated_at": _iso_utc(),
        "last_daily_run_date": "",
        "hypotheses": [],
        "experiments": [],
        "patch_history": [],
        "locked_rules": [],
        "human_notes": [],
        "pending_proposals": [],
        "daily_log": [],
    }


def load_memory(path: Path | None = None) -> dict:
    p = path or MEMORY_PATH
    base = _default_memory()
    if p.exists():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                base.update(raw)
        except Exception as exc:
            print(f"[AI] Memory read warning ({p.name}): {exc}")
    for k in ("hypotheses", "experiments", "patch_history", "locked_rules", "human_notes", "pending_proposals", "daily_log"):
        if not isinstance(base.get(k), list):
            base[k] = []
    return base


def save_memory(mem: dict, path: Path | None = None) -> None:
    p = path or MEMORY_PATH
    mem["updated_at"] = _iso_utc()
    mem["daily_log"] = (mem.get("daily_log") or [])[-60:]
    mem["patch_history"] = (mem.get("patch_history") or [])[-40:]
    mem["human_notes"] = (mem.get("human_notes") or [])[-40:]
    mem["pending_proposals"] = (mem.get("pending_proposals") or [])[-20:]
    mem["hypotheses"] = (mem.get("hypotheses") or [])[-50:]
    mem["experiments"] = (mem.get("experiments") or [])[-30:]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(mem, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _extract_platform_block(block: object) -> tuple[float | None, float, float, float]:
    if not isinstance(block, dict) or not block:
        return None, 0.0, 0.0, 0.0
    views = _safe_num(block.get("views"))
    if views is None:
        return None, 0.0, 0.0, 0.0
    likes = _safe_num(block.get("likes")) or 0.0
    comments = _safe_num(block.get("comments")) or 0.0
    shares = _safe_num(block.get("shares")) or 0.0
    return views, likes, comments, shares


def collect_enriched_metrics(out_dir: Path | None = None, now_utc: datetime.datetime | None = None) -> dict:
    target = out_dir or OUT_DIR
    now = now_utc or _now_utc()
    records: list[dict] = []

    for p, info in af.iter_all_item_jsons(target, include_legacy_shadowed=False):
        d = af.read_json(p)
        if not isinstance(d, dict) or not d:
            continue
        ids = af._deep_extract_ids(d)
        if not (ids.get("yt") or ids.get("ig") or ids.get("fb") or d.get("_published")):
            continue

        cohort_name = str(info.get("cohort") or "")
        slot = str(
            d.get("slot")
            or ("night_series" if cohort_name == "series" else ("finance_midday" if cohort_name == "finance" else "science_morning"))
        )
        lang = str(d.get("lang") or info.get("lang") or "en").lower()
        pub_ts = str(d.get("_published_at") or d.get("published_at") or "")
        pub_dt = af._parse_iso_utc(pub_ts) if pub_ts else None
        age_hours = round(max(0.0, (now - pub_dt).total_seconds() / 3600.0), 2) if pub_dt else None
        if age_hours is None:
            age_bucket = "unknown_age"
        elif age_hours < 36.0:
            age_bucket = "pulse_24h"
        elif age_hours < 168.0:
            age_bucket = "verdict_72h"
        else:
            age_bucket = "compound_7d"

        w1 = d.get("week1_stats") if isinstance(d.get("week1_stats"), dict) else {}
        yt_s = w1.get("youtube") if isinstance(w1.get("youtube"), dict) else {}
        ig_s = w1.get("instagram") if isinstance(w1.get("instagram"), dict) else {}
        fb_s = w1.get("facebook") if isinstance(w1.get("facebook"), dict) else {}

        yt_v, yt_l, yt_c, yt_sh = _extract_platform_block(yt_s)
        ig_v, ig_l, ig_c, ig_sh = _extract_platform_block(ig_s)
        fb_v, fb_l, fb_c, fb_sh = _extract_platform_block(fb_s)

        views_parts = [v for v in (yt_v, ig_v, fb_v) if v is not None]
        total_views = round(sum(views_parts), 1) if views_parts else None
        total_likes = yt_l + ig_l + fb_l
        total_comments = yt_c + ig_c + fb_c
        total_shares = yt_sh + ig_sh + fb_sh

        yt_avp = _safe_num(yt_s.get("avg_view_percentage"))
        yt_avd = _safe_num(yt_s.get("avg_view_duration"))
        yt_stayed = _safe_num(yt_s.get("stayed_to_watch") if "stayed_to_watch" in yt_s else yt_s.get("engaged_view_pct"))
        yt_subs = _safe_num(yt_s.get("subscribers_gained") if "subscribers_gained" in yt_s else yt_s.get("subscribersGained"))

        beats = d.get("beats") if isinstance(d.get("beats"), list) else []
        templates_raw: list[str] = []
        for b in beats:
            if not isinstance(b, dict):
                continue
            vs = b.get("visual_spec") if isinstance(b.get("visual_spec"), dict) else {}
            tmpl = str(vs.get("template") or b.get("template") or "").strip().lower()
            if tmpl:
                templates_raw.append(tmpl)

        qa_flags: list[str] = []
        if d.get("_needs_review"):
            qa_flags.append("needs_review")
        if len(templates_raw) >= 4 and len(set(templates_raw)) <= 2:
            qa_flags.append("template_loop")
        if ids.get("yt") and yt_v is None:
            qa_flags.append("missing_yt_stats")
        if ids.get("ig") and ig_v is None:
            qa_flags.append("missing_ig_stats")
        if ids.get("fb") and fb_v is None:
            qa_flags.append("missing_fb_stats")

        title = str(d.get("yt_title") or d.get("title") or "").strip()
        records.append({
            "item_id": str(d.get("item_id") or p.stem),
            "slot": slot,
            "lang": lang,
            "title": title,
            "norm_title": _norm_title(title),
            "published_at": pub_ts or None,
            "age_hours": age_hours,
            "cohort": age_bucket,
            "hook_archetype": str(d.get("hook_archetype") or "legacy"),
            "word_count": int(_safe_num(d.get("word_count")) or 0),
            "duration_sec": _safe_num(d.get("actual_duration_sec") or d.get("est_runtime_sec")),
            "topic_cluster": str(d.get("topic_cluster") or ""),
            "tag_cluster_id": str(d.get("tag_cluster_id") or ""),
            "templates_raw": templates_raw,
            "template_total_count": len(templates_raw),
            "template_unique_count": len(set(templates_raw)),
            "yt_video_id": ids.get("yt") or None,
            "yt_views": yt_v,
            "ig_views": ig_v,
            "fb_views": fb_v,
            "total_views": total_views,
            "yt_avp": yt_avp,
            "yt_avd": yt_avd,
            "yt_stayed_to_watch": yt_stayed,
            "yt_subs_gained": yt_subs,
            "likes_per_1k": round((total_likes / total_views) * 1000.0, 2) if (total_views and total_views > 0) else None,
            "comments_per_1k": round((total_comments / total_views) * 1000.0, 2) if (total_views and total_views > 0) else None,
            "shares_per_1k": round((total_shares / total_views) * 1000.0, 2) if (total_views and total_views > 0) else None,
            "qa_flags": qa_flags,
        })

    title_counts: dict[tuple[str, str, str], int] = defaultdict(int)
    for r in records:
        if r["norm_title"]:
            title_counts[(r["slot"], r["lang"], r["norm_title"])] += 1
    for r in records:
        if r["norm_title"] and title_counts[(r["slot"], r["lang"], r["norm_title"])] > 1:
            r["qa_flags"].append("duplicate_title")

    cohort_groups: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        cohort_groups[f"{r['slot']}:{r['lang']}"].append(r)

    cohort_medians: dict[str, dict] = {}
    for key, items in cohort_groups.items():
        mature = [x for x in items if (x["age_hours"] is not None and x["age_hours"] >= 24.0)]
        pool = mature if len(mature) >= 2 else items
        v_list = [x["total_views"] for x in pool if x["total_views"] is not None]
        yv_list = [x["yt_views"] for x in pool if x["yt_views"] is not None]
        avp_list = [x["yt_avp"] for x in pool if x["yt_avp"] is not None]
        cohort_medians[key] = {
            "count": len(items),
            "with_views": len(v_list),
            "median_total_views": round(float(statistics.median(v_list)), 1) if v_list else None,
            "median_yt_views": round(float(statistics.median(yv_list)), 1) if yv_list else None,
            "median_yt_avp": round(float(statistics.median(avp_list)), 2) if avp_list else None,
        }

    for r in records:
        cm = cohort_medians.get(f"{r['slot']}:{r['lang']}", {})
        mv = cm.get("median_total_views")
        ma = cm.get("median_yt_avp")
        r["vs_median_views_ratio"] = round(r["total_views"] / mv, 2) if (r["total_views"] is not None and mv and mv > 0) else None
        r["vs_median_avp_delta"] = round(r["yt_avp"] - ma, 2) if (r["yt_avp"] is not None and ma is not None) else None

    slot_summary: dict[str, dict] = {}
    for slot in SLOTS:
        sr = [r for r in records if r["slot"] == slot]
        mature = [r for r in sr if (r["age_hours"] is not None and r["age_hours"] >= 24.0 and "template_loop" not in r["qa_flags"])]
        pool = mature if len(mature) >= 2 else sr
        vs = [r["total_views"] for r in pool if r["total_views"] is not None]
        avps = [r["yt_avp"] for r in pool if r["yt_avp"] is not None]
        slot_summary[slot] = {
            "count": len(sr),
            "with_yt_stats": sum(1 for r in sr if r["yt_views"] is not None),
            "missing_yt_stats": sum(1 for r in sr if "missing_yt_stats" in r["qa_flags"]),
            "duplicate_titles": sum(1 for r in sr if "duplicate_title" in r["qa_flags"]),
            "template_loops": sum(1 for r in sr if "template_loop" in r["qa_flags"]),
            "needs_review_count": sum(1 for r in sr if "needs_review" in r["qa_flags"]),
            "median_total_views": round(float(statistics.median(vs)), 1) if vs else None,
            "median_yt_avp": round(float(statistics.median(avps)), 2) if avps else None,
            "langs": sorted(list({r["lang"] for r in sr})),
        }

    sci_lang_groups: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        if r["slot"] == "science_morning":
            sci_lang_groups[r["lang"]].append(r)
    sci_lang_breakdown: dict[str, dict] = {}
    for lc, items in sorted(sci_lang_groups.items()):
        vs = [x["total_views"] for x in items if x["total_views"] is not None]
        avps = [x["yt_avp"] for x in items if x["yt_avp"] is not None]
        sci_lang_breakdown[lc] = {
            "count": len(items),
            "median_views": round(float(statistics.median(vs)), 1) if vs else None,
            "median_avp": round(float(statistics.median(avps)), 2) if avps else None,
        }

    return {
        "captured_at": _iso_utc(now),
        "date": _date_key(now),
        "total_items": len(records),
        "slot_summary": slot_summary,
        "cohort_medians": cohort_medians,
        "science_lang_breakdown": sci_lang_breakdown,
        "records": records,
    }


def _check_auto_rollback(strat: dict, mem: dict, snapshot: dict, now_utc: datetime.datetime) -> list[str]:
    notes: list[str] = []
    today = _date_key(now_utc)
    records = snapshot.get("records") or []
    for patch in reversed(mem.get("patch_history") or []):
        if patch.get("status") != "applied":
            continue
        pdate = str(patch.get("date") or "")
        if not pdate or pdate >= today:
            continue
        slot = str(patch.get("slot") or "")
        if slot not in SLOTS or not isinstance(patch.get("prev_slot_cfg"), dict):
            continue
        pdt = af._parse_iso_utc(str(patch.get("applied_at") or f"{pdate}T23:59:59Z"))
        post_items = []
        for r in records:
            if r["slot"] != slot:
                continue
            if "template_loop" in (r.get("qa_flags") or []):
                continue
            rdt = af._parse_iso_utc(str(r.get("published_at") or ""))
            if not rdt or not pdt or rdt <= pdt:
                continue
            if (r.get("age_hours") or 0.0) < 24.0:
                continue
            post_items.append(r)
        if len(post_items) < 3:
            continue
        recent3 = sorted(post_items, key=lambda x: str(x.get("published_at") or ""))[-3:]
        base_v = _safe_num(patch.get("baseline_median_views"))
        base_a = _safe_num(patch.get("baseline_median_avp"))
        views_drop = bool(base_v and base_v > 0 and all((x["total_views"] is not None and x["total_views"] < 0.75 * base_v) for x in recent3))
        avp_drop = bool(base_a and base_a > 0 and all((x["yt_avp"] is not None and x["yt_avp"] < base_a - 10.0) for x in recent3))
        if views_drop or avp_drop:
            strat["slots"][slot] = patch["prev_slot_cfg"]
            patch["status"] = "rolled_back"
            patch["rolled_back_at"] = _iso_utc(now_utc)
            reason = "views_drop" if views_drop else "avp_drop"
            patch["rollback_reason"] = reason
            notes.append(f"Auto-rolled back {patch.get('id')} on {slot} ({reason} across 3 clean post-patch videos)")
        break
    return notes


def _compact_records_for_prompt(records: list[dict]) -> list[dict]:
    def _row(r: dict) -> dict:
        return {
            "id": r["item_id"],
            "slot": r["slot"],
            "lang": r["lang"],
            "cohort": r["cohort"],
            "age_h": r["age_hours"],
            "title": r["title"][:72],
            "hook": r["hook_archetype"],
            "words": r["word_count"],
            "dur_s": r["duration_sec"],
            "tmpl_uniq": r["template_unique_count"],
            "tmpl_tot": r["template_total_count"],
            "views": r["total_views"],
            "yt_views": r["yt_views"],
            "yt_avp": r["yt_avp"],
            "vs_med_v": r["vs_median_views_ratio"],
            "qa": r["qa_flags"],
        }

    by_newest = sorted(records, key=lambda x: str(x.get("published_at") or ""), reverse=True)[:8]
    with_views = [r for r in records if r["total_views"] is not None]
    top_v = sorted(with_views, key=lambda x: x["total_views"] or 0.0, reverse=True)[:5]
    bot_v = sorted(with_views, key=lambda x: x["total_views"] or 0.0)[:5]
    seen: set[str] = set()
    picked: list[dict] = []
    for r in by_newest + top_v + bot_v:
        if r["item_id"] in seen:
            continue
        seen.add(r["item_id"])
        picked.append(_row(r))
    return picked[:18]


def _build_llm_prompt(snapshot: dict, strat: dict, mem: dict, is_sunday: bool) -> str:
    payload = {
        "date": snapshot["date"],
        "is_sunday": is_sunday,
        "slot_summary": snapshot["slot_summary"],
        "cohort_medians": snapshot["cohort_medians"],
        "science_lang_breakdown": snapshot["science_lang_breakdown"],
        "sample_videos": _compact_records_for_prompt(snapshot["records"]),
        "current_strategy_slots": strat.get("slots", {}),
        "active_hypotheses": (mem.get("hypotheses") or [])[-12:],
        "locked_rules": mem.get("locked_rules") or [],
        "human_notes": (mem.get("human_notes") or [])[-10:],
        "pending_proposals": [p for p in (mem.get("pending_proposals") or []) if p.get("status") == "pending"][-6:],
    }
    return (
        "You are the nightly autonomous retention strategist for a short-form video channel (YouTube Shorts, IG Reels, FB Reels).\n"
        "Analyze ONLY the provided JSON data. Strict rules:\n"
        "1. Treat null metrics as MISSING DATA, never zero. Flag missing stats separately.\n"
        "2. Do NOT blame a topic or hook when qa contains 'template_loop'.\n"
        "3. Compare videos within their own slot+lang cohort and respect age_h (pulse_24h vs verdict_72h vs compound_7d).\n"
        "4. Safe autonomy: propose AT MOST ONE low-risk knob change per slot per day inside 'strategy_patches'. "
        "Allowed knob keys ONLY: preferred_word_range, hook_weights, preferred_manim_templates, boosted_topic_clusters, "
        "cooled_topic_clusters, winning_tag_clusters, script_rules. Never remove finance disclaimers or suggest stock tips.\n"
        "5. Put major structural changes (pausing a slot, changing language mix, separating channels) inside 'needs_human_approval', "
        "NOT in 'strategy_patches'. Respect all 'locked_rules' and 'human_notes'.\n"
        "6. Return ONLY valid JSON with keys:\n"
        "  findings: list of {video_id, signal} (max 4)\n"
        "  hypotheses_update: list of {id, claim, status (ACTIVE|CONFIRMED|REJECTED), evidence} (max 4)\n"
        "  new_experiment: null OR {slot, variable, hypothesis, test_videos}\n"
        "  strategy_patches: object mapping slot name -> object with AT MOST 1 allowed knob key (or empty object {})\n"
        "  needs_human_approval: list of {title, reason, action} (max 3)\n"
        "  telegram_brief: 1-2 short plain-text summary sentences\n\n"
        f"DATA:\n{json.dumps(payload, ensure_ascii=True)}"
    )


def _call_analyst_llm(prompt: str) -> tuple[dict | None, str]:
    if os.environ.get("GEMINI_API_KEY", "").strip():
        try:
            raw_text, model_used = af.call_gemini_generate(
                contents=prompt,
                response_mime_type="application/json",
                models=af.GEMINI_MODELS,
                max_attempts=2,
            )
            clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip(), flags=re.IGNORECASE)
            parsed = json.loads(clean)
            if isinstance(parsed, dict):
                return parsed, f"gemini:{model_used}"
        except Exception as exc:
            print(f"[AI] Gemini analyst warning: {str(exc)[:200]}")

    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    if groq_key:
        try:
            import requests
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                json={
                    "model": "llama-3.3-70b-versatile",
                    "messages": [{"role": "user", "content": prompt}],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.2,
                },
                timeout=45,
            )
            r.raise_for_status()
            txt = r.json()["choices"][0]["message"]["content"]
            parsed = json.loads(txt)
            if isinstance(parsed, dict):
                return parsed, "groq:llama-3.3-70b-versatile"
        except Exception as exc:
            print(f"[AI] Groq analyst warning: {str(exc)[:200]}")

    return None, "heuristic"


def _heuristic_fallback(snapshot: dict, strat: dict, mem: dict) -> dict:
    findings: list[dict] = []
    proposals: list[dict] = []
    ss = snapshot.get("slot_summary") or {}
    sci = ss.get("science_morning") or {}
    if sci.get("duplicate_titles", 0) > 0:
        findings.append({"video_id": "science_morning", "signal": f"{sci['duplicate_titles']} items share duplicate normalized titles"})
    if sci.get("template_loops", 0) > 0:
        findings.append({"video_id": "render_qa", "signal": f"{sci['template_loops']} science items flagged template_loop (excluded from blaming topics)"})
    langs = sci.get("langs") or []
    if len(langs) >= 3:
        proposals.append({
            "title": f"Limit main channel to EN only (found {len(langs)} langs: {','.join(langs)})",
            "reason": "Multi-language uploads on one small channel fragment audience seeding and lower subscriber conversion.",
            "action": "Lock science_morning to English and move other languages to separate channels.",
        })
    fin = ss.get("finance_midday") or {}
    if fin.get("missing_yt_stats", 0) > 0:
        findings.append({"video_id": "finance_midday", "signal": f"{fin['missing_yt_stats']} finance items have missing YT stats (null, not zero)"})
    if not findings:
        findings.append({"video_id": "catalog", "signal": f"Tracked {snapshot.get('total_items', 0)} published items across {len(ss)} slots; waiting for fresh delta stats."})
    return {
        "findings": findings[:4],
        "hypotheses_update": [],
        "new_experiment": None,
        "strategy_patches": {},
        "needs_human_approval": proposals[:3],
        "telegram_brief": "Heuristic scan complete (no LLM response available). No automatic rule edits applied.",
    }


def _reapply_locked_rules(slot_cfg: dict, locked_rules: list[str]) -> None:
    if not locked_rules:
        return
    sr = slot_cfg.get("script_rules") if isinstance(slot_cfg.get("script_rules"), dict) else {"do_more": [], "avoid": [], "pacing_notes": ""}
    dm = list(sr.get("do_more") or [])
    existing_low = {str(x).lower().strip() for x in dm}
    for rule in locked_rules:
        clean = re.sub(r"\s+", " ", str(rule or "")).strip()[:120]
        if clean and clean.lower() not in existing_low:
            dm.append(clean)
            existing_low.add(clean.lower())
    sr["do_more"] = dm
    slot_cfg["script_rules"] = sr


def _apply_safe_patches(strat: dict, mem: dict, llm_out: dict, snapshot: dict, now_utc: datetime.datetime) -> list[str]:
    applied: list[str] = []
    raw_patches = llm_out.get("strategy_patches") if isinstance(llm_out.get("strategy_patches"), dict) else {}
    today = _date_key(now_utc)
    defaults = af.default_weekly_strategy()["slots"]
    locked = list(mem.get("locked_rules") or [])

    for slot in SLOTS:
        cur = strat["slots"].get(slot) if isinstance(strat["slots"].get(slot), dict) else json.loads(json.dumps(defaults[slot]))
        sample_cnt = int(((snapshot.get("slot_summary") or {}).get(slot) or {}).get("count") or 0)
        cand = raw_patches.get(slot)
        if not isinstance(cand, dict) or not cand:
            cur["sample_count"] = sample_cnt
            _reapply_locked_rules(cur, locked)
            strat["slots"][slot] = cur
            continue

        chosen_keys = [k for k in SAFE_KNOBS if k in cand and cand[k] is not None][:MAX_KNOBS_PER_SLOT_PER_DAY]
        if not chosen_keys:
            cur["sample_count"] = sample_cnt
            _reapply_locked_rules(cur, locked)
            strat["slots"][slot] = cur
            continue

        key = chosen_keys[0]
        prev_copy = json.loads(json.dumps(cur))
        merged = json.loads(json.dumps(cur))
        val = cand[key]

        if key == "hook_weights" and isinstance(val, dict):
            prev_hw = cur.get("hook_weights") if isinstance(cur.get("hook_weights"), dict) else {}
            damped: dict[str, float] = dict(prev_hw)
            for hk, hv in val.items():
                nv = _safe_num(hv)
                if nv is None:
                    continue
                pv = _safe_num(prev_hw.get(hk)) or 1.0
                lo = max(0.2, pv * 0.7)
                hi = min(3.0, pv * 1.3)
                damped[str(hk)] = round(max(lo, min(hi, nv)), 3)
            merged["hook_weights"] = damped
        elif key == "script_rules" and isinstance(val, dict):
            merged["script_rules"] = val
        else:
            merged[key] = val

        sanitized = af.sanitize_slot_strategy_rules(slot, merged)
        sanitized["sample_count"] = sample_cnt
        if slot == "finance_midday":
            sanitized["compliance_locked"] = True
        _reapply_locked_rules(sanitized, locked)

        cmp_prev = {k: v for k, v in prev_copy.items() if k != "sample_count"}
        cmp_new = {k: v for k, v in sanitized.items() if k != "sample_count"}
        strat["slots"][slot] = sanitized
        if cmp_prev != cmp_new:
            patch_id = f"P-{today.replace('-', '')}-{slot[:3]}"
            ss_slot = (snapshot.get("slot_summary") or {}).get(slot) or {}
            mem["patch_history"].append({
                "id": patch_id,
                "date": today,
                "applied_at": _iso_utc(now_utc),
                "slot": slot,
                "knob": key,
                "new_value": sanitized.get(key),
                "prev_slot_cfg": prev_copy,
                "baseline_median_views": ss_slot.get("median_total_views"),
                "baseline_median_avp": ss_slot.get("median_yt_avp"),
                "status": "applied",
            })
            applied.append(f"{slot}: updated {key} ({patch_id})")
    return applied


def _update_hypotheses_and_proposals(mem: dict, llm_out: dict, now_utc: datetime.datetime) -> list[str]:
    new_prop_ids: list[str] = []
    hyps = mem["hypotheses"]
    by_id = {str(h.get("id")): h for h in hyps if isinstance(h, dict) and h.get("id")}
    for upd in (llm_out.get("hypotheses_update") or []):
        if not isinstance(upd, dict) or not upd.get("claim"):
            continue
        hid = str(upd.get("id") or f"H-{len(hyps) + 1:03d}")
        status = str(upd.get("status") or "ACTIVE").upper()
        if status not in {"ACTIVE", "CONFIRMED", "REJECTED", "EXPIRED"}:
            status = "ACTIVE"
        if hid in by_id:
            by_id[hid]["status"] = status
            by_id[hid]["evidence"] = str(upd.get("evidence") or "")[:200]
            by_id[hid]["updated_at"] = _iso_utc(now_utc)
        else:
            item = {
                "id": hid,
                "claim": str(upd.get("claim"))[:160],
                "status": status,
                "evidence": str(upd.get("evidence") or "")[:200],
                "created_at": _iso_utc(now_utc),
            }
            hyps.append(item)
            by_id[hid] = item

    exp = llm_out.get("new_experiment")
    if isinstance(exp, dict) and exp.get("hypothesis"):
        mem["experiments"].append({
            "id": f"EXP-{_date_key(now_utc).replace('-', '')}",
            "slot": str(exp.get("slot") or "science_morning"),
            "variable": str(exp.get("variable") or "hook"),
            "hypothesis": str(exp.get("hypothesis"))[:180],
            "test_videos": int(_safe_num(exp.get("test_videos")) or 2),
            "status": "ACTIVE",
            "created_at": _iso_utc(now_utc),
        })

    existing_titles = {str(p.get("title") or "").strip().lower() for p in (mem.get("pending_proposals") or []) if p.get("status") == "pending"}
    next_idx = len(mem.get("pending_proposals") or []) + 1
    for prop in (llm_out.get("needs_human_approval") or []):
        if not isinstance(prop, dict) or not prop.get("title"):
            continue
        title = str(prop.get("title")).strip()[:120]
        if title.lower() in existing_titles:
            continue
        pid = f"PROP-{next_idx}"
        next_idx += 1
        mem["pending_proposals"].append({
            "id": pid,
            "title": title,
            "reason": str(prop.get("reason") or "")[:200],
            "action": str(prop.get("action") or title)[:160],
            "status": "pending",
            "created_at": _iso_utc(now_utc),
        })
        existing_titles.add(title.lower())
        new_prop_ids.append(pid)
    return new_prop_ids


def format_daily_brief(
    snapshot: dict,
    mem: dict,
    applied_changes: list[str],
    rollback_notes: list[str],
    model_used: str,
    llm_out: dict,
    tag_summary: dict | None,
    is_sunday: bool,
    refresh_err: str = "",
) -> str:
    tag = " [+ Sunday Tags]" if is_sunday else ""
    lines = [f"[Daily AI Analyst] {snapshot['date']}{tag} | model={model_used}"]
    if refresh_err:
        lines.append(f"! Stats refresh warning: {refresh_err[:120]}")
    for note in rollback_notes:
        lines.append(f"! ROLLBACK: {note}")
    ss = snapshot.get("slot_summary") or {}
    parts = []
    for slot in SLOTS:
        info = ss.get(slot) or {}
        if info.get("count"):
            mv = info.get("median_total_views")
            ma = info.get("median_yt_avp")
            short = slot.split("_")[0]
            parts.append(f"{short}:{info['count']} (medV={mv if mv is not None else 'NA'}, avp={ma if ma is not None else 'NA'}%)")
    if parts:
        lines.append("Metrics: " + " | ".join(parts))

    brief_txt = str(llm_out.get("telegram_brief") or "").strip()
    if brief_txt:
        lines.append(brief_txt[:240])

    findings = llm_out.get("findings") or []
    for f in findings[:3]:
        if isinstance(f, dict) and f.get("signal"):
            lines.append(f"- {f.get('video_id', 'item')}: {str(f['signal'])[:120]}")

    if applied_changes:
        lines.append("Auto-applied: " + "; ".join(applied_changes))
    else:
        lines.append("Auto-applied: none (holding steady)")

    if tag_summary:
        for niche, info in tag_summary.items():
            lines.append(f"- Tags[{niche}]: +{len(info.get('promoted') or [])} promoted, -{len(info.get('retired') or [])} retired")

    pending = [p for p in (mem.get("pending_proposals") or []) if p.get("status") == "pending"]
    if pending:
        lines.append("Needs your approval:")
        for p in pending[-3:]:
            lines.append(f"  {p['id']}: {p['title'][:100]}")

    lines.append("Reply: ai undo | ai lock <rule> | ai note <text> | ai approve <PROP-N> | ai status")
    return "\n".join(lines)


def run_daily_analysis(dry_run: bool = False, refresh_stats: bool = True) -> dict:
    now_utc = _now_utc()
    date_key = _date_key(now_utc)
    is_sunday = (now_utc.weekday() == 6) or (os.environ.get("FORCE_WEEKLY_TAGS") == "1")
    refresh_err = ""

    if refresh_stats and not dry_run:
        try:
            af.run_week1_cycle(mode="auto", dry_run=False)
        except Exception as exc:
            refresh_err = str(exc)
            print(f"[AI] Stats refresh warning: {refresh_err}")

    snapshot = collect_enriched_metrics(OUT_DIR, now_utc=now_utc)
    metrics_report = load_metrics_report()
    if metrics_report.get("groups"):
        snapshot["metrics_report_groups"] = len(metrics_report["groups"])
        snapshot["metrics_report_summary"] = metrics_report["groups"]
    else:
        print("[AI] metrics_report.json empty or missing; proceeding with enriched snapshot.")
    existing_strat = af.read_json(af.WEEKLY_STRATEGY_PATH) if af.WEEKLY_STRATEGY_PATH.exists() else None
    strat = (
        json.loads(json.dumps(existing_strat))
        if isinstance(existing_strat, dict) and isinstance(existing_strat.get("slots"), dict)
        else af.default_weekly_strategy()
    )
    strat["version"] = af._current_week_version()
    strat["updated_at"] = _iso_utc(now_utc)
    strat["daily_date"] = date_key

    mem = load_memory()
    rollback_notes = _check_auto_rollback(strat, mem, snapshot, now_utc)
    prompt = _build_llm_prompt(snapshot, strat, mem, is_sunday=is_sunday)
    llm_out, model_used = _call_analyst_llm(prompt)
    if llm_out is None:
        llm_out = _heuristic_fallback(snapshot, strat, mem)

    applied_changes = _apply_safe_patches(strat, mem, llm_out, snapshot, now_utc)
    _update_hypotheses_and_proposals(mem, llm_out, now_utc)
    mem["last_daily_run_date"] = date_key
    mem["daily_log"].append({
        "date": date_key,
        "model": model_used,
        "applied": applied_changes,
        "rollbacks": rollback_notes,
        "refresh_err": refresh_err[:120],
        "brief": str(llm_out.get("telegram_brief") or "")[:200],
    })

    tag_summary: dict[str, dict] | None = None
    if not dry_run:
        METRICS_DIR.mkdir(parents=True, exist_ok=True)
        (METRICS_DIR / f"{date_key}.json").write_text(json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        af.STRATEGY_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        (af.STRATEGY_HISTORY_DIR / f"{date_key}.json").write_text(json.dumps(strat, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if is_sunday:
            (af.STRATEGY_HISTORY_DIR / f"{strat['version']}.json").write_text(json.dumps(strat, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            try:
                import tag_research
                legacy_recs = af._collect_slot_records_for_weekly(OUT_DIR)
                sci_recs = [r for r in legacy_recs if r["slot"] == "science_morning"]
                fin_recs = [r for r in legacy_recs if r["slot"] == "finance_midday"]
                tag_summary = {
                    "science": tag_research.update_tag_bank_performance("science", sci_recs),
                    "finance": tag_research.update_tag_bank_performance("finance", fin_recs),
                }
                tag_research.refresh_tag_bank("science")
                tag_research.refresh_tag_bank("finance")
            except Exception as exc:
                print(f"[AI:SundayTags] Warning: {exc}")

        af.WEEKLY_STRATEGY_PATH.parent.mkdir(parents=True, exist_ok=True)
        af.WEEKLY_STRATEGY_PATH.write_text(json.dumps(strat, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        save_memory(mem)

    brief = format_daily_brief(snapshot, mem, applied_changes, rollback_notes, model_used, llm_out, tag_summary, is_sunday, refresh_err)
    print(brief)
    if not dry_run:
        af._send_telegram(brief)
    return {"strategy": strat, "memory": mem, "snapshot": snapshot, "brief": brief}


def handle_tg_ai_command(raw_cmd: str) -> str:
    txt = (raw_cmd or "").strip()
    parts = txt.split(None, 2)
    sub = parts[1].lower() if len(parts) >= 2 else "status"
    arg = parts[2].strip() if len(parts) >= 3 else ""
    mem = load_memory()

    if sub in {"help", "?"}:
        return (
            "AI Analyst commands:\n"
            "ai status\n"
            "ai run\n"
            "ai undo\n"
            "ai lock <rule>\n"
            "ai unlock <number or text>\n"
            "ai note <context>\n"
            "ai approve [PROP-N]\n"
            "ai reject [PROP-N]"
        )

    if sub == "status":
        pending = [p for p in (mem.get("pending_proposals") or []) if p.get("status") == "pending"]
        last_patch = next((p for p in reversed(mem.get("patch_history") or []) if p.get("status") == "applied"), None)
        lines = [
            f"[AI Status] last_run={mem.get('last_daily_run_date') or 'never'}",
            f"Locked rules: {len(mem.get('locked_rules') or [])}",
            f"Notes: {len(mem.get('human_notes') or [])}",
            f"Active hypotheses: {sum(1 for h in (mem.get('hypotheses') or []) if h.get('status') == 'ACTIVE')}",
            f"Last patch: {last_patch['id'] + ' (' + last_patch['slot'] + '/' + last_patch['knob'] + ')' if last_patch else 'none'}",
            f"Pending approvals: {len(pending)}",
        ]
        for p in pending[-3:]:
            lines.append(f"  {p['id']}: {p['title'][:90]}")
        for i, rule in enumerate(mem.get("locked_rules") or [], 1):
            lines.append(f"  lock#{i}: {rule[:90]}")
        return "\n".join(lines)

    if sub == "run":
        run_daily_analysis(dry_run=False, refresh_stats=True)
        return ""

    if sub == "lock":
        if not arg:
            return "Usage: ai lock <rule text>"
        clean = re.sub(r"\s+", " ", arg).strip()[:120]
        if clean not in mem["locked_rules"]:
            mem["locked_rules"].append(clean)
            save_memory(mem)
            if af.WEEKLY_STRATEGY_PATH.exists():
                strat = af.read_json(af.WEEKLY_STRATEGY_PATH)
                if isinstance(strat, dict) and isinstance(strat.get("slots"), dict):
                    for slot in SLOTS:
                        if isinstance(strat["slots"].get(slot), dict):
                            _reapply_locked_rules(strat["slots"][slot], mem["locked_rules"])
                    af.WEEKLY_STRATEGY_PATH.write_text(json.dumps(strat, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return f"Locked rule #{len(mem['locked_rules'])}: {clean}"

    if sub == "unlock":
        if not arg:
            return "Usage: ai unlock <number or substring>"
        rules = list(mem.get("locked_rules") or [])
        removed = None
        if arg.isdigit() and 1 <= int(arg) <= len(rules):
            removed = rules.pop(int(arg) - 1)
        else:
            for i, r in enumerate(rules):
                if arg.lower() in r.lower():
                    removed = rules.pop(i)
                    break
        if removed is None:
            return f"No locked rule matched '{arg}'."
        mem["locked_rules"] = rules
        save_memory(mem)
        return f"Unlocked: {removed}"

    if sub == "note":
        if not arg:
            return "Usage: ai note <context text>"
        mem["human_notes"].append({"at": _iso_utc(), "text": re.sub(r"\s+", " ", arg).strip()[:240]})
        save_memory(mem)
        return "Saved note for tonight's AI analysis."

    if sub == "undo":
        target = next((p for p in reversed(mem.get("patch_history") or []) if p.get("status") == "applied"), None)
        if not target:
            return "No applied AI patch left to undo."
        if af.WEEKLY_STRATEGY_PATH.exists():
            strat = af.read_json(af.WEEKLY_STRATEGY_PATH)
            slot = target.get("slot")
            if isinstance(strat, dict) and isinstance(strat.get("slots"), dict) and slot in strat["slots"] and isinstance(target.get("prev_slot_cfg"), dict):
                strat["slots"][slot] = target["prev_slot_cfg"]
                strat["updated_at"] = _iso_utc()
                af.WEEKLY_STRATEGY_PATH.write_text(json.dumps(strat, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        target["status"] = "reverted_by_human"
        target["rolled_back_at"] = _iso_utc()
        save_memory(mem)
        return f"Reverted {target['id']} on {target.get('slot')}."

    if sub in {"approve", "reject"}:
        pending = [p for p in (mem.get("pending_proposals") or []) if p.get("status") == "pending"]
        if not pending:
            return "No pending AI proposals."
        target = pending[-1]
        if arg:
            match = next((p for p in pending if str(p.get("id") or "").upper() == arg.upper()), None)
            if not match:
                return f"Proposal '{arg}' not found among pending items."
            target = match
        if sub == "reject":
            target["status"] = "rejected"
            save_memory(mem)
            return f"Rejected {target['id']}: {target['title']}"
        target["status"] = "approved"
        action_txt = re.sub(r"\s+", " ", str(target.get("action") or target.get("title"))).strip()[:120]
        if action_txt and action_txt not in mem["locked_rules"]:
            mem["locked_rules"].append(action_txt)
        save_memory(mem)
        return (
            f"Approved {target['id']} and pinned as locked rule: {action_txt}\n"
            "(Note: if this changes slot schedule or GitHub Secrets, toggle that secret in GitHub Settings.)"
        )

    return "Unknown AI command. Send 'ai help' for options."


def load_metrics_report(path: Path | None = None) -> dict:
    """Load compact schema-v2 out/metrics_report.json generated by analytics_feedback.py."""
    p = path or (OUT_DIR / "metrics_report.json")
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception as exc:
            print(f"[AI] Failed to read metrics_report.json: {exc}")
    return {"schema": 2, "groups": {}}

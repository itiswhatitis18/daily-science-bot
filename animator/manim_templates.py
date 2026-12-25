"""Parameterized 1080x1920 ManimCE vector templates driven strictly by sanitized JSON visual_spec.

Uses Text(...) (Pango/Cairo via ManimPango) ONLY — NEVER MathTex/Tex — so CI needs no LaTeX/TeXLive.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from animator.brand_theme import (
    CANVAS_FPS,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DARK_GRID_HEX,
    TEXT_MUTED_HEX,
    TEXT_PRIMARY_HEX,
    get_manim_font_name,
    get_slot_theme,
)

VALID_TEMPLATES = (
    "stat_counter",
    "bar_compare",
    "growth_curve",
    "flow_chain",
    "timeline_steps",
    "callout_diagram",
)

MANIM_RENDER_TIMEOUT_SEC = 120


def _clean_text(val: Any, max_len: int = 36, fallback: str = "") -> str:
    txt = re.sub(r"[\r\n\t]+", " ", str(val if val is not None else "")).strip()
    txt = re.sub(r"[^\w\s.,:%$€£₹+\-→/()!?&'\"#]", "", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    if not txt:
        return fallback
    return txt[:max_len]


def _safe_float(val: Any, fallback: float = 0.0, lo: float = -1e9, hi: float = 1e9) -> float:
    try:
        if isinstance(val, str):
            cleaned = re.sub(r"[^0-9.\-]", "", val)
            if not cleaned or cleaned in {"-", ".", "-."}:
                return fallback
            num = float(cleaned)
        else:
            num = float(val)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(num):
        return fallback
    return max(lo, min(hi, num))


def _fallback_template(slot: str) -> str:
    return "stat_counter" if (slot or "").startswith("finance") else "flow_chain"


def sanitize_visual_spec(raw_spec: Any, slot: str = "science_morning", beat: dict | None = None) -> dict[str, Any]:
    """Validate and strictly clamp a JSON visual_spec into one of the 6 safe Manim templates."""
    theme = get_slot_theme(slot)
    spec = raw_spec if isinstance(raw_spec, dict) else {}
    tmpl = str(spec.get("template") or spec.get("type") or "").strip().lower()
    if tmpl not in VALID_TEMPLATES:
        tmpl = _fallback_template(slot)

    b = beat if isinstance(beat, dict) else {}
    default_title = _clean_text(spec.get("title") or b.get("overlay_pill") or theme["pill"], 38, theme["pill"])
    out: dict[str, Any] = {
        "template": tmpl,
        "title": default_title,
        "subtitle": _clean_text(spec.get("subtitle") or "", 48, ""),
        "pill": _clean_text(theme["pill"], 20, "LAB"),
        "accent": theme["accent"],
        "accent_secondary": theme["accent_secondary"],
        "bg": theme["bg"],
        "surface": theme["surface"],
        "grid": DARK_GRID_HEX,
        "text_primary": TEXT_PRIMARY_HEX,
        "text_muted": TEXT_MUTED_HEX,
        "font": get_manim_font_name(),
    }

    if tmpl == "stat_counter":
        start_v = _safe_float(spec.get("start"), 0.0)
        end_v = _safe_float(spec.get("value", spec.get("end", 100.0)), 100.0)
        if abs(end_v - start_v) < 1e-6:
            end_v = start_v + 1.0 if start_v == 0 else start_v
        out.update({
            "start": start_v,
            "value": end_v,
            "prefix": _clean_text(spec.get("prefix") or "", 6, ""),
            "unit": _clean_text(spec.get("unit") or spec.get("suffix") or "", 12, ""),
            "label": _clean_text(spec.get("label") or default_title, 40, default_title),
            "decimals": int(max(0, min(2, _safe_float(spec.get("decimals"), 0 if abs(end_v) >= 10 else 1, 0, 2)))),
        })

    elif tmpl == "bar_compare":
        raw_items = spec.get("bars") or spec.get("items") or []
        bars = []
        if isinstance(raw_items, list):
            for idx, item in enumerate(raw_items[:5]):
                if isinstance(item, dict):
                    lbl = _clean_text(item.get("label") or f"Item {idx + 1}", 16, f"Item {idx + 1}")
                    val = _safe_float(item.get("value"), 10.0, 0.0, 1e9)
                    hi = bool(item.get("highlight", False))
                    bars.append({"label": lbl, "value": val, "highlight": hi})
        if len(bars) < 2:
            bars = [
                {"label": "Baseline", "value": 40.0, "highlight": False},
                {"label": "Peak", "value": 85.0, "highlight": True},
            ]
        if not any(b_item["highlight"] for b_item in bars):
            max_idx = max(range(len(bars)), key=lambda i: bars[i]["value"])
            bars[max_idx]["highlight"] = True
        out.update({
            "bars": bars,
            "unit": _clean_text(spec.get("unit") or "", 8, ""),
        })

    elif tmpl == "growth_curve":
        raw_pts = spec.get("points") or []
        pts: list[list[float]] = []
        if isinstance(raw_pts, list):
            for idx, pt in enumerate(raw_pts[:10]):
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    pts.append([_safe_float(pt[0], float(idx)), _safe_float(pt[1], float(idx))])
                elif isinstance(pt, (int, float)):
                    pts.append([float(idx), _safe_float(pt, float(idx))])
                elif isinstance(pt, dict):
                    pts.append([_safe_float(pt.get("x"), float(idx)), _safe_float(pt.get("y"), float(idx))])
        if len(pts) < 2:
            pts = [[0.0, 10.0], [1.0, 22.0], [2.0, 41.0], [3.0, 68.0], [4.0, 95.0]]
        # Ensure strictly increasing X so curve draws left-to-right smoothly
        xs = [p[0] for p in pts]
        if any(xs[i] >= xs[i + 1] for i in range(len(xs) - 1)):
            pts = [[float(i), p[1]] for i, p in enumerate(pts)]
        out.update({
            "points": pts,
            "x_label": _clean_text(spec.get("x_label") or "TIME", 18, "TIME"),
            "y_label": _clean_text(spec.get("y_label") or "VALUE", 18, "VALUE"),
            "milestone_label": _clean_text(spec.get("milestone_label") or "KEY SHIFT", 22, "KEY SHIFT"),
        })

    elif tmpl == "flow_chain":
        raw_nodes = spec.get("nodes") or spec.get("steps") or []
        nodes = []
        if isinstance(raw_nodes, list):
            for idx, n in enumerate(raw_nodes[:4]):
                if isinstance(n, dict):
                    nodes.append(_clean_text(n.get("label") or n.get("title") or n.get("text"), 24, f"Step {idx + 1}"))
                else:
                    nodes.append(_clean_text(n, 24, f"Step {idx + 1}"))
        nodes = [n for n in nodes if n]
        if len(nodes) < 3:
            nodes = ["TRIGGER", "MECHANISM", "RESULT"]
        out["nodes"] = nodes[:4]

    elif tmpl == "timeline_steps":
        raw_events = spec.get("events") or spec.get("steps") or []
        events = []
        if isinstance(raw_events, list):
            for idx, ev in enumerate(raw_events[:4]):
                if isinstance(ev, dict):
                    events.append({
                        "marker": _clean_text(ev.get("year") or ev.get("marker") or ev.get("time") or f"T{idx + 1}", 10, f"T{idx + 1}"),
                        "label": _clean_text(ev.get("label") or ev.get("text") or ev.get("title") or f"Event {idx + 1}", 30, f"Event {idx + 1}"),
                    })
                else:
                    events.append({"marker": f"{idx + 1}", "label": _clean_text(ev, 30, f"Event {idx + 1}")})
        if len(events) < 2:
            events = [
                {"marker": "STEP 1", "label": "Initial discovery"},
                {"marker": "STEP 2", "label": "Hidden complication"},
                {"marker": "STEP 3", "label": "Unexpected payoff"},
            ]
        out["events"] = events[:4]

    elif tmpl == "callout_diagram":
        raw_labels = spec.get("labels") or spec.get("callouts") or []
        labels = []
        if isinstance(raw_labels, list):
            for item in raw_labels[:4]:
                if isinstance(item, dict):
                    labels.append(_clean_text(item.get("label") or item.get("text"), 20, ""))
                else:
                    labels.append(_clean_text(item, 20, ""))
        labels = [l for l in labels if l]
        if not labels:
            labels = ["CORE", "SIGNAL", "OUTPUT"]
        out.update({
            "center_label": _clean_text(spec.get("center_label") or spec.get("core") or "CORE", 16, "CORE"),
            "labels": labels[:4],
        })

    return out


_SCENE_SCRIPT = r'''
import json
import os
import math
from manim import *

spec_path = os.environ["MRBOT_SPEC_JSON"]
with open(spec_path, "r", encoding="utf-8") as f:
    SPEC = json.load(f)

config.pixel_width = 1080
config.pixel_height = 1920
config.frame_width = 9.0
config.frame_height = 16.0
config.frame_rate = 30
config.background_color = SPEC["bg"]


class MrBotTemplateScene(Scene):
    def _make_header(self):
        pill_txt = Text(SPEC["pill"], font=SPEC["font"], font_size=28, color=SPEC["bg"], weight=BOLD)
        pill_bg = RoundedRectangle(
            corner_radius=0.25,
            width=max(2.8, pill_txt.width + 0.65),
            height=0.62,
            fill_color=SPEC["accent"],
            fill_opacity=1.0,
            stroke_width=0,
        )
        pill_group = VGroup(pill_bg, pill_txt).move_to([0, 6.4, 0])

        title_txt = Text(SPEC["title"], font=SPEC["font"], font_size=44, color=SPEC["text_primary"], weight=BOLD)
        if title_txt.width > 7.8:
            title_txt.scale_to_fit_width(7.8)
        title_txt.move_to([0, 5.2, 0])

        group = VGroup(pill_group, title_txt)
        if SPEC.get("subtitle"):
            sub_txt = Text(SPEC["subtitle"], font=SPEC["font"], font_size=26, color=SPEC["text_muted"])
            if sub_txt.width > 7.8:
                sub_txt.scale_to_fit_width(7.8)
            sub_txt.next_to(title_txt, DOWN, buff=0.25)
            group.add(sub_txt)
        return group

    def construct(self):
        header = self._make_header()
        self.play(FadeIn(header, shift=DOWN * 0.25), run_time=0.45)

        tmpl = SPEC["template"]
        if tmpl == "stat_counter":
            self._build_stat_counter()
        elif tmpl == "bar_compare":
            self._build_bar_compare()
        elif tmpl == "growth_curve":
            self._build_growth_curve()
        elif tmpl == "flow_chain":
            self._build_flow_chain()
        elif tmpl == "timeline_steps":
            self._build_timeline_steps()
        else:
            self._build_callout_diagram()

        self.wait(0.8)

    def _build_stat_counter(self):
        card = RoundedRectangle(
            corner_radius=0.35, width=7.6, height=4.8,
            fill_color=SPEC["surface"], fill_opacity=0.95,
            stroke_color=SPEC["accent"], stroke_width=4,
        ).move_to([0, 0.3, 0])
        lbl = Text(SPEC["label"], font=SPEC["font"], font_size=34, color=SPEC["text_muted"])
        if lbl.width > 6.8:
            lbl.scale_to_fit_width(6.8)
        lbl.move_to([0, -1.1, 0])
        self.play(Create(card), FadeIn(lbl), run_time=0.5)

        tracker = ValueTracker(SPEC["start"])
        dec = int(SPEC.get("decimals", 0))
        prefix = SPEC.get("prefix", "")
        unit = SPEC.get("unit", "")

        def fmt_num(v):
            if dec == 0:
                s = f"{int(round(v)):,}"
            else:
                s = f"{v:,.{dec}f}"
            return f"{prefix}{s}{(' ' + unit) if unit else ''}"

        num_mob = always_redraw(
            lambda: Text(
                fmt_num(tracker.get_value()),
                font=SPEC["font"],
                font_size=88,
                color=SPEC["accent"],
                weight=BOLD,
            ).move_to([0, 0.55, 0])
        )
        self.add(num_mob)
        self.play(tracker.animate.set_value(SPEC["value"]), run_time=1.35, rate_func=smooth)
        self.play(Indicate(card, color=SPEC["accent_secondary"], scale_factor=1.02), run_time=0.35)

    def _build_bar_compare(self):
        bars = SPEC["bars"]
        n = len(bars)
        max_v = max([b["value"] for b in bars] + [1.0])
        unit = SPEC.get("unit", "")

        base_y = -2.4
        max_h = 5.4
        total_w = 7.4
        slot_w = total_w / n
        bar_w = min(1.25, slot_w * 0.62)

        baseline = Line([-4.0, base_y, 0], [4.0, base_y, 0], color=SPEC["grid"], stroke_width=4)
        self.play(Create(baseline), run_time=0.35)

        bar_mobs = VGroup()
        lbl_mobs = VGroup()
        for i, b in enumerate(bars):
            cx = -total_w / 2 + slot_w * (i + 0.5)
            h = max(0.25, (b["value"] / max_v) * max_h)
            col = SPEC["accent"] if b.get("highlight") else SPEC["accent_secondary"]
            rect = RoundedRectangle(
                corner_radius=0.12, width=bar_w, height=h,
                fill_color=col, fill_opacity=0.92 if b.get("highlight") else 0.65,
                stroke_width=0,
            )
            rect.move_to([cx, base_y + h / 2, 0])

            lbl = Text(b["label"], font=SPEC["font"], font_size=24, color=SPEC["text_muted"])
            if lbl.width > slot_w * 0.9:
                lbl.scale_to_fit_width(slot_w * 0.9)
            lbl.move_to([cx, base_y - 0.45, 0])

            val_str = f"{b['value']:g}{unit}"
            val_txt = Text(val_str, font=SPEC["font"], font_size=28, color=SPEC["text_primary"], weight=BOLD)
            if val_txt.width > slot_w * 0.92:
                val_txt.scale_to_fit_width(slot_w * 0.92)
            val_txt.move_to([cx, base_y + h + 0.38, 0])

            bar_mobs.add(rect)
            lbl_mobs.add(VGroup(lbl, val_txt))

        self.play(
            LaggedStart(*[GrowFromEdge(m, DOWN) for m in bar_mobs], lag_ratio=0.15),
            run_time=1.2,
        )
        self.play(FadeIn(lbl_mobs, shift=UP * 0.15), run_time=0.5)

    def _build_growth_curve(self):
        pts = SPEC["points"]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        x_min, x_max = min(xs), max(xs)
        y_min, y_max = min(ys), max(ys)
        if abs(x_max - x_min) < 1e-6:
            x_max = x_min + 1.0
        if abs(y_max - y_min) < 1e-6:
            y_max = y_min + 1.0

        axes = Axes(
            x_range=[x_min, x_max, (x_max - x_min) / 4.0],
            y_range=[y_min, y_max + (y_max - y_min) * 0.12, (y_max - y_min) / 4.0],
            x_length=7.2,
            y_length=5.6,
            tips=False,
            axis_config={"color": SPEC["grid"], "stroke_width": 4},
        ).move_to([0, 0.3, 0])

        x_lbl = Text(SPEC["x_label"], font=SPEC["font"], font_size=24, color=SPEC["text_muted"]).next_to(axes, DOWN, buff=0.35)
        y_lbl = Text(SPEC["y_label"], font=SPEC["font"], font_size=24, color=SPEC["text_muted"]).next_to(axes, UP, buff=0.25).align_to(axes, LEFT)
        self.play(Create(axes), FadeIn(x_lbl), FadeIn(y_lbl), run_time=0.5)

        coords = [axes.c2p(x, y) for x, y in pts]
        curve = VMobject(color=SPEC["accent"], stroke_width=7)
        curve.set_points_smoothly(coords)
        self.play(Create(curve), run_time=1.35, rate_func=smooth)

        end_dot = Dot(coords[-1], radius=0.16, color=SPEC["accent_secondary"])
        ms_lbl = Text(SPEC["milestone_label"], font=SPEC["font"], font_size=26, color=SPEC["accent_secondary"], weight=BOLD)
        if ms_lbl.width > 4.2:
            ms_lbl.scale_to_fit_width(4.2)
        ms_lbl.next_to(end_dot, UL, buff=0.2)
        self.play(FadeIn(end_dot, scale=0.5), FadeIn(ms_lbl), run_time=0.45)

    def _build_flow_chain(self):
        nodes = SPEC["nodes"]
        n = len(nodes)
        gap = 2.15 if n <= 3 else 1.85
        top_y = (n - 1) * gap / 2.0 + 0.1

        node_groups = []
        arrows = []
        for i, text_val in enumerate(nodes):
            cy = top_y - i * gap
            box = RoundedRectangle(
                corner_radius=0.22, width=7.0, height=1.18,
                fill_color=SPEC["surface"], fill_opacity=0.95,
                stroke_color=SPEC["accent"] if i == n - 1 else SPEC["accent_secondary"],
                stroke_width=4,
            ).move_to([0, cy, 0])
            txt = Text(text_val, font=SPEC["font"], font_size=34, color=SPEC["text_primary"], weight=BOLD)
            if txt.width > 6.3:
                txt.scale_to_fit_width(6.3)
            txt.move_to(box.get_center())
            node_groups.append(VGroup(box, txt))
            if i < n - 1:
                arr = Arrow(
                    [0, cy - 0.62, 0], [0, cy - gap + 0.62, 0],
                    buff=0, color=SPEC["accent"], stroke_width=5, max_tip_length_to_length_ratio=0.35,
                )
                arrows.append(arr)

        for i, ng in enumerate(node_groups):
            self.play(FadeIn(ng, shift=UP * 0.2), run_time=0.42)
            if i < len(arrows):
                self.play(GrowArrow(arrows[i]), run_time=0.28)

    def _build_timeline_steps(self):
        events = SPEC["events"]
        n = len(events)
        gap = 1.95
        top_y = (n - 1) * gap / 2.0 + 0.2

        rail = Line([-2.5, top_y + 0.4, 0], [-2.5, top_y - (n - 1) * gap - 0.4, 0], color=SPEC["grid"], stroke_width=6)
        self.play(Create(rail), run_time=0.35)

        for i, ev in enumerate(events):
            cy = top_y - i * gap
            pin = Dot([-2.5, cy, 0], radius=0.18, color=SPEC["accent"])
            marker = Text(ev["marker"], font=SPEC["font"], font_size=26, color=SPEC["accent_secondary"], weight=BOLD)
            marker.next_to(pin, LEFT, buff=0.22)
            card = RoundedRectangle(
                corner_radius=0.18, width=5.6, height=1.1,
                fill_color=SPEC["surface"], fill_opacity=0.95,
                stroke_color=SPEC["grid"], stroke_width=3,
            ).move_to([0.9, cy, 0])
            lbl = Text(ev["label"], font=SPEC["font"], font_size=28, color=SPEC["text_primary"])
            if lbl.width > 5.0:
                lbl.scale_to_fit_width(5.0)
            lbl.move_to(card.get_center())
            self.play(FadeIn(pin, scale=0.4), FadeIn(marker), FadeIn(card, shift=RIGHT * 0.2), FadeIn(lbl), run_time=0.48)

    def _build_callout_diagram(self):
        center = Circle(radius=1.25, fill_color=SPEC["surface"], fill_opacity=0.95, stroke_color=SPEC["accent"], stroke_width=6).move_to([0, 0.2, 0])
        c_lbl = Text(SPEC["center_label"], font=SPEC["font"], font_size=34, color=SPEC["text_primary"], weight=BOLD)
        if c_lbl.width > 2.1:
            c_lbl.scale_to_fit_width(2.1)
        c_lbl.move_to(center.get_center())
        self.play(Create(center), FadeIn(c_lbl), run_time=0.5)

        labels = SPEC["labels"]
        n = len(labels)
        angles = [math.pi / 2 + (2 * math.pi * i / n) for i in range(n)]
        callouts = VGroup()
        for ang, text_val in zip(angles, labels):
            p_in = center.get_center() + np.array([math.cos(ang) * 1.3, math.sin(ang) * 1.3, 0])
            p_out = center.get_center() + np.array([math.cos(ang) * 2.85, math.sin(ang) * 2.85, 0])
            spoke = Line(p_in, p_out, color=SPEC["accent_secondary"], stroke_width=4)
            tag_txt = Text(text_val, font=SPEC["font"], font_size=26, color=SPEC["text_primary"], weight=BOLD)
            if tag_txt.width > 2.4:
                tag_txt.scale_to_fit_width(2.4)
            tag_bg = RoundedRectangle(
                corner_radius=0.14, width=max(1.8, tag_txt.width + 0.45), height=0.68,
                fill_color=SPEC["surface"], fill_opacity=0.95,
                stroke_color=SPEC["accent_secondary"], stroke_width=3,
            ).move_to(p_out)
            tag_txt.move_to(tag_bg.get_center())
            callouts.add(VGroup(spoke, tag_bg, tag_txt))

        self.play(LaggedStart(*[FadeIn(c, scale=0.8) for c in callouts], lag_ratio=0.18), run_time=1.0)
        pulse = Circle(radius=1.25, stroke_color=SPEC["accent"], stroke_width=4).move_to(center.get_center())
        self.play(pulse.animate.scale(1.65).set_stroke(opacity=0), run_time=0.65)
'''


def _fit_duration_ffmpeg(src_mp4: Path, out_mp4: Path, duration_sec: float) -> bool:
    """Trim or tpad-clone last frame so Manim clip matches beat audio duration exactly (1080x1920 CFR 30 yuv420p)."""
    target_d = max(0.5, float(duration_sec))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-i", str(src_mp4),
        "-vf", f"scale={CANVAS_WIDTH}:{CANVAS_HEIGHT}:force_original_aspect_ratio=decrease,"
               f"pad={CANVAS_WIDTH}:{CANVAS_HEIGHT}:(ow-iw)/2:(oh-ih)/2,"
               f"tpad=stop_mode=clone:stop_duration={target_d:.3f},setsar=1,fps={CANVAS_FPS},format=yuv420p",
        "-t", f"{target_d:.3f}",
        "-fps_mode", "cfr", "-r", str(CANVAS_FPS), "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-an",
        str(out_mp4),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=90)
    return res.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 10_000


def render_manim_beat(
    slot: str,
    beat: dict,
    duration_sec: float,
    out_mp4: Path,
    timeout_sec: int = MANIM_RENDER_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Render a single beat using ManimCE parameterized templates. Returns {ok, engine, path, error}."""
    spec = sanitize_visual_spec(beat.get("visual_spec"), slot=slot, beat=beat)
    if shutil.which("manim") is None:
        return {"ok": False, "engine": f"manim:{spec['template']}", "path": "", "error": "manim CLI not installed"}

    tmp_dir = Path(tempfile.mkdtemp(prefix="mrbot_manim_"))
    try:
        scene_py = tmp_dir / "scene.py"
        spec_json = tmp_dir / "spec.json"
        media_dir = tmp_dir / "media"
        scene_py.write_text(_SCENE_SCRIPT, encoding="utf-8")
        spec_json.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")

        env = dict(os.environ)
        env["MRBOT_SPEC_JSON"] = str(spec_json)
        cmd = [
            sys.executable, "-m", "manim",
            "-ql",
            "--disable_caching",
            "--media_dir", str(media_dir),
            "-o", "beat.mp4",
            str(scene_py),
            "MrBotTemplateScene",
        ]
        res = subprocess.run(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_sec,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "manim failed")[-300:]
            return {"ok": False, "engine": f"manim:{spec['template']}", "path": "", "error": err}

        cands = list(media_dir.rglob("beat.mp4"))
        if not cands:
            return {"ok": False, "engine": f"manim:{spec['template']}", "path": "", "error": "manim output mp4 not found"}

        raw_mp4 = cands[0]
        if not _fit_duration_ffmpeg(raw_mp4, out_mp4, duration_sec):
            return {"ok": False, "engine": f"manim:{spec['template']}", "path": "", "error": "ffmpeg duration fit failed"}

        return {"ok": True, "engine": f"manim:{spec['template']}", "path": str(out_mp4), "error": ""}
    except subprocess.TimeoutExpired:
        return {"ok": False, "engine": f"manim:{spec['template']}", "path": "", "error": f"manim timed out after {timeout_sec}s"}
    except Exception as exc:
        return {"ok": False, "engine": f"manim:{spec['template']}", "path": "", "error": str(exc)[:300]}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

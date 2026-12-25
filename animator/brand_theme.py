"""Shared single-channel visual DNA & slot theme configs for Mr.bot animated shows."""
from __future__ import annotations

import os
from pathlib import Path

CANVAS_WIDTH = 1080
CANVAS_HEIGHT = 1920
CANVAS_FPS = 30
TARGET_LOUDNESS_MIN_DB = -19.0
TARGET_LOUDNESS_MAX_DB = -16.0

# Shared dark canvas + typography DNA across all 3 daily shows
DARK_BG_HEX = "#0A0F1E"
DARK_SURFACE_HEX = "#111A30"
DARK_GRID_HEX = "#1E2D4A"
TEXT_PRIMARY_HEX = "#F4F7FC"
TEXT_MUTED_HEX = "#9BAAC6"

SUBTITLE_STYLE = {
    "font_size": 68,
    "primary_ass": "&H00FFFFFF",
    "outline_ass": "&H00000000",
    "back_ass": "&H90000000",
    "margin_v": 460,
}

SLOT_THEMES: dict[str, dict[str, str]] = {
    "science_morning": {
        "pill": "MORNING LAB",
        "accent": "#19E6FF",
        "accent_secondary": "#5AEBFF",
        "accent_ass": "&H00FFE619",  # BGR for #19E6FF
        "bg": DARK_BG_HEX,
        "surface": DARK_SURFACE_HEX,
        "playlist_env": "YT_PLAYLIST_SCIENCE",
    },
    "finance_midday": {
        "pill": "MIDDAY MONEY",
        "accent": "#FFB703",
        "accent_secondary": "#10B981",
        "accent_ass": "&H0003B7FF",  # BGR for #FFB703
        "bg": DARK_BG_HEX,
        "surface": DARK_SURFACE_HEX,
        "playlist_env": "YT_PLAYLIST_FINANCE",
    },
    "night_series": {
        "pill": "EVENING SERIES",
        "accent": "#EF4444",
        "accent_secondary": "#FFB703",
        "accent_ass": "&H004444EF",  # BGR for #EF4444
        "bg": "#0B132B",
        "surface": "#141D38",
        "playlist_env": "YT_PLAYLIST_SERIES",
    },
}


def get_channel_brand_name() -> str:
    """Read optional umbrella channel name from CHANNEL_BRAND_NAME (default: Mr.bot)."""
    return (os.environ.get("CHANNEL_BRAND_NAME") or "Mr.bot").strip() or "Mr.bot"


def get_slot_theme(slot: str) -> dict[str, str]:
    """Return unified visual theme for a slot (defaults to science_morning)."""
    key = (slot or "science_morning").strip().lower()
    if key == "science_midday":
        key = "science_morning"
    base = dict(SLOT_THEMES.get(key) or SLOT_THEMES["science_morning"])
    base["slot"] = key
    base["brand_name"] = get_channel_brand_name()
    return base


def find_font_file(bold: bool = True) -> str | None:
    """Return a usable TTF font path compatible with Linux Noto/DejaVu and Windows fallback."""
    candidates = (
        [
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/segoeuib.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/segoeui.ttf",
        ]
    )
    for fp in candidates:
        if Path(fp).exists():
            return fp
    return None


def get_manim_font_name() -> str:
    """Return a Pango-friendly font family name available on Ubuntu CI and Windows."""
    if os.name == "nt":
        return "Arial"
    for fp, fam in (
        ("/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf", "Noto Sans"),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "DejaVu Sans"),
        ("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf", "Liberation Sans"),
    ):
        if Path(fp).exists():
            return fam
    return "DejaVu Sans"

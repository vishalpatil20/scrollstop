#!/usr/bin/env python3
"""
ScrollStop AutoPilot — Automated Viral Video Discovery, Clipping & US/UK Prime-Time Scheduling
==============================================================================================
1. Searches YouTube via yt-dlp for fresh, high-view 7-25 min English videos matching your topics
   (skipping any video already clipped in data/autopilot_history.json).
2. Runs the full ScrollStop pipeline:
   yt-dlp + SRT cleanup -> AutoClip (top 3 clips) -> AI SEO hashtags/tags -> ScrollStop top banner.
3. Uploads and schedules the 3 Shorts natively on YouTube for US/UK prime-time slots:
   - Slot 1: 18:30 IST (08:00 EST / 13:00 UK)
   - Slot 2: 22:30 IST (12:00 EST / 17:00 UK)
   - Slot 3: 03:30 IST next day (17:00 EST / 22:00 UK)
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from pathlib import Path
from typing import Any

import pipeline

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
HISTORY_FILE = DATA_DIR / "autopilot_history.json"
CONFIG_FILE = DATA_DIR / "autopilot_config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "interval_hours": 24,       # 24 or 48
    "run_time_ist": "15:00",    # 3:00 PM IST (prepares clips before 6:30 PM IST US/UK slot #1)
    "max_clips": 3,
    "auto_upload": True,
    "visibility": "public",     # Note: unverified Google OAuth apps still upload as private until verified
    "queries": [
        "viral podcast interview highlights",
        "trending tech review",
        "best gaming stream moments",
    ],
    "min_duration_sec": 420,    # 7 min
    "max_duration_sec": 1500,   # 25 min
    "min_views": 50000,
    "last_run_iso": None,
    "last_video_id": None,
    "last_video_title": None,
    "last_status": "idle",
}

# Optimal US + UK Shorts scrolling windows (in IST, UTC+05:30)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
PRIME_TIME_SLOTS_IST = [
    (18, 30),  # 6:30 PM IST -> 8:00 AM EST / 1:00 PM UK (UK lunch + US morning)
    (22, 30),  # 10:30 PM IST -> 12:00 PM EST / 5:00 PM UK (US lunch + UK evening)
    (3, 30),   # 3:30 AM IST next day -> 5:00 PM EST / 10:00 PM UK (US peak evening)
]


def load_config() -> dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_FILE.is_file():
        save_config(DEFAULT_CONFIG)
        return dict(DEFAULT_CONFIG)
    try:
        saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        merged = dict(DEFAULT_CONFIG)
        merged.update(saved)
        return merged
    except Exception:
        return dict(DEFAULT_CONFIG)


def save_config(cfg: dict[str, Any]) -> dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    return cfg


def load_history() -> list[dict[str, Any]]:
    if not HISTORY_FILE.is_file():
        return []
    try:
        return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def record_history(entry: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    hist = load_history()
    hist.insert(0, entry)
    HISTORY_FILE.write_text(json.dumps(hist[:200], indent=2, ensure_ascii=False), encoding="utf-8")


def already_processed_ids() -> set[str]:
    ids = {item.get("video_id", "") for item in load_history()}
    clips_dir = ROOT_DIR / "workspace" / "clips"
    if clips_dir.exists():
        for d in clips_dir.iterdir():
            if d.is_dir():
                ids.add(d.name)
    return {i for i in ids if i}


def compute_prime_time_slots_utc(count: int) -> list[str]:
    """Return `count` upcoming US/UK prime-time UTC ISO timestamps (at least 30 mins in the future)."""
    now_ist = dt.datetime.now(IST)
    min_allowed = now_ist + dt.timedelta(minutes=30)
    slots: list[dt.datetime] = []
    day_offset = 0
    while len(slots) < count:
        base_date = (now_ist + dt.timedelta(days=day_offset)).date()
        for hour, minute in sorted(PRIME_TIME_SLOTS_IST):
            cand = dt.datetime(base_date.year, base_date.month, base_date.day, hour, minute, tzinfo=IST)
            if cand >= min_allowed and cand not in slots:
                slots.append(cand)
        day_offset += 1
    slots.sort()
    return [s.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for s in slots[:count]]


def discover_viral_video(cfg: dict[str, Any]) -> dict[str, Any]:
    """Search YouTube with yt-dlp and pick the best unseen viral video matching constraints."""
    yt_dlp = pipeline.get_bin("yt-dlp")
    seen = already_processed_ids()
    queries = cfg.get("queries") or DEFAULT_CONFIG["queries"]
    min_dur = int(cfg.get("min_duration_sec", 420))
    max_dur = int(cfg.get("max_duration_sec", 1500))
    min_views = int(cfg.get("min_views", 50000))

    candidates: list[dict[str, Any]] = []
    for q in queries:
        q = str(q).strip()
        if not q:
            continue
        cmd = [yt_dlp, f"ytsearch10:{q}", "--flat-playlist", "--dump-json"]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=45)
        for line in proc.stdout.splitlines():
            try:
                d = json.loads(line)
            except Exception:
                continue
            vid = d.get("id")
            dur = d.get("duration") or 0
            views = d.get("view_count") or 0
            if not vid or vid in seen:
                continue
            if min_dur <= dur <= max_dur and views >= min_views:
                candidates.append({
                    "video_id": vid,
                    "title": d.get("title", vid),
                    "channel": d.get("channel", ""),
                    "duration": dur,
                    "views": views,
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "query": q,
                })

    if not candidates:
        raise RuntimeError(
            "No new viral videos matched your AutoPilot filters (7-25 min, 50K+ views). "
            "Try adding broader topics in AutoPilot settings."
        )

    # Pick the highest-view unseen video
    candidates.sort(key=lambda c: c["views"], reverse=True)
    return candidates[0]


def is_due_now(cfg: dict[str, Any]) -> bool:
    """Check if AutoPilot should fire now based on run_time_ist and interval_hours."""
    if not cfg.get("enabled"):
        return False
    now_ist = dt.datetime.now(IST)
    try:
        hh, mm = [int(x) for x in str(cfg.get("run_time_ist", "15:00")).split(":")]
    except Exception:
        hh, mm = 15, 0

    target_today = now_ist.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if now_ist < target_today:
        return False

    last_iso = cfg.get("last_run_iso")
    if not last_iso:
        return True
    try:
        last_dt = dt.datetime.fromisoformat(last_iso)
        elapsed_hours = (dt.datetime.now(dt.timezone.utc) - last_dt.astimezone(dt.timezone.utc)).total_seconds() / 3600.0
        interval = max(1, int(cfg.get("interval_hours", 24)))
        # Trigger once we're within 1 hour of the configured interval (e.g. >= 23h for 24h schedule)
        return elapsed_hours >= (interval - 1)
    except Exception:
        return True

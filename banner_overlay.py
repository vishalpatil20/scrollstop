#!/usr/bin/env python3
"""
Top Banner Overlay Renderer for ClipStudio
==========================================
Renders a crisp, viral-style ScrollStop top banner (brand badge + hook headline)
as a transparent PNG matched to the clip's exact resolution, then composites it
onto the video with FFmpeg. Always preserves a clean *_raw.mp4 backup so you can
re-apply or change the banner text without double-overlaying.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT_BOLD = "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"
if not Path(FONT_REG).exists():
    FONT_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

WHITE = (250, 250, 252, 255)
RED = (239, 45, 45, 255)
CARD_BG = (14, 16, 24, 215)
CARD_BORDER = (255, 255, 255, 42)


def probe_video_size(video_path: Path) -> tuple[int, int]:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-of", "json",
        str(video_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    streams = json.loads(proc.stdout).get("streams", [])
    if not streams:
        return 1080, 1920
    return int(streams[0]["width"]), int(streams[0]["height"])


def wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: int, max_lines: int = 2) -> list[str]:
    clean = text.replace("#Shorts", "").replace("#shorts", "").strip()
    words = clean.split()
    lines: list[str] = []
    cur = ""
    for w in words:
        test = f"{cur} {w}".strip()
        bbox = draw.textbbox((0, 0), test, font=font)
        if bbox[2] - bbox[0] <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
            if len(lines) >= max_lines:
                cur = ""
                break
            cur = w
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if lines:
        last = lines[-1]
        while draw.textbbox((0, 0), last, font=font)[2] > max_w and len(last) > 4:
            last = last[:-2].rstrip() + "…"
        lines[-1] = last
    return lines or [clean[:40]]


def render_banner_png(
    width: int,
    height: int,
    headline: str,
    brand_name: str = "SCROLLSTOP",
    out_png: Path | None = None,
) -> Path:
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # Scale relative to 1080px reference width
    sc = width / 1080.0
    pad_x = int(46 * sc)
    top_y = int(175 * sc)  # Sweet spot in upper letterbox, well clear of phone status bar
    card_w = width - 2 * pad_x

    f_brand = ImageFont.truetype(FONT_BOLD, max(16, int(30 * sc)))
    f_hook = ImageFont.truetype(FONT_BOLD, max(20, int(44 * sc)))

    inner_pad_x = int(34 * sc)
    lines = wrap_text(d, headline, f_hook, card_w - 2 * inner_pad_x, max_lines=2)

    line_h = int(54 * sc)
    brand_row_h = int(46 * sc)
    card_h = int(28 * sc) + brand_row_h + int(10 * sc) + len(lines) * line_h + int(28 * sc)

    # Rounded dark glass card
    radius = int(24 * sc)
    d.rounded_rectangle(
        [pad_x, top_y, pad_x + card_w, top_y + card_h],
        radius=radius,
        fill=CARD_BG,
        outline=CARD_BORDER,
        width=max(2, int(2 * sc)),
    )

    # Crisp red top accent strip inside card
    bar_h = max(5, int(7 * sc))
    d.rounded_rectangle(
        [pad_x + int(24 * sc), top_y, pad_x + card_w - int(24 * sc), top_y + bar_h],
        radius=bar_h // 2,
        fill=RED,
    )

    # Mini Play + Stop icon + Brand Name centered on row 1
    brand_upper = (brand_name or "SCROLLSTOP").strip().upper()
    icon_h = int(26 * sc)
    icon_w = int(28 * sc)
    gap = int(12 * sc)

    if brand_upper == "SCROLLSTOP":
        b1 = d.textbbox((0, 0), "SCROLL", font=f_brand)
        b2 = d.textbbox((0, 0), "STOP", font=f_brand)
        tw1, tw2 = b1[2] - b1[0], b2[2] - b2[0]
        total_bw = icon_w + gap + tw1 + tw2
    else:
        bt = d.textbbox((0, 0), brand_upper, font=f_brand)
        tw1, tw2 = bt[2] - bt[0], 0
        total_bw = icon_w + gap + tw1

    bx = (width - total_bw) / 2
    by = top_y + int(24 * sc)

    # Play triangle + red stop bar
    tri = [
        (bx, by + int(4 * sc)),
        (bx + int(17 * sc), by + int(4 * sc) + icon_h / 2),
        (bx, by + int(4 * sc) + icon_h),
    ]
    d.polygon(tri, fill=WHITE)
    d.rounded_rectangle(
        [bx + int(20 * sc), by + int(4 * sc), bx + int(27 * sc), by + int(4 * sc) + icon_h],
        radius=max(2, int(2 * sc)),
        fill=RED,
    )

    tx = bx + icon_w + gap
    if brand_upper == "SCROLLSTOP":
        d.text((tx, by), "SCROLL", font=f_brand, fill=WHITE)
        d.text((tx + tw1, by), "STOP", font=f_brand, fill=RED)
    else:
        d.text((tx, by), brand_upper, font=f_brand, fill=WHITE)

    # Hook headline lines centered below brand row
    hy = by + brand_row_h + int(8 * sc)
    for line in lines:
        lb = d.textbbox((0, 0), line, font=f_hook)
        lw = lb[2] - lb[0]
        d.text(((width - lw) / 2, hy), line, font=f_hook, fill=WHITE)
        hy += line_h

    if out_png is None:
        tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        out_png = Path(tmp.name)
        tmp.close()
    img.save(out_png)
    return out_png


import threading
import uuid

_BANNER_LOCK = threading.Lock()


def apply_top_banner(
    video_path: Path,
    headline: str,
    brand_name: str = "SCROLLSTOP",
    duration_sec: float = 0.0,
) -> Path:
    """
    Overlay the ScrollStop top banner onto `video_path` in-place.
    Saves the original clean file as `<stem>_raw.mp4` on first run so re-applying
    never stacks banners on top of each other.
    """
    with _BANNER_LOCK:
        video_path = Path(video_path).resolve()
        raw_backup = video_path.with_name(f"{video_path.stem}_raw{video_path.suffix}")
        if not raw_backup.exists():
            shutil.copy2(video_path, raw_backup)

        width, height = probe_video_size(raw_backup)
        overlay_png = render_banner_png(width, height, headline=headline, brand_name=brand_name)

        tmp_out = video_path.with_name(f"{video_path.stem}_banner_{uuid.uuid4().hex[:6]}{video_path.suffix}")
        try:
            if duration_sec and duration_sec > 0:
                filt = f"[0:v][1:v]overlay=0:0:enable='between(t,0,{duration_sec})'[v]"
            else:
                filt = "[0:v][1:v]overlay=0:0[v]"

            cmd = [
                "ffmpeg",
                "-y",
                "-i", str(raw_backup),
                "-i", str(overlay_png),
                "-filter_complex", filt,
                "-map", "[v]",
                "-map", "0:a?",
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "20",
                "-pix_fmt", "yuv420p",
                "-c:a", "copy",
                "-movflags", "+faststart",
                str(tmp_out),
            ]
            subprocess.run(cmd, capture_output=True, text=True, check=True)
            shutil.move(str(tmp_out), str(video_path))
        finally:
            if overlay_png.exists():
                overlay_png.unlink()
            if tmp_out.exists():
                tmp_out.unlink()

        return video_path

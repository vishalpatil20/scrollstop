#!/usr/bin/env python3
"""
End-to-End YouTube Clipping Pipeline
====================================
Connects three open-source tools into a single workflow:
  1. yt-dlp     -> Downloads source YouTube video + subtitles
  2. autoclip   -> Uses AI to find viral moments, reframe to 9:16, burn captions
  3. postiz-app -> Uploads & schedules/publishes clips to YouTube Shorts via Postiz API

Usage:
  # Check setup & connected tools
  .venv/bin/python setup_check.py

  # List connected Postiz channels (to get your YouTube integration ID)
  .venv/bin/python pipeline.py list-channels

  # Full pipeline: download -> AI clip -> upload to Postiz (as drafts by default)
  .venv/bin/python pipeline.py run "https://www.youtube.com/watch?v=VIDEO_ID"

  # Generate clips only (without uploading to Postiz yet)
  .venv/bin/python pipeline.py run "https://www.youtube.com/watch?v=VIDEO_ID" --clip-only

  # Schedule clips every 6 hours to YouTube as public
  .venv/bin/python pipeline.py run "https://www.youtube.com/watch?v=VIDEO_ID" --mode schedule --interval-hours 6 --visibility public

  # Publish clips from an existing manifest.json
  .venv/bin/python pipeline.py publish workspace/clips/<video_id>/manifest.json --mode draft
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent
VENV_BIN = ROOT_DIR / ".venv" / "bin"
WORKSPACE_DIR = ROOT_DIR / "workspace"
DOWNLOADS_DIR = WORKSPACE_DIR / "downloads"
CLIPS_DIR = WORKSPACE_DIR / "clips"


def sanitize_srt(srt_path: Path) -> Path:
    """Strip HTML/WebVTT tags (e.g. <b>, <i>, <c>) and zero-width chars from SRT subtitles."""
    raw = srt_path.read_text(encoding="utf-8", errors="replace")
    cleaned_lines = []
    for line in raw.splitlines():
        if "-->" in line or line.strip().isdigit():
            cleaned_lines.append(line.strip())
            continue
        txt = re.sub(r"<[^>]+>", "", line)
        txt = html.unescape(txt)
        txt = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", txt)
        txt = re.sub(r"[ \t]{2,}", " ", txt).strip()
        cleaned_lines.append(txt)
    srt_path.write_text("\n".join(cleaned_lines) + "\n", encoding="utf-8")
    return srt_path


def _srt_ts_to_sec(ts: str) -> float:
    h, m, rest = ts.strip().split(":")
    s, ms = rest.replace(".", ",").split(",")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def _sec_to_srt_ts(sec: float) -> str:
    sec = max(0.0, sec)
    ms = int(round((sec - int(sec)) * 1000))
    total = int(sec)
    if ms >= 1000:
        total += 1
        ms -= 1000
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_hhmmss(sec: float) -> str:
    total = max(0, int(sec))
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def pick_best_window(meta: dict[str, Any], srt_path: Path | None, window_sec: int = 1800) -> tuple[float, float, str]:
    """
    Automatically pick the highest-energy 30-min window from a long (>45 min) video/livestream:
      1. YouTube 'Most Replayed' heatmap peak (if available).
      2. Highest-hype/dialogue-density 30-min window from the SRT transcript.
      3. Fallback: 25% into the stream (skips slow intro).
    """
    dur = float(meta.get("duration") or 0)
    if dur <= window_sec:
        return 0.0, dur, "full video"

    # 1. YouTube Most Replayed heatmap
    hm = meta.get("heatmap") or []
    if hm:
        peak = max(hm, key=lambda x: float(x.get("value") or 0.0))
        mid = (float(peak.get("start_time", 0)) + float(peak.get("end_time", 0))) / 2.0
        start = max(0.0, min(dur - window_sec, mid - window_sec / 2.0))
        return start, start + window_sec, "YouTube Most Replayed peak"

    # 2. Transcript energy/density scan (5-minute step across the stream)
    if srt_path and srt_path.is_file():
        cues: list[tuple[float, str]] = []
        blocks = srt_path.read_text(encoding="utf-8", errors="replace").split("\n\n")
        for blk in blocks:
            lines = [l.strip() for l in blk.splitlines() if l.strip()]
            if len(lines) >= 3 and "-->" in lines[1]:
                try:
                    t0 = _srt_ts_to_sec(lines[1].split("-->")[0])
                    text = " ".join(lines[2:])
                    cues.append((t0, text))
                except Exception:
                    continue
        if cues:
            hype_words = ("bro", "what", "wait", "no way", "crazy", "omg", "oh my", "yo", "insane", "holy", "wtf", "stop")
            best_score = -1.0
            best_start = min(900.0, max(0.0, dur - window_sec))
            step = 300  # 5-min stride
            # Skip first 10 mins of stream setup when possible
            first_start = 600 if dur > window_sec + 900 else 0
            for s0 in range(first_start, max(first_start + 1, int(dur - window_sec) + 1), step):
                s1 = s0 + window_sec
                score = 0.0
                for t0, txt in cues:
                    if s0 <= t0 <= s1:
                        low = txt.lower()
                        score += len(low.split())
                        score += low.count("!") * 6 + low.count("?") * 3
                        for hw in hype_words:
                            if hw in low:
                                score += 5
                if score > best_score:
                    best_score = score
                    best_start = float(s0)
            return best_start, min(dur, best_start + window_sec), "highest-energy transcript window"

    # 3. Fallback: start 25% into the stream
    start = max(0.0, min(dur - window_sec, dur * 0.25))
    return start, start + window_sec, "mid-stream default window"


def slice_srt(srt_path: Path, start_sec: float, end_sec: float) -> Path:
    """Keep only SRT cues within [start_sec, end_sec] and shift timestamps to start at 00:00:00."""
    blocks = srt_path.read_text(encoding="utf-8", errors="replace").split("\n\n")
    out_blocks: list[str] = []
    idx = 1
    for blk in blocks:
        lines = [l.strip() for l in blk.splitlines() if l.strip()]
        if len(lines) < 3 or "-->" not in lines[1]:
            continue
        try:
            a_str, b_str = lines[1].split("-->")
            a = _srt_ts_to_sec(a_str)
            b = _srt_ts_to_sec(b_str)
        except Exception:
            continue
        if b < start_sec or a > end_sec:
            continue
        na = max(0.0, a - start_sec)
        nb = max(na + 0.1, min(end_sec, b) - start_sec)
        out_blocks.append(f"{idx}\n{_sec_to_srt_ts(na)} --> {_sec_to_srt_ts(nb)}\n" + "\n".join(lines[2:]))
        idx += 1
    srt_path.write_text("\n\n".join(out_blocks) + "\n", encoding="utf-8")
    return srt_path


def transcribe_to_srt(video_path: Path, out_srt: Path, log_fn: Any = None) -> Path:
    """Transcribe a video locally using faster-whisper (auto-downloads 'base' model on first run)."""
    from faster_whisper import WhisperModel

    if log_fn:
        log_fn("Local Whisper: loading 'base' model (first run downloads ~145 MB automatically)...")
    model = WhisperModel("base", device="cpu", compute_type="int8")
    if log_fn:
        log_fn(f"Local Whisper: transcribing {video_path.name}...")

    def _collect(use_vad: bool) -> list[str]:
        segs, _ = model.transcribe(str(video_path), vad_filter=use_vad)
        out: list[str] = []
        for idx, seg in enumerate(segs, start=1):
            text = (seg.text or "").strip()
            if text:
                out.append(f"{idx}\n{_sec_to_srt_ts(seg.start)} --> {_sec_to_srt_ts(seg.end)}\n{text}")
        return out

    blocks = _collect(True)
    if not blocks:
        if log_fn:
            log_fn("Local Whisper: retrying without VAD filter (audio may have music/low speech)...")
        blocks = _collect(False)
    if not blocks:
        raise RuntimeError("No speech detected in this video (pure music or silent audio). AutoClip needs a video with talking/commentary.")
    out_srt.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
    if log_fn:
        log_fn(f"Local Whisper: saved {len(blocks)} subtitle lines to {out_srt.name}")
    return out_srt


def load_config() -> None:
    env_file = ROOT_DIR / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)


def get_bin(name: str) -> str:
    candidate = VENV_BIN / name
    if candidate.exists():
        return str(candidate)
    found = shutil.which(name)
    if found:
        return found
    raise FileNotFoundError(f"Required executable '{name}' not found in {VENV_BIN} or PATH.")


# ---------------------------------------------------------------------------
# Stage 1: Download with yt-dlp
# ---------------------------------------------------------------------------

def download_video(url: str, sub_langs: str | None = None, cookies_browser: str | None = None) -> dict[str, Any]:
    """Download a YouTube video (<=1080p MP4) and its subtitles using yt-dlp."""
    yt_dlp = get_bin("yt-dlp")
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

    # First fetch metadata JSON so we get a clean video_id folder
    print(f"\n[1/3 yt-dlp] Fetching video info for: {url}")
    info_cmd = [yt_dlp, "--dump-json", "--no-playlist", url]
    if cookies_browser:
        info_cmd += ["--cookies-from-browser", cookies_browser]

    info_proc = subprocess.run(info_cmd, capture_output=True, text=True, check=False)
    if info_proc.returncode != 0:
        raise RuntimeError(f"yt-dlp metadata fetch failed:\n{info_proc.stderr}")

    meta = json.loads(info_proc.stdout.splitlines()[0])
    video_id = meta.get("id", "video")
    title = meta.get("title", video_id)
    out_dir = DOWNLOADS_DIR / video_id
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "metadata.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

    video_path = out_dir / f"{video_id}.mp4"
    langs = sub_langs or os.getenv("YTDLP_SUB_LANGS", "en,en-US")

    print(f"[1/3 yt-dlp] Downloading '{title}' (id={video_id})...")
    dl_cmd = [
        yt_dlp,
        "--no-playlist",
        "-f", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
        "--merge-output-format", "mp4",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs", langs,
        "--convert-subs", "srt",
        "-o", str(out_dir / f"{video_id}.%(ext)s"),
        url,
    ]
    if cookies_browser:
        dl_cmd += ["--cookies-from-browser", cookies_browser]

    subprocess.run(dl_cmd, check=True)

    if not video_path.exists():
        mp4s = sorted(out_dir.glob("*.mp4"))
        if not mp4s:
            raise FileNotFoundError(f"No .mp4 file found in {out_dir} after yt-dlp finished.")
        video_path = mp4s[0]

    srts = sorted(out_dir.glob("*.srt"))
    if srts:
        sanitize_srt(srts[0])
    srt_path = srts[0] if srts else None

    print(f"[1/3 yt-dlp] Video ready: {video_path}")
    if srt_path:
        print(f"[1/3 yt-dlp] Subtitles ready: {srt_path}")
    else:
        print("[1/3 yt-dlp] No subtitles downloaded (AutoClip will fall back to ASR/Whisper if configured).")

    return {
        "video_id": video_id,
        "title": title,
        "video_path": str(video_path),
        "srt_path": str(srt_path) if srt_path else None,
        "source_url": url,
    }


# ---------------------------------------------------------------------------
# Stage 2: Generate clips with AutoClip
# ---------------------------------------------------------------------------

def build_autoclip_env() -> dict[str, str]:
    env = os.environ.copy()
    data_dir = Path(os.getenv("AUTOCLIP_DATA_DIR", "./data/autoclip"))
    if not data_dir.is_absolute():
        data_dir = (ROOT_DIR / data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    env["AUTOCLIP_DATA_DIR"] = str(data_dir)
    # Disable AutoClip's 1.8s brand outro watermark by default
    branding_file = data_dir / "output-branding.json"
    if not branding_file.exists():
        branding_file.write_text('{"enabled": false}\n', encoding="utf-8")

    # Map provider-specific API keys cleanly so AutoClip CLI picks them up
    provider = env.get("LLM_PROVIDER", "gemini").strip().lower()
    key_map = {
        "gemini": "API_GEMINI_API_KEY",
        "openai": "API_OPENAI_API_KEY",
        "deepseek": "API_DEEPSEEK_API_KEY",
        "dashscope": "API_DASHSCOPE_API_KEY",
    }
    key_var = key_map.get(provider)
    if key_var and env.get(key_var) and not env.get("AUTOCLIP_API_KEY"):
        env["AUTOCLIP_API_KEY"] = env[key_var]
    return env


def run_autoclip(
    video_path: str,
    srt_path: str | None,
    video_id: str,
    title: str,
    platform: str,
    portrait_style: str,
    instruction: str | None,
    timeout: int,
) -> dict[str, Any]:
    """Run AutoClip's `produce` command and collect exported clips into a manifest."""
    autoclip = get_bin("autoclip")
    env = build_autoclip_env()
    data_dir = env["AUTOCLIP_DATA_DIR"]

    cmd = [
        autoclip,
        "--data-dir", data_dir,
        "produce",
        video_path,
        "--platform", platform,
        "--name", title[:80],
        "--portrait-style", portrait_style,
        "--timeout", str(timeout),
        "--json",
    ]
    if srt_path:
        cmd += ["--srt", srt_path]
    if instruction:
        cmd += ["--instruction", instruction]

    print(f"\n[2/3 autoclip] Generating {platform} clips from: {video_path}")
    print(f"[2/3 autoclip] Command: {' '.join(cmd)}")

    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    if proc.stderr:
        # Print AutoClip progress logs from stderr
        for line in proc.stderr.splitlines()[-25:]:
            print(f"  [autoclip] {line}")

    if not proc.stdout.strip():
        raise RuntimeError(f"AutoClip returned empty output (exit={proc.returncode}). Check your LLM API key in .env.")

    result = json.loads(proc.stdout)
    if not result.get("ok"):
        raise RuntimeError(f"AutoClip failed: {json.dumps(result, ensure_ascii=False, indent=2)}")

    # Collect completed clips into ./workspace/clips/<video_id>/
    clip_out_dir = CLIPS_DIR / video_id
    clip_out_dir.mkdir(parents=True, exist_ok=True)

    clips: list[dict[str, Any]] = []
    for idx, item in enumerate(result.get("outputs", []), start=1):
        if item.get("status") != "completed" or not item.get("video_path"):
            continue

        src_video = Path(item["video_path"])
        if not src_video.is_file():
            continue

        dst_video = clip_out_dir / f"clip_{idx:02d}_{src_video.name}"
        shutil.copy2(src_video, dst_video)

        dst_cover = None
        if item.get("cover_path") and Path(item["cover_path"]).is_file():
            src_cover = Path(item["cover_path"])
            dst_cover = clip_out_dir / f"clip_{idx:02d}_cover{src_cover.suffix}"
            shutil.copy2(src_cover, dst_cover)

        post_meta = item.get("post") or {}
        res_meta = item.get("result") or {}
        clip_title = (
            post_meta.get("title")
            or res_meta.get("title")
            or f"{title[:70]} - Clip {idx}"
        )
        clip_desc = (
            post_meta.get("description")
            or post_meta.get("body")
            or post_meta.get("content")
            or clip_title
        )
        raw_tags = post_meta.get("tags") or post_meta.get("hashtags") or ["Shorts"]
        if isinstance(raw_tags, str):
            tags = [t.strip().lstrip("#") for t in raw_tags.split(",") if t.strip()]
        else:
            tags = [str(t).strip().lstrip("#") for t in raw_tags if str(t).strip()]

        clips.append({
            "index": idx,
            "id": item.get("id", f"clip_{idx}"),
            "platform": item.get("strategy_id", platform),
            "title": clip_title[:100],
            "description": clip_desc,
            "tags": tags[:15],
            "video_path": str(dst_video),
            "cover_path": str(dst_cover) if dst_cover else None,
        })

    manifest = {
        "video_id": video_id,
        "source_title": title,
        "project_id": result.get("project_id"),
        "platform": platform,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "clips": clips,
    }
    manifest_path = clip_out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"[2/3 autoclip] Generated {len(clips)} clip(s) -> {manifest_path}")
    return {"manifest_path": str(manifest_path), "manifest": manifest}


# ---------------------------------------------------------------------------
# Stage 3: Publish / Schedule with Postiz Public API
# ---------------------------------------------------------------------------

class PostizClient:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.session = requests.Session()
        self.session.headers.update({"Authorization": api_key})

    def list_integrations(self) -> list[dict[str, Any]]:
        resp = self.session.get(f"{self.base_url}/integrations", timeout=30)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else data.get("integrations", [])

    def upload_file(self, file_path: Path) -> dict[str, Any]:
        mime = "video/mp4" if file_path.suffix.lower() == ".mp4" else "image/jpeg"
        if file_path.suffix.lower() == ".png":
            mime = "image/png"
        with file_path.open("rb") as fh:
            resp = self.session.post(
                f"{self.base_url}/upload",
                files={"file": (file_path.name, fh, mime)},
                timeout=300,
            )
        resp.raise_for_status()
        return resp.json()

    def create_youtube_post(
        self,
        integration_id: str,
        media: dict[str, Any],
        title: str,
        description: str,
        tags: list[str],
        visibility: str,
        mode: str,
        publish_at_iso: str,
        thumbnail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Postiz YouTube settings schema (https://docs.postiz.com/public-api/providers/youtube)
        yt_settings: dict[str, Any] = {
            "__type": "youtube",
            "title": title[:100] if len(title) >= 2 else f"{title} clip",
            "type": visibility,  # public | unlisted | private
            "selfDeclaredMadeForKids": "no",
            "tags": [{"value": t, "label": t} for t in tags],
        }
        if thumbnail:
            yt_settings["thumbnail"] = {"id": thumbnail["id"], "path": thumbnail["path"]}

        payload = {
            "type": mode,  # draft | schedule | now
            "date": publish_at_iso,
            "shortLink": False,
            "tags": [],
            "posts": [
                {
                    "integration": {"id": integration_id},
                    "value": [
                        {
                            "content": description,
                            "image": [{"id": media["id"], "path": media["path"]}],
                        }
                    ],
                    "settings": yt_settings,
                }
            ],
        }
        resp = self.session.post(f"{self.base_url}/posts", json=payload, timeout=60)
        resp.raise_for_status()
        return resp.json()


def publish_manifest(
    manifest_path: Path,
    mode: str,
    visibility: str,
    interval_hours: int,
    integration_id: str | None = None,
) -> None:
    api_url = os.getenv("POSTIZ_API_URL", "http://localhost:4007/api/public/v1").strip()
    api_key = os.getenv("POSTIZ_API_KEY", "").strip()
    yt_id = (integration_id or os.getenv("POSTIZ_YOUTUBE_INTEGRATION_ID", "")).strip()

    if not api_key:
        raise ValueError("POSTIZ_API_KEY is not set in .env. Set it first or run with --clip-only.")
    if not yt_id:
        raise ValueError(
            "POSTIZ_YOUTUBE_INTEGRATION_ID is not set in .env. "
            "Run `.venv/bin/python pipeline.py list-channels` to find your YouTube channel ID."
        )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    clips = manifest.get("clips", [])
    if not clips:
        print("[3/3 postiz] No completed clips found in manifest.")
        return

    client = PostizClient(api_url, api_key)
    start_time = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=15)

    print(f"\n[3/3 postiz] Uploading {len(clips)} clip(s) to Postiz ({api_url}) as mode='{mode}', visibility='{visibility}'...")
    for idx, clip in enumerate(clips):
        video_file = Path(clip["video_path"])
        print(f"  -> Uploading clip {idx + 1}/{len(clips)}: {video_file.name}")
        media = client.upload_file(video_file)

        thumb = None
        if clip.get("cover_path") and Path(clip["cover_path"]).is_file():
            thumb = client.upload_file(Path(clip["cover_path"]))

        scheduled_dt = start_time + dt.timedelta(hours=idx * interval_hours)
        scheduled_iso = scheduled_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")

        post_resp = client.create_youtube_post(
            integration_id=yt_id,
            media=media,
            title=clip["title"],
            description=clip["description"],
            tags=clip.get("tags", ["Shorts"]),
            visibility=visibility,
            mode=mode,
            publish_at_iso=scheduled_iso,
            thumbnail=thumb,
        )
        print(f"     Created Postiz post ({mode}) for '{clip['title']}' -> {post_resp}")

    print("[3/3 postiz] Done! Open Postiz to view your scheduled/draft YouTube clips.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_list_channels(_args: argparse.Namespace) -> int:
    api_url = os.getenv("POSTIZ_API_URL", "http://localhost:4007/api/public/v1").strip()
    api_key = os.getenv("POSTIZ_API_KEY", "").strip()
    if not api_key:
        print("Error: Set POSTIZ_API_KEY in .env first.", file=sys.stderr)
        return 1
    client = PostizClient(api_url, api_key)
    integrations = client.list_integrations()
    if not integrations:
        print("No connected channels found in Postiz yet. Connect YouTube in the Postiz UI first.")
        return 0
    print(f"Connected channels in Postiz ({api_url}):\n")
    for ch in integrations:
        print(f"  - ID: {ch.get('id')}  |  Provider: {ch.get('providerIdentifier')}  |  Name: {ch.get('name')}")
    print("\nCopy your YouTube channel ID into POSTIZ_YOUTUBE_INTEGRATION_ID in .env.")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    source = args.source
    if source.startswith(("http://", "https://")):
        dl = download_video(
            source,
            sub_langs=args.sub_langs,
            cookies_browser=args.cookies_browser or os.getenv("YTDLP_COOKIES_BROWSER") or None,
        )
        video_path = dl["video_path"]
        srt_path = dl["srt_path"]
        video_id = dl["video_id"]
        title = dl["title"]
    else:
        p = Path(source).expanduser().resolve()
        if not p.is_file():
            print(f"Error: Local file not found: {p}", file=sys.stderr)
            return 1
        video_path = str(p)
        srt_path = args.srt
        video_id = p.stem
        title = p.stem

    platform = args.platform or os.getenv("AUTOCLIP_PLATFORM", "youtube_shorts")
    portrait_style = args.portrait_style or os.getenv("AUTOCLIP_PORTRAIT_STYLE", "auto")

    clip_res = run_autoclip(
        video_path=video_path,
        srt_path=srt_path,
        video_id=video_id,
        title=title,
        platform=platform,
        portrait_style=portrait_style,
        instruction=args.instruction,
        timeout=args.timeout,
    )

    if args.clip_only:
        print(f"\n--clip-only enabled. Review your clips in: {Path(clip_res['manifest_path']).parent}")
        print(f"When ready to upload to Postiz, run:")
        print(f"  .venv/bin/python pipeline.py publish \"{clip_res['manifest_path']}\" --mode draft")
        return 0

    mode = args.mode or os.getenv("POSTIZ_PUBLISH_MODE", "draft")
    visibility = args.visibility or os.getenv("YOUTUBE_VISIBILITY", "private")
    interval = args.interval_hours or int(os.getenv("POSTIZ_SCHEDULE_INTERVAL_HOURS", "6"))
    publish_manifest(
        manifest_path=Path(clip_res["manifest_path"]),
        mode=mode,
        visibility=visibility,
        interval_hours=interval,
        integration_id=args.integration_id,
    )
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest).expanduser().resolve()
    if manifest_path.is_dir():
        manifest_path = manifest_path / "manifest.json"
    if not manifest_path.is_file():
        print(f"Error: Manifest not found: {manifest_path}", file=sys.stderr)
        return 1
    mode = args.mode or os.getenv("POSTIZ_PUBLISH_MODE", "draft")
    visibility = args.visibility or os.getenv("YOUTUBE_VISIBILITY", "private")
    interval = args.interval_hours or int(os.getenv("POSTIZ_SCHEDULE_INTERVAL_HOURS", "6"))
    publish_manifest(
        manifest_path=manifest_path,
        mode=mode,
        visibility=visibility,
        interval_hours=interval,
        integration_id=args.integration_id,
    )
    return 0


def main() -> int:
    load_config()
    parser = argparse.ArgumentParser(
        description="Unified YouTube Clipping Pipeline: yt-dlp -> autoclip -> postiz-app"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Download a YouTube URL (or local file), clip with AI, and upload to Postiz")
    p_run.add_argument("source", help="YouTube URL or path to a local MP4 file")
    p_run.add_argument("--srt", help="Optional local .srt subtitle file (for local video inputs)")
    p_run.add_argument("--sub-langs", help="Subtitle languages for yt-dlp (default from .env: en,en-US)")
    p_run.add_argument("--cookies-browser", help="Browser to read YouTube cookies from (chrome/firefox/edge)")
    p_run.add_argument("--platform", help="AutoClip target platform (default: youtube_shorts)")
    p_run.add_argument("--portrait-style", choices=["auto", "interview", "podcast"], help="Vertical framing style")
    p_run.add_argument("--instruction", help="Extra AI prompt for clip selection (e.g. 'Focus on funny moments')")
    p_run.add_argument("--timeout", type=int, default=1800, help="AutoClip timeout in seconds (default: 1800)")
    p_run.add_argument("--clip-only", action="store_true", help="Stop after generating clips (do not upload to Postiz)")
    p_run.add_argument("--mode", choices=["draft", "schedule", "now"], help="Postiz publish mode (default: draft)")
    p_run.add_argument("--visibility", choices=["public", "unlisted", "private"], help="YouTube visibility")
    p_run.add_argument("--interval-hours", type=int, help="Hours between scheduled posts (default: 6)")
    p_run.add_argument("--integration-id", help="Override POSTIZ_YOUTUBE_INTEGRATION_ID")
    p_run.set_defaults(func=cmd_run)

    p_pub = sub.add_parser("publish", help="Upload clips from an existing manifest.json to Postiz")
    p_pub.add_argument("manifest", help="Path to manifest.json or clip folder")
    p_pub.add_argument("--mode", choices=["draft", "schedule", "now"], help="Postiz publish mode")
    p_pub.add_argument("--visibility", choices=["public", "unlisted", "private"], help="YouTube visibility")
    p_pub.add_argument("--interval-hours", type=int, help="Hours between scheduled posts")
    p_pub.add_argument("--integration-id", help="Override POSTIZ_YOUTUBE_INTEGRATION_ID")
    p_pub.set_defaults(func=cmd_publish)

    p_ch = sub.add_parser("list-channels", help="List connected social channels in Postiz")
    p_ch.set_defaults(func=cmd_list_channels)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

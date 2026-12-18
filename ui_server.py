#!/usr/bin/env python3
"""
ClipStudio Local Web UI Server
==============================
Zero-terminal web dashboard for the yt-dlp -> autoclip -> postiz-app pipeline.
Run with: .venv/bin/uvicorn ui_server:app --host 0.0.0.0 --port 8765
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any

import requests
from dotenv import dotenv_values, load_dotenv, set_key
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel

import autopilot
import banner_overlay
import pipeline
import social_uploader
import youtube_uploader

ROOT_DIR = Path(__file__).resolve().parent
ENV_FILE = ROOT_DIR / ".env"
UI_DIR = ROOT_DIR / "ui"
UPLOADS_DIR = ROOT_DIR / "workspace" / "uploads"
CLIPS_DIR = ROOT_DIR / "workspace" / "clips"

UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
CLIPS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="ClipStudio — YouTube Clipping Dashboard")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory job tracker (persists for server lifetime)
JOBS: dict[str, dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()

SETTINGS_KEYS = [
    "LLM_PROVIDER",
    "API_MODEL_NAME",
    "API_GEMINI_API_KEY",
    "API_OPENAI_API_KEY",
    "API_DEEPSEEK_API_KEY",
    "API_DASHSCOPE_API_KEY",
    "OPENAI_BASE_URL",
    "YTDLP_SUB_LANGS",
    "YTDLP_COOKIES_BROWSER",
    "AUTOCLIP_PLATFORM",
    "AUTOCLIP_PORTRAIT_STYLE",
    "BRAND_BANNER_ENABLED",
    "BRAND_NAME",
    "BRAND_BANNER_DURATION",
    "X_API_KEY",
    "X_API_SECRET",
    "X_ACCESS_TOKEN",
    "X_ACCESS_SECRET",
    "FB_PAGE_ID",
    "FB_PAGE_ACCESS_TOKEN",
    "IG_USER_ID",
    "IG_ACCESS_TOKEN",
    "META_APP_ID",
    "META_APP_SECRET",
    "POSTIZ_API_URL",
    "POSTIZ_API_KEY",
    "POSTIZ_YOUTUBE_INTEGRATION_ID",
    "YOUTUBE_VISIBILITY",
    "POSTIZ_PUBLISH_MODE",
    "POSTIZ_SCHEDULE_INTERVAL_HOURS",
]


def reload_env() -> dict[str, str]:
    if ENV_FILE.exists():
        load_dotenv(ENV_FILE, override=True)
        vals = dotenv_values(ENV_FILE)
        return {k: (vals.get(k) or "") for k in SETTINGS_KEYS}
    return {k: os.getenv(k, "") for k in SETTINGS_KEYS}


def append_log(job_id: str, msg: str) -> None:
    ts = dt.datetime.now().strftime("%H:%M:%S")
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id]["logs"].append(f"[{ts}] {msg}")
            # Keep log buffer bounded
            if len(JOBS[job_id]["logs"]) > 400:
                JOBS[job_id]["logs"] = JOBS[job_id]["logs"][-400:]


def update_job(job_id: str, **kwargs: Any) -> None:
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(kwargs)


def _convert_to_quick_short(src_video: Path, dst_video: Path, dst_cover: Path) -> None:
    """Convert any short clip directly to 1080x1920 (9:16) vertical MP4 with blurred background fill."""
    vf = (
        "[0:v]split=2[bg][fg];"
        "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:5[bg2];"
        "[fg]scale=1080:1920:force_original_aspect_ratio=decrease[fg2];"
        "[bg2][fg2]overlay=(W-w)/2:(H-h)/2,setsar=1[v]"
    )
    cmd = [
        "ffmpeg", "-y",
        "-i", str(src_video),
        "-filter_complex", vf,
        "-map", "[v]",
        "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(dst_video),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg 9:16 conversion failed: {proc.stderr[-300:]}")
    subprocess.run(
        ["ffmpeg", "-y", "-ss", "1", "-i", str(dst_video), "-frames:v", "1", "-q:v", "2", str(dst_cover)],
        capture_output=True, text=True, check=False,
    )


def run_job_worker(
    job_id: str,
    source: str,
    platform: str,
    portrait_style: str,
    instruction: str,
    auto_publish: bool,
    publish_target: str,
    publish_mode: str,
    visibility: str,
    interval_hours: int,
    quick_short: bool = False,
) -> None:
    try:
        reload_env()
        is_url = source.startswith(("http://", "https://"))

        # Stage 1: Download with yt-dlp
        if is_url:
            update_job(job_id, stage="download", status="running", progress=15)
            append_log(job_id, f"Stage 1/3 (yt-dlp): Fetching video info for {source}")

            yt_dlp = pipeline.get_bin("yt-dlp")
            cookies_browser = os.getenv("YTDLP_COOKIES_BROWSER", "").strip() or None
            sub_langs = os.getenv("YTDLP_SUB_LANGS", "en,en-US").strip() or "en,en-US"

            info_cmd = [yt_dlp, "--dump-json", "--no-playlist", source]
            if cookies_browser:
                info_cmd += ["--cookies-from-browser", cookies_browser]

            info_proc = subprocess.run(info_cmd, capture_output=True, text=True, check=False)
            if info_proc.returncode != 0:
                raise RuntimeError(f"yt-dlp failed to fetch metadata: {info_proc.stderr.strip()}")

            meta = json.loads(info_proc.stdout.splitlines()[0])
            video_id = meta.get("id", uuid.uuid4().hex[:10])
            title = meta.get("title", video_id)
            update_job(job_id, title=title, video_id=video_id, progress=22)
            append_log(job_id, f"Found video: '{title}' (id={video_id})")

            out_dir = pipeline.DOWNLOADS_DIR / video_id
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "metadata.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

            # Step 1a: Best-effort subtitle fetch FIRST (tiny ~150KB, lets us find the hottest 30-min window on 4hr streams!)
            sub_proc = None
            srt_file: Path | None = None
            if not quick_short:
                first_lang = sub_langs.split(",")[0].strip() or "en"
                sub_cmd = [
                    yt_dlp,
                    "--no-playlist",
                    "--skip-download",
                    "--ignore-errors",
                    "--write-subs",
                    "--write-auto-subs",
                    "--sub-langs", first_lang,
                    "--convert-subs", "srt",
                    "-o", str(out_dir / f"{video_id}.%(ext)s"),
                    source,
                ]
                if cookies_browser:
                    sub_cmd += ["--cookies-from-browser", cookies_browser]
                sub_proc = subprocess.run(sub_cmd, capture_output=True, text=True, check=False)

                srts = sorted(out_dir.glob("*.srt"))
                srt_file = srts[0] if srts else None
                if srt_file:
                    pipeline.sanitize_srt(srt_file)

            # Step 1b: If video is >45 min (e.g. 4hr livestream), auto-pick the hottest 30-min window!
            duration_sec = float(meta.get("duration") or 0)
            section_arg = None
            slice_start = 0.0
            slice_end = duration_sec
            if duration_sec > 2700:
                slice_start, slice_end, reason = pipeline.pick_best_window(meta, srt_file, window_sec=1800)
                s_str = pipeline.format_hhmmss(slice_start)
                e_str = pipeline.format_hhmmss(slice_end)
                section_arg = f"*{s_str}-{e_str}"
                append_log(
                    job_id,
                    f"Long video ({int(duration_sec//60)}m) detected -> auto-selecting hottest 30-min slice: {s_str} to {e_str} ({reason}).",
                )

            dl_cmd = [
                yt_dlp,
                "--no-playlist",
                "-f", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
                "--merge-output-format", "mp4",
                "--newline",
                "-o", str(out_dir / f"{video_id}.%(ext)s"),
            ]
            if section_arg:
                dl_cmd += ["--download-sections", section_arg]
            if cookies_browser:
                dl_cmd += ["--cookies-from-browser", cookies_browser]
            dl_cmd.append(source)

            proc = subprocess.Popen(dl_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            assert proc.stdout is not None
            last_ffmpeg_log = 0.0
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                if "[download]" in line or "[Merger]" in line or "ERROR" in line:
                    append_log(job_id, line)
                elif "time=" in line and "bitrate=" in line:
                    import time as _t
                    now = _t.monotonic()
                    if now - last_ffmpeg_log >= 15.0:
                        last_ffmpeg_log = now
                        append_log(job_id, f"[ffmpeg] {line}")
            proc.wait()
            if proc.returncode != 0:
                raise RuntimeError(f"yt-dlp download exited with code {proc.returncode}")

            if section_arg and srt_file and srt_file.is_file():
                pipeline.slice_srt(srt_file, slice_start, slice_end)
                append_log(job_id, f"Synced subtitles to 30-min slice ({pipeline.format_hhmmss(slice_start)}-{pipeline.format_hhmmss(slice_end)}).")

            video_path = out_dir / f"{video_id}.mp4"
            if not video_path.exists():
                mp4s = sorted(out_dir.glob("*.mp4"))
                if not mp4s:
                    raise FileNotFoundError("No .mp4 file was produced by yt-dlp.")
                video_path = mp4s[0]

            srt_path = str(srt_file) if srt_file else None
            if quick_short:
                append_log(job_id, f"Download complete: {video_path.name} (Quick Short mode — skipping Whisper & AutoClip)")
            elif srt_path:
                append_log(job_id, f"Download complete: {video_path.name} + {srt_file.name} (captions cleaned)")
            else:
                reason = "YouTube rate-limited subtitles (429)" if (sub_proc and "429" in (sub_proc.stderr or "")) else "no subtitles available"
                append_log(job_id, f"Download complete: {video_path.name} ({reason} — transcribing locally with Whisper)...")
        else:
            p = Path(source).resolve()
            video_id = p.stem
            title = p.stem
            video_path = p
            srt_path = None
            update_job(job_id, title=title, video_id=video_id, stage="download", progress=30)
            append_log(job_id, f"Using local video file: {p.name}")

        clip_out_dir = CLIPS_DIR / video_id
        clip_out_dir.mkdir(parents=True, exist_ok=True)
        clips: list[dict[str, Any]] = []
        result: dict[str, Any] = {}

        if quick_short:
            update_job(job_id, stage="clip", progress=55)
            append_log(job_id, "Stage 2/3 (Quick Short): Formatting video to 9:16 vertical...")
            dst_video = clip_out_dir / f"clip_01_{video_id}.mp4"
            dst_cover = clip_out_dir / "clip_01_cover.jpg"
            _convert_to_quick_short(video_path, dst_video, dst_cover)
            clip_title = (instruction.strip() or title)[:100]
            clips.append({
                "index": 1,
                "id": f"quick_{video_id}",
                "platform": platform,
                "title": clip_title,
                "description": title,
                "tags": ["Shorts", "Viral"],
                "video_path": str(dst_video),
                "video_filename": dst_video.name,
                "cover_path": str(dst_cover) if dst_cover.is_file() else None,
                "cover_filename": dst_cover.name if dst_cover.is_file() else None,
                "published": False,
            })
        else:
            if not srt_path:
                update_job(job_id, stage="download", progress=38)
                generated_srt = pipeline.transcribe_to_srt(
                    video_path,
                    video_path.with_suffix(".en.srt"),
                    log_fn=lambda msg: append_log(job_id, msg),
                )
                srt_path = str(generated_srt)

            # Stage 2: AI Clipping with AutoClip
            update_job(job_id, stage="clip", progress=45)
            append_log(job_id, f"Stage 2/3 (AutoClip): Analyzing & generating {platform} clips...")

            autoclip_bin = pipeline.get_bin("autoclip")
            env = pipeline.build_autoclip_env()
            data_dir = env["AUTOCLIP_DATA_DIR"]

            cmd = [
                autoclip_bin,
                "-v",
                "--data-dir", data_dir,
                "produce",
                str(video_path),
                "--platform", platform,
                "--name", title[:80],
                "--portrait-style", portrait_style,
                "--timeout", "1800",
                "--json",
            ]
            if srt_path:
                cmd += ["--srt", srt_path]
            if instruction.strip():
                cmd += ["--instruction", instruction.strip()]

            ac_proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            update_job(job_id, pid=ac_proc.pid)
            assert ac_proc.stderr is not None
            for line in ac_proc.stderr:
                line = line.strip()
                if line:
                    append_log(job_id, f"[autoclip] {line}")
            stdout_data = ac_proc.stdout.read() if ac_proc.stdout else ""
            ac_proc.wait()

            if not stdout_data.strip():
                raise RuntimeError(f"AutoClip returned empty output (exit={ac_proc.returncode}). Check your AI API key in Settings.")

            result = json.loads(stdout_data)
            if not result.get("ok"):
                err_msg = result.get("error") or result.get("error_code") or json.dumps(result, ensure_ascii=False)
                raise RuntimeError(f"AutoClip failed: {err_msg}")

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
                clip_title = post_meta.get("title") or res_meta.get("title") or f"{title[:70]} - Clip {idx}"
                clip_desc = post_meta.get("description") or post_meta.get("body") or post_meta.get("content") or clip_title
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
                    "video_filename": dst_video.name,
                    "cover_path": str(dst_cover) if dst_cover else None,
                    "cover_filename": dst_cover.name if dst_cover else None,
                    "published": False,
                })

        # Auto-enrich every clip with high-performing YouTube hashtags & SEO tags
        if clips:
            append_log(job_id, f"Generating YouTube SEO titles, #hashtags, and tags for {len(clips)} clip(s)...")
            for clip in clips:
                try:
                    seo = generate_clip_seo(
                        source_title=title,
                        source_url=source if is_url else "",
                        clip_title=clip["title"],
                        clip_description=clip["description"],
                        platform=platform,
                    )
                    clip["title"] = seo["title"]
                    clip["description"] = seo["description"]
                    clip["tags"] = seo["tags"]
                except Exception as seo_exc:
                    append_log(job_id, f"SEO tag enrichment skipped for clip #{clip['index']}: {seo_exc}")

            # Auto-apply ScrollStop top banner if enabled (default: enabled)
            banner_on = os.getenv("BRAND_BANNER_ENABLED", "true").strip().lower() != "false"
            if banner_on:
                b_name = os.getenv("BRAND_NAME", "SCROLLSTOP").strip() or "SCROLLSTOP"
                b_dur = float(os.getenv("BRAND_BANNER_DURATION", "0") or 0)
                append_log(job_id, f"Adding '{b_name}' top banner to {len(clips)} clip(s)...")
                for clip in clips:
                    try:
                        banner_overlay.apply_top_banner(
                            Path(clip["video_path"]),
                            headline=clip["title"],
                            brand_name=b_name,
                            duration_sec=b_dur,
                        )
                        clip["has_banner"] = True
                    except Exception as b_exc:
                        append_log(job_id, f"Top banner skipped for clip #{clip['index']}: {b_exc}")

        manifest = {
            "video_id": video_id,
            "source_title": title,
            "source_url": source if is_url else "",
            "project_id": result.get("project_id"),
            "platform": platform,
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "clips": clips,
        }
        manifest_path = clip_out_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        append_log(job_id, f"AutoClip finished! Created {len(clips)} clip(s).")
        update_job(job_id, clips_count=len(clips), progress=80)

        # Stage 3: Optional direct YouTube or Postiz publish
        if auto_publish and clips:
            update_job(job_id, stage="publish", progress=85)
            if publish_target == "postiz":
                append_log(job_id, f"Stage 3/3 (Postiz): Uploading {len(clips)} clip(s) as '{publish_mode}'...")
                publish_clips_internal(manifest_path, None, publish_mode, visibility, interval_hours, log_fn=lambda m: append_log(job_id, m))
                append_log(job_id, "All clips uploaded to Postiz!")
            else:
                append_log(job_id, f"Stage 3/3 (YouTube Direct): Uploading {len(clips)} clip(s) ({publish_mode}, {visibility})...")
                upload_youtube_internal(manifest_path, None, publish_mode, visibility, interval_hours, log_fn=lambda m: append_log(job_id, m))
                append_log(job_id, "All clips uploaded directly to YouTube!")
        else:
            append_log(job_id, "Skipping auto-upload (you can review & upload from the My Clips tab).")

        update_job(job_id, stage="done", status="completed", progress=100, finished_at=dt.datetime.now(dt.timezone.utc).isoformat())
    except Exception as exc:
        append_log(job_id, f"ERROR: {exc}")
        update_job(job_id, stage="error", status="failed", error=str(exc), finished_at=dt.datetime.now(dt.timezone.utc).isoformat())


def upload_youtube_internal(
    manifest_path: Path,
    clip_index: int | None,
    mode: str,
    visibility: str,
    interval_hours: int,
    log_fn=None,
    max_clips: int | None = None,
) -> list[dict[str, Any]]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    clips = manifest.get("clips", [])
    targets = [c for c in clips if clip_index is None or c.get("index") == clip_index]
    if max_clips is not None:
        targets = targets[:max_clips]
    if not targets:
        raise ValueError("No matching clips found to upload.")

    prime_slots = autopilot.compute_prime_time_slots_utc(len(targets)) if mode == "prime_time" else []
    start_time = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=30)
    results = []
    for offset, clip in enumerate(targets):
        vpath = Path(clip["video_path"])
        publish_at = None
        if mode == "prime_time" and offset < len(prime_slots):
            publish_at = prime_slots[offset]
        elif mode == "schedule":
            sched_dt = start_time + dt.timedelta(hours=offset * interval_hours)
            publish_at = sched_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        if log_fn:
            slot_note = f" (scheduled {publish_at})" if publish_at else ""
            log_fn(f"Uploading '{clip['title']}' directly to YouTube{slot_note}...")
        try:
            res = youtube_uploader.upload_video(
                video_path=vpath,
                title=clip["title"],
                description=clip.get("description", ""),
                tags=clip.get("tags", ["Shorts"]),
                visibility=visibility,
                publish_at_iso=publish_at,
            )
        except Exception as exc:
            clip.setdefault("social_errors", {})["youtube"] = str(exc)[:220]
            manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
            raise
        clip["published"] = True
        clip["youtube_url"] = res.get("url")
        clip["youtube_video_id"] = res.get("youtube_video_id")
        clip["youtube_scheduled_at"] = publish_at
        clip.setdefault("social_posts", {})["youtube"] = res.get("url") or "posted"
        clip.setdefault("social_errors", {}).pop("youtube", None)
        results.append({"clip_index": clip["index"], "title": clip["title"], **res})
        if log_fn:
            log_fn(f"Uploaded to YouTube: {res.get('url')}")

    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return results


def generate_clip_seo(
    source_title: str,
    source_url: str,
    clip_title: str,
    clip_description: str,
    platform: str = "youtube_shorts",
) -> dict[str, Any]:
    """Use the configured LLM (Gemini or OpenAI-compatible) to craft viral titles, #hashtags, and YouTube SEO tags."""
    cfg = reload_env()
    provider = (cfg.get("LLM_PROVIDER") or "gemini").strip().lower()
    model = (cfg.get("API_MODEL_NAME") or "gemini-3.5-flash-lite").strip()

    prompt = f"""You are a YouTube Shorts growth & SEO expert.
Given this clip from a longer video, generate an optimized YouTube Shorts title, description with hashtags, and YouTube SEO tags.

Original Video Title: {source_title}
Clip Draft Title: {clip_title}
Clip Summary: {clip_description}
Platform: {platform}

Return STRICT JSON ONLY (no markdown fences) with this exact schema:
{{
  "title": "Punchy curiosity-driven title under 85 chars ending with #Shorts",
  "description": "1-2 engaging hook lines about the clip followed by a blank line and 6-8 relevant #hashtags (always include #Shorts)",
  "tags": ["12 to 15 targeted YouTube search tags without # symbols, mixing broad and specific terms for this exact topic"]
}}"""

    raw_text = ""
    if provider == "gemini":
        api_key = cfg.get("API_GEMINI_API_KEY", "").strip()
        if not api_key:
            raise ValueError("API_GEMINI_API_KEY is not set in Settings.")
        from google import genai
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(model=model, contents=prompt)
        raw_text = (resp.text or "").strip()
    else:
        from openai import OpenAI
        key_map = {
            "openai": ("API_OPENAI_API_KEY", None),
            "deepseek": ("API_DEEPSEEK_API_KEY", "https://api.deepseek.com/v1"),
            "dashscope": ("API_DASHSCOPE_API_KEY", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
            "ollama": (None, "http://localhost:11434/v1"),
            "lmstudio": (None, "http://localhost:1234/v1"),
        }
        key_var, default_base = key_map.get(provider, ("API_OPENAI_API_KEY", None))
        api_key = (cfg.get(key_var, "").strip() if key_var else "local") or "local"
        base_url = cfg.get("OPENAI_BASE_URL", "").strip() or default_base
        client = OpenAI(api_key=api_key, base_url=base_url)
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.7,
        )
        raw_text = (resp.choices[0].message.content or "").strip()

    if raw_text.startswith("```"):
        lines = raw_text.splitlines()
        raw_text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:]).strip()

    data = json.loads(raw_text)
    new_title = str(data.get("title") or clip_title).strip()[:100]
    new_desc = str(data.get("description") or clip_description).strip()
    if source_url and source_url not in new_desc:
        new_desc = f"{new_desc}\n\nCredit / Full video: {source_url}"
    tags = [str(t).strip().lstrip("#") for t in (data.get("tags") or []) if str(t).strip()][:15]
    if "Shorts" not in tags and "shorts" not in [t.lower() for t in tags]:
        tags.insert(0, "Shorts")
    return {"title": new_title, "description": new_desc, "tags": tags}


def publish_clips_internal(
    manifest_path: Path,
    clip_index: int | None,
    mode: str,
    visibility: str,
    interval_hours: int,
    log_fn=None,
) -> list[dict[str, Any]]:
    reload_env()
    api_url = os.getenv("POSTIZ_API_URL", "http://localhost:4007/api/public/v1").strip()
    api_key = os.getenv("POSTIZ_API_KEY", "").strip()
    yt_id = os.getenv("POSTIZ_YOUTUBE_INTEGRATION_ID", "").strip()

    if not api_key:
        raise ValueError("Postiz API Key is not configured. Add it in the Settings tab.")
    if not yt_id:
        raise ValueError("YouTube Channel is not selected. Pick your channel in the Settings tab.")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    clips = manifest.get("clips", [])
    targets = [c for c in clips if clip_index is None or c.get("index") == clip_index]
    if not targets:
        raise ValueError("No matching clips found to publish.")

    client = pipeline.PostizClient(api_url, api_key)
    start_time = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=15)
    results = []

    for offset, clip in enumerate(targets):
        vpath = Path(clip["video_path"])
        if not vpath.is_file():
            raise FileNotFoundError(f"Clip video missing: {vpath}")
        if log_fn:
            log_fn(f"Uploading {vpath.name} to Postiz...")
        media = client.upload_file(vpath)

        thumb = None
        if clip.get("cover_path") and Path(clip["cover_path"]).is_file():
            thumb = client.upload_file(Path(clip["cover_path"]))

        scheduled_dt = start_time + dt.timedelta(hours=offset * interval_hours)
        scheduled_iso = scheduled_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")

        resp = client.create_youtube_post(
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
        clip["published"] = True
        clip["postiz_mode"] = mode
        clip["postiz_response"] = resp
        results.append({"clip_index": clip["index"], "title": clip["title"], "response": resp})
        if log_fn:
            log_fn(f"Queued '{clip['title']}' in Postiz ({mode}).")

    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return results


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return (UI_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    cfg = reload_env()

    def check_bin(name: str, args: list[str]) -> dict[str, Any]:
        try:
            exe = pipeline.get_bin(name)
            p = subprocess.run([exe, *args], capture_output=True, text=True, timeout=6, check=False)
            ver = (p.stdout.strip() or p.stderr.strip()).splitlines()[0]
            return {"ok": p.returncode == 0, "detail": ver}
        except Exception as exc:
            return {"ok": False, "detail": str(exc)}

    provider = (cfg.get("LLM_PROVIDER") or "gemini").strip().lower()
    key_map = {
        "gemini": "API_GEMINI_API_KEY",
        "openai": "API_OPENAI_API_KEY",
        "deepseek": "API_DEEPSEEK_API_KEY",
        "dashscope": "API_DASHSCOPE_API_KEY",
    }
    key_var = key_map.get(provider)
    llm_ok = provider in ("ollama", "lmstudio") or bool(key_var and cfg.get(key_var, "").strip())
    llm_detail = f"{provider} · {cfg.get('API_MODEL_NAME') or 'default'}" if llm_ok else f"Missing {key_var} in Settings"

    postiz_url = (cfg.get("POSTIZ_API_URL") or "http://localhost:4007/api/public/v1").strip().rstrip("/")
    postiz_key = (cfg.get("POSTIZ_API_KEY") or "").strip()
    postiz_ok = False
    postiz_detail = "API key not set"
    if postiz_key:
        try:
            r = requests.get(f"{postiz_url}/integrations", headers={"Authorization": postiz_key}, timeout=4)
            if r.ok:
                postiz_ok = True
                postiz_detail = f"Connected ({postiz_url})"
            else:
                postiz_detail = f"HTTP {r.status_code}"
        except Exception:
            postiz_detail = f"Offline ({postiz_url})"

    try:
        yt_direct = youtube_uploader.get_channel_info()
    except Exception:
        yt_direct = {"connected": False, "has_client_secret": True, "channel_title": "Token expired — Reconnect in Settings"}
    yt_id = (cfg.get("POSTIZ_YOUTUBE_INTEGRATION_ID") or "").strip()

    return {
        "yt_dlp": check_bin("yt-dlp", ["--version"]),
        "autoclip": check_bin("autoclip", ["--version"]),
        "ffmpeg": check_bin("ffmpeg", ["-version"]),
        "llm": {"ok": llm_ok, "detail": llm_detail},
        "youtube_direct": {
            "ok": bool(yt_direct.get("connected")),
            "detail": yt_direct.get("channel_title") or ("Upload client_secret.json" if not yt_direct.get("has_client_secret") else "Click Connect YouTube"),
        },
        "instagram": {
            "ok": social_uploader.instagram_is_configured(),
            "detail": f"IG ID {cfg.get('IG_USER_ID')}" if social_uploader.instagram_is_configured() else "Not configured (Settings)",
        },
        "facebook": {
            "ok": social_uploader.facebook_is_configured(),
            "detail": f"Page {cfg.get('FB_PAGE_ID')}" if social_uploader.facebook_is_configured() else "Not configured (Settings)",
        },
        "x": {
            "ok": social_uploader.x_is_configured(),
            "detail": "Connected (OAuth 1.0a)" if social_uploader.x_is_configured() else "Not configured (Settings)",
        },
        "postiz": {"ok": postiz_ok, "detail": postiz_detail},
        "youtube": {"ok": bool(yt_id), "detail": yt_id or "Optional (Postiz)"},
    }


@app.get("/api/system-health")
def api_system_health() -> dict[str, Any]:
    import psutil
    disk = shutil.disk_usage(ROOT_DIR)
    vm = psutil.virtual_memory()
    cpu_pct = psutil.cpu_percent(interval=0.1)

    procs = []
    for p in psutil.process_iter(["pid", "name", "cmdline", "cpu_percent", "memory_info"]):
        try:
            cmd = " ".join(p.info.get("cmdline") or [])
            if any(k in cmd for k in ("autoclip", "ffmpeg", "yt-dlp")):
                procs.append({
                    "pid": p.info["pid"],
                    "name": p.info["name"],
                    "cmd": cmd[:120],
                    "mem_mb": round((p.info["memory_info"].rss if p.info.get("memory_info") else 0) / (1024 * 1024), 1),
                })
        except Exception:
            continue

    # Aggregate AI token usage across all AutoClip projects
    total_calls = 0
    total_in = 0
    total_out = 0
    ac_projects = ROOT_DIR / "data" / "autoclip" / "projects"
    if ac_projects.exists():
        for usage_file in ac_projects.glob("*/metadata/llm_usage.jsonl"):
            try:
                for line in usage_file.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    if row.get("prompt_tokens") is not None:
                        total_calls += 1
                        total_in += int(row.get("prompt_tokens") or 0)
                        total_out += int(row.get("completion_tokens") or 0)
            except Exception:
                continue

    cli_log_path = ROOT_DIR / "data" / "autoclip" / "logs" / "cli.log"
    cli_lines: list[str] = []
    if cli_log_path.is_file():
        cli_lines = cli_log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]

    return {
        "cpu_percent": round(cpu_pct, 1),
        "ram_used_gb": round(vm.used / (1024**3), 1),
        "ram_total_gb": round(vm.total / (1024**3), 1),
        "ram_percent": round(vm.percent, 1),
        "disk_free_gb": round(disk.free / (1024**3), 1),
        "disk_total_gb": round(disk.total / (1024**3), 1),
        "disk_percent": round((disk.used / disk.total) * 100, 1),
        "active_processes": procs,
        "ai_usage": {
            "calls": total_calls,
            "input_tokens": total_in,
            "output_tokens": total_out,
            "total_tokens": total_in + total_out,
        },
        "cli_logs": cli_lines,
    }


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


@app.post("/api/system/cleanup-downloads")
def api_cleanup_downloads() -> dict[str, Any]:
    """Delete large raw source downloads while keeping all finished Shorts in My Clips."""
    freed = 0
    for target in (pipeline.DOWNLOADS_DIR, UPLOADS_DIR):
        if target.exists():
            for child in list(target.iterdir()):
                freed += _dir_size_bytes(child)
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
    # Also remove bulky AutoClip raw copies & intermediate studio files
    ac_projects = ROOT_DIR / "data" / "autoclip" / "projects"
    if ac_projects.exists():
        for proj in list(ac_projects.iterdir()):
            if proj.is_dir():
                for sub in ("raw", "output"):
                    sub_dir = proj / sub
                    if sub_dir.exists():
                        freed += _dir_size_bytes(sub_dir)
                        shutil.rmtree(sub_dir, ignore_errors=True)
    return {"ok": True, "freed_mb": round(freed / (1024 * 1024), 1)}


@app.delete("/api/projects/{video_id}")
def api_delete_project(video_id: str) -> dict[str, Any]:
    """Delete a project's clips, source download, and AutoClip working folder from disk."""
    freed = 0
    clip_dir = (CLIPS_DIR / video_id).resolve()
    if not str(clip_dir).startswith(str(CLIPS_DIR.resolve())):
        raise HTTPException(status_code=400, detail="Invalid video_id")

    project_id = None
    manifest_path = clip_dir / "manifest.json"
    if manifest_path.is_file():
        try:
            project_id = json.loads(manifest_path.read_text(encoding="utf-8")).get("project_id")
        except Exception:
            pass

    if clip_dir.exists():
        freed += _dir_size_bytes(clip_dir)
        shutil.rmtree(clip_dir, ignore_errors=True)

    dl_dir = (pipeline.DOWNLOADS_DIR / video_id).resolve()
    if dl_dir.exists() and str(dl_dir).startswith(str(pipeline.DOWNLOADS_DIR.resolve())):
        freed += _dir_size_bytes(dl_dir)
        shutil.rmtree(dl_dir, ignore_errors=True)

    if project_id:
        ac_dir = (ROOT_DIR / "data" / "autoclip" / "projects" / str(project_id)).resolve()
        if ac_dir.exists() and str(ac_dir).startswith(str((ROOT_DIR / "data" / "autoclip" / "projects").resolve())):
            freed += _dir_size_bytes(ac_dir)
            shutil.rmtree(ac_dir, ignore_errors=True)

    return {"ok": True, "freed_mb": round(freed / (1024 * 1024), 1)}


@app.get("/api/settings")
def get_settings() -> dict[str, str]:
    return reload_env()


@app.post("/api/settings")
def save_settings(payload: dict[str, str]) -> dict[str, Any]:
    if not ENV_FILE.exists():
        ENV_FILE.touch()
    for key in SETTINGS_KEYS:
        if key in payload:
            set_key(str(ENV_FILE), key, str(payload[key]).strip())
    reload_env()
    return {"ok": True}


class MetaPermanentTokenRequest(BaseModel):
    app_id: str | None = None
    app_secret: str | None = None
    short_token: str | None = None


@app.post("/api/meta/make-permanent")
def make_meta_token_permanent(req: MetaPermanentTokenRequest) -> dict[str, Any]:
    """Exchange a short-lived Graph API Explorer User token into a never-expiring Page Access Token."""
    cfg = reload_env()
    app_id = (req.app_id or cfg.get("META_APP_ID") or "").strip()
    app_secret = (req.app_secret or cfg.get("META_APP_SECRET") or "").strip()
    short_token = (
        req.short_token
        or cfg.get("IG_ACCESS_TOKEN")
        or cfg.get("FB_PAGE_ACCESS_TOKEN")
        or ""
    ).strip()
    if not app_id or not app_secret or not short_token:
        raise HTTPException(
            status_code=400,
            detail="Enter Meta App ID, App Secret, and a fresh Graph API Explorer token first.",
        )

    # 1. Exchange short-lived user token -> 60-day long-lived user token
    r1 = requests.get(
        "https://graph.facebook.com/v21.0/oauth/access_token",
        params={
            "grant_type": "fb_exchange_token",
            "client_id": app_id,
            "client_secret": app_secret,
            "fb_exchange_token": short_token,
        },
        timeout=20,
    )
    if not r1.ok:
        raise HTTPException(status_code=400, detail=f"Token exchange failed: {r1.text}")
    long_user_token = (r1.json().get("access_token") or "").strip()
    if not long_user_token:
        raise HTTPException(status_code=400, detail=f"No access_token returned: {r1.text}")

    # 2. Fetch /me/accounts with long-lived user token -> returns NEVER-EXPIRING Page Access Token
    r2 = requests.get(
        "https://graph.facebook.com/v21.0/me/accounts",
        params={
            "fields": "id,name,access_token,instagram_business_account",
            "access_token": long_user_token,
        },
        timeout=20,
    )
    if not r2.ok:
        raise HTTPException(status_code=400, detail=f"Failed to fetch Pages: {r2.text}")
    pages = r2.json().get("data") or []
    if not pages:
        raise HTTPException(
            status_code=400,
            detail="No Facebook Pages returned. Make sure pages_show_list & business_management permissions are selected.",
        )

    wanted_page_id = (cfg.get("FB_PAGE_ID") or "").strip()
    page = next((p for p in pages if p.get("id") == wanted_page_id), pages[0])
    page_id = page.get("id", "")
    page_name = page.get("name", page_id)
    page_token = (page.get("access_token") or "").strip()
    ig_id = (page.get("instagram_business_account") or {}).get("id") or cfg.get("IG_USER_ID", "").strip()

    # Check if the never-expiring page token also works for IG Graph API
    ig_token = long_user_token
    ig_permanent = False
    if ig_id and page_token:
        r_ig = requests.get(
            f"https://graph.facebook.com/v21.0/{ig_id}",
            params={"fields": "id,username", "access_token": page_token},
            timeout=15,
        )
        if r_ig.ok:
            ig_token = page_token
            ig_permanent = True

    if not ENV_FILE.exists():
        ENV_FILE.touch()
    set_key(str(ENV_FILE), "META_APP_ID", app_id)
    set_key(str(ENV_FILE), "META_APP_SECRET", app_secret)
    if page_id:
        set_key(str(ENV_FILE), "FB_PAGE_ID", page_id)
    if page_token:
        set_key(str(ENV_FILE), "FB_PAGE_ACCESS_TOKEN", page_token)
    if ig_id:
        set_key(str(ENV_FILE), "IG_USER_ID", ig_id)
    if ig_token:
        set_key(str(ENV_FILE), "IG_ACCESS_TOKEN", ig_token)
    reload_env()

    return {
        "ok": True,
        "page_id": page_id,
        "page_name": page_name,
        "fb_permanent": True,
        "ig_id": ig_id,
        "ig_permanent": ig_permanent,
        "fb_token": page_token,
        "ig_token": ig_token,
    }


class PostizChannelRequest(BaseModel):
    api_url: str | None = None
    api_key: str | None = None


@app.post("/api/postiz/channels")
def fetch_postiz_channels(req: PostizChannelRequest) -> dict[str, Any]:
    cfg = reload_env()
    api_url = (req.api_url or cfg.get("POSTIZ_API_URL") or "http://localhost:4007/api/public/v1").strip()
    api_key = (req.api_key or cfg.get("POSTIZ_API_KEY") or "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="Enter your Postiz API key first.")
    try:
        client = pipeline.PostizClient(api_url, api_key)
        channels = client.list_integrations()
        return {"ok": True, "channels": channels}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not connect to Postiz at {api_url}: {exc}") from exc


@app.post("/api/jobs")
async def create_job(
    source_url: str = Form(""),
    file: UploadFile | None = File(None),
    platform: str = Form("youtube_shorts"),
    portrait_style: str = Form("auto"),
    instruction: str = Form(""),
    auto_publish: bool = Form(False),
    publish_target: str = Form("youtube"),
    publish_mode: str = Form("schedule"),
    visibility: str = Form("private"),
    interval_hours: int = Form(4),
    quick_short: bool = Form(False),
) -> dict[str, Any]:
    source = source_url.strip()
    if file and file.filename:
        safe_name = f"{uuid.uuid4().hex[:8]}_{Path(file.filename).name}"
        dest = UPLOADS_DIR / safe_name
        with dest.open("wb") as fh:
            shutil.copyfileobj(file.file, fh)
        source = str(dest)

    if not source:
        raise HTTPException(status_code=400, detail="Provide a YouTube URL or upload a local MP4 file.")

    job_id = uuid.uuid4().hex[:10]
    job = {
        "job_id": job_id,
        "source": source,
        "title": source if len(source) < 70 else source[:67] + "...",
        "video_id": None,
        "platform": platform,
        "stage": "queued",
        "status": "running",
        "progress": 5,
        "clips_count": 0,
        "error": None,
        "logs": [f"[{dt.datetime.now().strftime('%H:%M:%S')}] Job queued."],
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "finished_at": None,
    }
    with JOBS_LOCK:
        JOBS[job_id] = job

    t = threading.Thread(
        target=run_job_worker,
        args=(job_id, source, platform, portrait_style, instruction, auto_publish, publish_target, publish_mode, visibility, interval_hours, quick_short),
        daemon=True,
    )
    t.start()
    return {"ok": True, "job": job}


# ---------------------------------------------------------------------------
# Direct YouTube Data API v3 Routes (No Docker / No Postiz needed)
# ---------------------------------------------------------------------------

@app.get("/api/youtube/status")
def api_youtube_status() -> dict[str, Any]:
    return youtube_uploader.get_channel_info()


@app.post("/api/youtube/client-secret")
async def api_youtube_client_secret(file: UploadFile = File(...)) -> dict[str, Any]:
    raw = await file.read()
    try:
        youtube_uploader.save_client_secret(raw)
        return {"ok": True}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/youtube/auth-url")
def api_youtube_auth_url(request: Request) -> dict[str, Any]:
    redirect_uri = str(request.base_url).rstrip("/") + "/api/youtube/oauth-callback"
    try:
        url = youtube_uploader.create_auth_url(redirect_uri)
        return {"ok": True, "auth_url": url, "redirect_uri": redirect_uri}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/youtube/oauth-callback")
def api_youtube_oauth_callback(request: Request, state: str = "") -> RedirectResponse:
    try:
        youtube_uploader.finish_oauth_callback(str(request.url), state)
        return RedirectResponse(url="/?tab=settings&yt=connected")
    except Exception as exc:
        return RedirectResponse(url=f"/?tab=settings&yt_error={exc}")


@app.post("/api/youtube/disconnect")
def api_youtube_disconnect() -> dict[str, Any]:
    youtube_uploader.disconnect()
    return {"ok": True}


class PublishRequest(BaseModel):
    clip_index: int | None = None
    mode: str = "now"
    visibility: str = "private"
    interval_hours: int = 4


@app.post("/api/projects/{video_id}/youtube-upload")
def api_youtube_upload_project(video_id: str, req: PublishRequest) -> dict[str, Any]:
    manifest_path = CLIPS_DIR / video_id / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        res = upload_youtube_internal(
            manifest_path=manifest_path,
            clip_index=req.clip_index,
            mode=req.mode,
            visibility=req.visibility,
            interval_hours=req.interval_hours,
        )
        return {"ok": True, "uploaded": res}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/jobs")
def list_jobs() -> dict[str, Any]:
    with JOBS_LOCK:
        items = sorted(JOBS.values(), key=lambda j: j["created_at"], reverse=True)
    return {"jobs": items}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"job": job}


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict[str, Any]:
    import signal
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    pid = job.get("pid")
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    append_log(job_id, "Job cancelled by user.")
    update_job(job_id, stage="error", status="cancelled", error="Cancelled by user", finished_at=dt.datetime.now(dt.timezone.utc).isoformat())
    return {"ok": True}


@app.get("/api/projects")
def list_projects() -> dict[str, Any]:
    projects = []
    if CLIPS_DIR.exists():
        for manifest_path in sorted(CLIPS_DIR.glob("*/manifest.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                data = json.loads(manifest_path.read_text(encoding="utf-8"))
                vid = data.get("video_id", manifest_path.parent.name)
                for clip in data.get("clips", []):
                    vpath = Path(clip["video_path"])
                    vname = clip.get("video_filename") or vpath.name
                    ver = int(vpath.stat().st_mtime) if vpath.is_file() else 0
                    clip["video_url"] = f"/media/{vid}/{vname}?v={ver}"
                    if clip.get("cover_path"):
                        cname = clip.get("cover_filename") or Path(clip["cover_path"]).name
                        clip["cover_url"] = f"/media/{vid}/{cname}"
                projects.append(data)
            except Exception:
                continue
    return {"projects": projects}


class ClipUpdateRequest(BaseModel):
    title: str
    description: str
    tags: list[str]


@app.post("/api/projects/{video_id}/clips/{clip_index}")
def update_clip_meta(video_id: str, clip_index: int, req: ClipUpdateRequest) -> dict[str, Any]:
    manifest_path = CLIPS_DIR / video_id / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Project not found")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    for clip in data.get("clips", []):
        if clip.get("index") == clip_index:
            clip["title"] = req.title.strip()[:100]
            clip["description"] = req.description.strip()
            clip["tags"] = [t.strip().lstrip("#") for t in req.tags if t.strip()][:15]
            manifest_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            return {"ok": True, "clip": clip}
    raise HTTPException(status_code=404, detail="Clip not found")


class SEORequest(BaseModel):
    clip_index: int | None = None


@app.post("/api/projects/{video_id}/seo")
def api_generate_seo(video_id: str, req: SEORequest) -> dict[str, Any]:
    manifest_path = CLIPS_DIR / video_id / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Project not found")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    source_title = data.get("source_title", video_id)
    source_url = data.get("source_url", "")
    platform = data.get("platform", "youtube_shorts")
    updated = []
    try:
        for clip in data.get("clips", []):
            if req.clip_index is not None and clip.get("index") != req.clip_index:
                continue
            seo = generate_clip_seo(
                source_title=source_title,
                source_url=source_url,
                clip_title=clip.get("title", ""),
                clip_description=clip.get("description", ""),
                platform=platform,
            )
            clip["title"] = seo["title"]
            clip["description"] = seo["description"]
            clip["tags"] = seo["tags"]
            updated.append(clip)
        manifest_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return {"ok": True, "updated": len(updated)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class BannerRequest(BaseModel):
    clip_index: int | None = None
    brand_name: str | None = None
    duration_sec: float | None = None


@app.post("/api/projects/{video_id}/banner")
def api_apply_banner(video_id: str, req: BannerRequest) -> dict[str, Any]:
    manifest_path = CLIPS_DIR / video_id / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Project not found")
    cfg = reload_env()
    b_name = (req.brand_name or cfg.get("BRAND_NAME") or "SCROLLSTOP").strip() or "SCROLLSTOP"
    b_dur = req.duration_sec if req.duration_sec is not None else float(cfg.get("BRAND_BANNER_DURATION") or 0)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    count = 0
    try:
        for clip in data.get("clips", []):
            if req.clip_index is not None and clip.get("index") != req.clip_index:
                continue
            banner_overlay.apply_top_banner(
                Path(clip["video_path"]),
                headline=clip.get("title", ""),
                brand_name=b_name,
                duration_sec=b_dur,
            )
            clip["has_banner"] = True
            count += 1
        manifest_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return {"ok": True, "updated": count}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class PublishRequest(BaseModel):
    clip_index: int | None = None
    mode: str = "draft"
    visibility: str = "private"
    interval_hours: int = 6


@app.post("/api/projects/{video_id}/publish")
def api_publish_project(video_id: str, req: PublishRequest) -> dict[str, Any]:
    manifest_path = CLIPS_DIR / video_id / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        res = publish_clips_internal(
            manifest_path=manifest_path,
            clip_index=req.clip_index,
            mode=req.mode,
            visibility=req.visibility,
            interval_hours=req.interval_hours,
        )
        return {"ok": True, "published": res}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/media/{video_id}/{filename}")
def serve_media(video_id: str, filename: str) -> FileResponse:
    target = (CLIPS_DIR / video_id / filename).resolve()
    if not str(target).startswith(str(CLIPS_DIR.resolve())) or not target.is_file():
        raise HTTPException(status_code=404, detail="Media file not found")
    return FileResponse(target)


# ---------------------------------------------------------------------------
# AutoPilot Automated Discovery, Clipping & US/UK Prime-Time Scheduling
# ---------------------------------------------------------------------------

_AUTOPILOT_LOCK = threading.Lock()
_AUTOPILOT_RUNNING = False


def run_autopilot_job(trigger: str = "schedule") -> dict[str, Any]:
    global _AUTOPILOT_RUNNING
    with _AUTOPILOT_LOCK:
        if _AUTOPILOT_RUNNING:
            return {"ok": False, "detail": "AutoPilot is already running."}
        _AUTOPILOT_RUNNING = True

    cfg = autopilot.load_config()
    job_id = f"auto_{uuid.uuid4().hex[:8]}"
    job = {
        "job_id": job_id,
        "source": "AutoPilot",
        "title": f"AutoPilot ({trigger}): Searching for viral video...",
        "video_id": None,
        "platform": "youtube_shorts",
        "stage": "queued",
        "status": "running",
        "progress": 5,
        "clips_count": 0,
        "error": None,
        "logs": [f"[{dt.datetime.now().strftime('%H:%M:%S')}] AutoPilot started ({trigger}). Searching YouTube for viral videos..."],
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "finished_at": None,
    }
    with JOBS_LOCK:
        JOBS[job_id] = job

    def _worker() -> None:
        global _AUTOPILOT_RUNNING
        try:
            picked = autopilot.discover_viral_video(cfg)
            append_log(
                job_id,
                f"Picked viral video: '{picked['title']}' ({picked['views']:,} views, {picked['duration']//60}m{picked['duration']%60:02d}s)",
            )
            update_job(job_id, source=picked["url"], title=f"[AutoPilot] {picked['title']}", video_id=picked["video_id"])

            max_clips = int(cfg.get("max_clips", 3))
            instruction = (
                f"Extract {max_clips} viral high-retention Shorts (25-55 seconds each). "
                "Start with an immediate hook, skip sponsors and slow intros, end on a punchline or reveal."
            )
            auto_upload = bool(cfg.get("auto_upload", True))
            visibility = str(cfg.get("visibility", "public"))

            # Mark last_run_iso up front so scheduler won't double-fire while running
            cfg["last_run_iso"] = dt.datetime.now(dt.timezone.utc).isoformat()
            cfg["last_video_id"] = picked["video_id"]
            cfg["last_video_title"] = picked["title"]
            cfg["last_status"] = "running"
            autopilot.save_config(cfg)

            run_job_worker(
                job_id=job_id,
                source=picked["url"],
                platform="youtube_shorts",
                portrait_style="auto",
                instruction=instruction,
                auto_publish=auto_upload,
                publish_target="youtube",
                publish_mode="prime_time",
                visibility=visibility,
                interval_hours=4,
            )

            with JOBS_LOCK:
                final_status = JOBS.get(job_id, {}).get("status", "completed")
                clips_made = JOBS.get(job_id, {}).get("clips_count", 0)

            cfg["last_status"] = final_status
            autopilot.save_config(cfg)
            autopilot.record_history({
                "run_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "trigger": trigger,
                "video_id": picked["video_id"],
                "title": picked["title"],
                "url": picked["url"],
                "views": picked["views"],
                "clips_count": clips_made,
                "status": final_status,
            })
        except Exception as exc:
            append_log(job_id, f"AutoPilot ERROR: {exc}")
            update_job(job_id, stage="error", status="failed", error=str(exc), finished_at=dt.datetime.now(dt.timezone.utc).isoformat())
            cfg["last_status"] = f"failed: {exc}"
            autopilot.save_config(cfg)
        finally:
            with _AUTOPILOT_LOCK:
                _AUTOPILOT_RUNNING = False

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "job": job}


def _autopilot_scheduler_loop() -> None:
    import time
    while True:
        time.sleep(60)
        try:
            cfg = autopilot.load_config()
            if autopilot.is_due_now(cfg) and not _AUTOPILOT_RUNNING:
                run_autopilot_job(trigger="scheduled")
        except Exception:
            continue


@app.on_event("startup")
def _start_autopilot_scheduler() -> None:
    threading.Thread(target=_autopilot_scheduler_loop, daemon=True).start()


@app.get("/api/autopilot")
def api_get_autopilot() -> dict[str, Any]:
    cfg = autopilot.load_config()
    slots_utc = autopilot.compute_prime_time_slots_utc(int(cfg.get("max_clips", 3)))
    slots_ist = [
        dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(autopilot.IST).strftime("%d %b, %I:%M %p IST")
        for s in slots_utc
    ]
    return {
        "config": cfg,
        "running": _AUTOPILOT_RUNNING,
        "upcoming_slots_ist": slots_ist,
        "history": autopilot.load_history()[:15],
    }


@app.post("/api/autopilot/config")
def api_save_autopilot(payload: dict[str, Any]) -> dict[str, Any]:
    cfg = autopilot.load_config()
    for key in ("enabled", "interval_hours", "run_time_ist", "max_clips", "auto_upload", "visibility", "min_views"):
        if key in payload:
            cfg[key] = payload[key]
    if "queries" in payload:
        raw_q = payload["queries"]
        if isinstance(raw_q, str):
            cfg["queries"] = [line.strip() for line in raw_q.splitlines() if line.strip()]
        elif isinstance(raw_q, list):
            cfg["queries"] = [str(x).strip() for x in raw_q if str(x).strip()]
    autopilot.save_config(cfg)
    return {"ok": True, "config": cfg}


@app.post("/api/autopilot/run-now")
def api_run_autopilot_now() -> dict[str, Any]:
    res = run_autopilot_job(trigger="manual")
    if not res.get("ok"):
        raise HTTPException(status_code=409, detail=res.get("detail", "AutoPilot already running"))
    return res


# ---------------------------------------------------------------------------
# Direct Instagram Reels, Facebook Reels & X (Twitter) Upload Route
# ---------------------------------------------------------------------------

class SocialUploadRequest(BaseModel):
    platform: str  # "instagram" | "facebook" | "x" | "all"
    clip_index: int | None = None


@app.post("/api/projects/{video_id}/social-upload")
def api_social_upload(video_id: str, req: SocialUploadRequest) -> dict[str, Any]:
    reload_env()
    manifest_path = CLIPS_DIR / video_id / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Project not found")

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    clips = [c for c in data.get("clips", []) if req.clip_index is None or c.get("index") == req.clip_index]
    if not clips:
        raise HTTPException(status_code=404, detail="Clip not found")

    plat = req.platform.strip().lower()
    if plat == "all":
        platforms = []
        if social_uploader.instagram_is_configured():
            platforms.append("instagram")
        if social_uploader.facebook_is_configured():
            platforms.append("facebook")
        if social_uploader.x_is_configured():
            platforms.append("x")
        if not platforms:
            raise HTTPException(status_code=400, detail="Configure Instagram, Facebook, or X in Settings first.")
    elif plat in ("instagram", "facebook", "x"):
        platforms = [plat]
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported platform: {plat}")

    results: list[dict[str, Any]] = []
    errors: list[str] = []
    for clip in clips:
        vpath = Path(clip["video_path"])
        title = clip.get("title", "").strip()
        desc = clip.get("description", "").strip()
        caption = f"{title}\n\n{desc}" if desc and desc != title else title
        social_links = clip.setdefault("social_posts", {})
        social_errors = clip.setdefault("social_errors", {})

        for p in platforms:
            try:
                if p == "x":
                    res = social_uploader.upload_to_x(vpath, title)
                elif p == "facebook":
                    res = social_uploader.upload_to_facebook_reel(vpath, caption)
                else:
                    res = social_uploader.upload_to_instagram_reel(vpath, caption)
                social_links[p] = res.get("url") or "posted"
                social_errors.pop(p, None)
                results.append({"clip_index": clip["index"], **res})
            except Exception as exc:
                err_msg = str(exc)[:220]
                social_errors[p] = err_msg
                errors.append(f"{p} (clip #{clip['index']}): {err_msg}")

    manifest_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    if errors and not results:
        raise HTTPException(status_code=400, detail=" | ".join(errors))
    return {"ok": True, "uploaded": results, "errors": errors}

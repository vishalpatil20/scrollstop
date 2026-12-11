#!/usr/bin/env python3
"""
Direct Social Media Uploaders for ScrollStop Studio
===================================================
Supports direct 1-click video posting from localhost (no Docker / no Postiz):
  1. X (Twitter)     — Official v1.1 chunked MP4 upload + v2 Tweet (OAuth 1.0a)
  2. Facebook Reels  — Official Meta Graph API binary Reels upload (rupload)
  3. Instagram Reels — Official Meta Graph API Reels publish (uses auto-expiring
                       1-hour temp HTTPS URL so Meta's servers can ingest localhost MP4s)
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import requests
from requests_oauthlib import OAuth1

GRAPH_VERSION = "v21.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"


# ---------------------------------------------------------------------------
# 1. X (Twitter) Direct Video Upload (OAuth 1.0a)
# ---------------------------------------------------------------------------

def x_is_configured() -> bool:
    return all(
        os.getenv(k, "").strip()
        for k in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET")
    )


def _x_auth() -> OAuth1:
    return OAuth1(
        os.getenv("X_API_KEY", "").strip(),
        os.getenv("X_API_SECRET", "").strip(),
        os.getenv("X_ACCESS_TOKEN", "").strip(),
        os.getenv("X_ACCESS_SECRET", "").strip(),
    )


def upload_to_x(video_path: Path, caption: str) -> dict[str, Any]:
    if not x_is_configured():
        raise ValueError("X (Twitter) keys are not configured. Add them in Settings -> Direct Social Publishing.")
    if not video_path.is_file():
        raise FileNotFoundError(f"Video not found: {video_path}")

    auth = _x_auth()
    media_url = "https://upload.twitter.com/1.1/media/upload.json"
    total_bytes = video_path.stat().st_size

    # INIT
    init_resp = requests.post(
        media_url,
        auth=auth,
        data={
            "command": "INIT",
            "total_bytes": total_bytes,
            "media_type": "video/mp4",
            "media_category": "tweet_video",
        },
        timeout=30,
    )
    init_resp.raise_for_status()
    media_id = init_resp.json()["media_id_string"]

    # APPEND in 4MB chunks
    chunk_size = 4 * 1024 * 1024
    seg = 0
    with video_path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            app_resp = requests.post(
                media_url,
                auth=auth,
                data={"command": "APPEND", "media_id": media_id, "segment_index": seg},
                files={"media": chunk},
                timeout=120,
            )
            app_resp.raise_for_status()
            seg += 1

    # FINALIZE
    fin_resp = requests.post(
        media_url,
        auth=auth,
        data={"command": "FINALIZE", "media_id": media_id},
        timeout=30,
    )
    fin_resp.raise_for_status()
    info = fin_resp.json().get("processing_info")

    # Poll until video processing finishes
    while info and info.get("state") in ("pending", "in_progress"):
        wait_sec = int(info.get("check_after_secs", 5))
        time.sleep(min(wait_sec, 10))
        st_resp = requests.get(
            media_url,
            auth=auth,
            params={"command": "STATUS", "media_id": media_id},
            timeout=30,
        )
        st_resp.raise_for_status()
        info = st_resp.json().get("processing_info")
        if info and info.get("state") == "failed":
            raise RuntimeError(f"X video processing failed: {info.get('error')}")

    # Create Tweet (v2)
    text = caption.strip()[:280]
    tw_resp = requests.post(
        "https://api.twitter.com/2/tweets",
        auth=auth,
        json={"text": text, "media": {"media_ids": [media_id]}},
        timeout=30,
    )
    if not tw_resp.ok:
        raise RuntimeError(f"X tweet creation failed ({tw_resp.status_code}): {tw_resp.text}")
    tw_data = tw_resp.json().get("data", {})
    tweet_id = tw_data.get("id")
    return {
        "platform": "x",
        "id": tweet_id,
        "url": f"https://x.com/i/status/{tweet_id}" if tweet_id else None,
    }


# ---------------------------------------------------------------------------
# 2. Facebook Page Reels Direct Upload (Binary rupload)
# ---------------------------------------------------------------------------

def facebook_is_configured() -> bool:
    return bool(os.getenv("FB_PAGE_ID", "").strip() and os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip())


def upload_to_facebook_reel(video_path: Path, caption: str) -> dict[str, Any]:
    if not facebook_is_configured():
        raise ValueError("Facebook Page ID / Access Token not configured. Add them in Settings.")
    if not video_path.is_file():
        raise FileNotFoundError(f"Video not found: {video_path}")

    page_id = os.getenv("FB_PAGE_ID", "").strip()
    token = os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
    file_size = video_path.stat().st_size

    # Step 1: Initialize upload session
    start_resp = requests.post(
        f"{GRAPH_BASE}/{page_id}/video_reels",
        data={"upload_phase": "start", "access_token": token},
        timeout=30,
    )
    if not start_resp.ok:
        raise RuntimeError(f"Facebook Reels init failed ({start_resp.status_code}): {start_resp.text}")
    start_data = start_resp.json()
    video_id = start_data["video_id"]
    upload_url = start_data.get("upload_url") or f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{video_id}"

    # Step 2: Binary upload directly from local disk
    with video_path.open("rb") as fh:
        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {token}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Type": "application/octet-stream",
            },
            data=fh,
            timeout=300,
        )
    if not up_resp.ok:
        raise RuntimeError(f"Facebook Reels binary upload failed ({up_resp.status_code}): {up_resp.text}")

    # Step 3: Publish Reel
    fin_resp = requests.post(
        f"{GRAPH_BASE}/{page_id}/video_reels",
        data={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": caption.strip()[:2200],
            "access_token": token,
        },
        timeout=60,
    )
    if not fin_resp.ok:
        raise RuntimeError(f"Facebook Reels publish failed ({fin_resp.status_code}): {fin_resp.text}")
    return {
        "platform": "facebook",
        "id": video_id,
        "url": f"https://www.facebook.com/reel/{video_id}",
    }


# ---------------------------------------------------------------------------
# 3. Instagram Reels Direct Upload (Official Meta Resumable Binary Upload)
# ---------------------------------------------------------------------------

def instagram_is_configured() -> bool:
    return bool(os.getenv("IG_USER_ID", "").strip() and os.getenv("IG_ACCESS_TOKEN", "").strip())


def _prepare_ig_mp4(video_path: Path) -> tuple[Path, bool]:
    """
    Ensure the MP4 meets Instagram Reels API strict limits (<=89s, 30fps, compact bitrate)
    so Meta's rupload endpoint never rejects large 60fps or >90s clips with ProcessingFailedError.
    Returns (path_to_upload, should_delete_temp).
    """
    import subprocess
    import tempfile

    size_bytes = video_path.stat().st_size
    try:
        dur = float(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
            text=True,
        ).strip())
    except Exception:
        dur = 0.0

    # If already compact (<16 MB) and within IG's 89s safe limit, upload as-is
    if size_bytes <= 16 * 1024 * 1024 and (dur == 0.0 or dur <= 89.0):
        return video_path, False

    tmp = tempfile.NamedTemporaryFile(suffix="_ig.mp4", delete=False)
    tmp_path = Path(tmp.name)
    tmp.close()

    cmd = [
        "ffmpeg", "-y",
        "-i", str(video_path),
    ]
    if dur > 89.0:
        cmd += ["-t", "89"]
    cmd += [
        "-r", "30",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "24",
        "-maxrate", "2200k",
        "-bufsize", "4400k",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "48000",
        "-ac", "2",
        "-movflags", "+faststart",
        str(tmp_path),
    ]
    subprocess.run(cmd, capture_output=True, text=True, check=True)
    return tmp_path, True


def upload_to_instagram_reel(video_path: Path, caption: str) -> dict[str, Any]:
    """
    Upload an Instagram Reel directly from localhost using Meta's official
    resumable binary upload protocol (rupload.facebook.com/ig-api-upload) —
    no third-party file hosting needed!
    """
    if not instagram_is_configured():
        raise ValueError("Instagram Business Account ID / Access Token not configured. Add them in Settings.")
    if not video_path.is_file():
        raise FileNotFoundError(f"Video not found: {video_path}")

    ig_user_id = os.getenv("IG_USER_ID", "").strip()
    token = os.getenv("IG_ACCESS_TOKEN", "").strip()
    upload_path, cleanup_tmp = _prepare_ig_mp4(video_path)
    file_size = upload_path.stat().st_size

    try:
        # Step 1: Create resumable IG Reels media container
        create_resp = requests.post(
            f"{GRAPH_BASE}/{ig_user_id}/media",
            data={
                "media_type": "REELS",
                "upload_type": "resumable",
                "caption": caption.strip()[:2200],
                "share_to_feed": "true",
                "access_token": token,
            },
            timeout=60,
        )
        if not create_resp.ok:
            raise RuntimeError(f"Instagram Reels init failed ({create_resp.status_code}): {create_resp.text}")
        create_data = create_resp.json()
        creation_id = create_data["id"]
        upload_uri = create_data.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{GRAPH_VERSION}/{creation_id}"

        # Step 2: Upload MP4 bytes directly to Meta's rupload endpoint
        with upload_path.open("rb") as fh:
            up_resp = requests.post(
                upload_uri,
                headers={
                    "Authorization": f"OAuth {token}",
                    "offset": "0",
                    "file_size": str(file_size),
                    "Content-Type": "application/octet-stream",
                },
                data=fh,
                timeout=300,
            )
        if not up_resp.ok:
            raise RuntimeError(f"Instagram Reels binary upload failed ({up_resp.status_code}): {up_resp.text}")
    finally:
        if cleanup_tmp and upload_path.exists():
            upload_path.unlink(missing_ok=True)

    # Step 3: Poll until Meta finishes processing the Reel
    for _ in range(36):  # up to ~3 minutes
        time.sleep(5)
        st = requests.get(
            f"{GRAPH_BASE}/{creation_id}",
            params={"fields": "status_code,status", "access_token": token},
            timeout=30,
        )
        if not st.ok:
            continue
        code = st.json().get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram Reels processing failed: {st.json()}")
    else:
        raise RuntimeError("Instagram Reels processing timed out after 3 minutes.")

    # Step 4: Publish the Reel
    pub_resp = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media_publish",
        data={"creation_id": creation_id, "access_token": token},
        timeout=60,
    )
    if not pub_resp.ok:
        raise RuntimeError(f"Instagram Reels publish failed ({pub_resp.status_code}): {pub_resp.text}")
    media_id = pub_resp.json().get("id")
    reel_url = "https://www.instagram.com/"
    if media_id:
        try:
            p_resp = requests.get(
                f"{GRAPH_BASE}/{media_id}",
                params={"fields": "permalink", "access_token": token},
                timeout=15,
            )
            if p_resp.ok and p_resp.json().get("permalink"):
                reel_url = p_resp.json()["permalink"]
        except Exception:
            pass
    return {
        "platform": "instagram",
        "id": media_id,
        "url": reel_url,
    }

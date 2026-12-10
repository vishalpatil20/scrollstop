#!/usr/bin/env python3
"""
Direct YouTube Data API v3 Uploader for ClipStudio
==================================================
Handles OAuth2 login, token refresh, channel info, and resumable MP4 uploads
(with optional native YouTube scheduling via `publishAt`).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

ROOT_DIR = Path(__file__).resolve().parent
YT_DIR = ROOT_DIR / "data" / "youtube"
CLIENT_SECRET_FILE = YT_DIR / "client_secret.json"
TOKEN_FILE = YT_DIR / "token.json"

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]

# Keep active OAuth flows keyed by state for web callback
_PENDING_FLOWS: dict[str, Flow] = {}


def ensure_dir() -> None:
    YT_DIR.mkdir(parents=True, exist_ok=True)


def has_client_secret() -> bool:
    return CLIENT_SECRET_FILE.is_file()


def save_client_secret(raw_bytes: bytes) -> None:
    ensure_dir()
    data = json.loads(raw_bytes.decode("utf-8"))
    if "installed" not in data and "web" not in data:
        raise ValueError("Invalid Google OAuth JSON: expected 'installed' or 'web' credentials.")
    CLIENT_SECRET_FILE.write_bytes(raw_bytes)


def get_credentials() -> Credentials | None:
    if not TOKEN_FILE.is_file():
        return None
    creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    return creds if (creds and creds.valid) else None


def disconnect() -> None:
    if TOKEN_FILE.is_file():
        TOKEN_FILE.unlink()


def create_auth_url(redirect_uri: str) -> str:
    if not has_client_secret():
        raise FileNotFoundError("Upload your Google OAuth client_secret.json in Settings first.")
    # Allow http://localhost for local OAuth callback
    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
    flow = Flow.from_client_secrets_file(
        str(CLIENT_SECRET_FILE),
        scopes=SCOPES,
        redirect_uri=redirect_uri,
    )
    auth_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    _PENDING_FLOWS[state] = flow
    return auth_url


def finish_oauth_callback(full_callback_url: str, state: str) -> dict[str, Any]:
    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
    flow = _PENDING_FLOWS.pop(state, None)
    if flow is None:
        raise ValueError("OAuth session expired or invalid state. Please click 'Connect YouTube' again.")
    flow.fetch_token(authorization_response=full_callback_url)
    creds = flow.credentials
    ensure_dir()
    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    return get_channel_info()


def get_channel_info() -> dict[str, Any]:
    creds = get_credentials()
    if not creds:
        return {"connected": False, "has_client_secret": has_client_secret(), "channel_title": None, "channel_id": None}
    try:
        yt = build("youtube", "v3", credentials=creds)
        resp = yt.channels().list(part="snippet", mine=True).execute()
        items = resp.get("items", [])
        if items:
            ch = items[0]
            return {
                "connected": True,
                "has_client_secret": has_client_secret(),
                "channel_title": ch["snippet"]["title"],
                "channel_id": ch["id"],
            }
        return {"connected": True, "has_client_secret": has_client_secret(), "channel_title": "Connected Account", "channel_id": None}
    except Exception as exc:
        return {"connected": False, "has_client_secret": has_client_secret(), "error": str(exc)}


def upload_video(
    video_path: Path,
    title: str,
    description: str,
    tags: list[str],
    visibility: str = "private",
    publish_at_iso: str | None = None,
    category_id: str = "22",  # People & Blogs (safe default for Shorts)
) -> dict[str, Any]:
    creds = get_credentials()
    if not creds:
        raise RuntimeError("YouTube account is not connected. Click 'Connect YouTube' in Settings first.")
    if not video_path.is_file():
        raise FileNotFoundError(f"Video file not found: {video_path}")

    # Native YouTube scheduling requires privacyStatus='private' + publishAt
    status_body: dict[str, Any] = {
        "privacyStatus": "private" if publish_at_iso else visibility,
        "selfDeclaredMadeForKids": False,
    }
    if publish_at_iso:
        status_body["publishAt"] = publish_at_iso

    body = {
        "snippet": {
            "title": (title.strip() or "Short Clip")[:100],
            "description": description.strip(),
            "tags": [t.strip().lstrip("#") for t in tags if t.strip()][:15],
            "categoryId": category_id,
        },
        "status": status_body,
    }

    yt = build("youtube", "v3", credentials=creds)
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True, chunksize=4 * 1024 * 1024)
    request = yt.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        _status, response = request.next_chunk()

    yt_video_id = response.get("id")
    return {
        "youtube_video_id": yt_video_id,
        "url": f"https://youtube.com/shorts/{yt_video_id}" if yt_video_id else None,
        "privacyStatus": status_body["privacyStatus"],
        "publishAt": publish_at_iso,
    }

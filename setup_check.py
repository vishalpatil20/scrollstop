#!/usr/bin/env python3
"""Health check for the yt-dlp + autoclip + postiz-app clipping pipeline."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
VENV_BIN = ROOT / ".venv" / "bin"


def check_cmd(name: str, args: list[str]) -> tuple[bool, str]:
    exe = VENV_BIN / name if (VENV_BIN / name).exists() else shutil.which(name)
    if not exe:
        return False, "not found"
    try:
        out = subprocess.run([str(exe), *args], capture_output=True, text=True, timeout=10, check=False)
        first = (out.stdout.strip() or out.stderr.strip()).splitlines()[0] if (out.stdout or out.stderr) else "ok"
        return out.returncode == 0, first
    except Exception as exc:
        return False, str(exc)


def main() -> None:
    env_path = ROOT / ".env"
    if env_path.exists():
        load_dotenv(env_path)

    print("=== YouTube Clipping Pipeline Health Check ===\n")

    # 1. Local tools
    for label, cmd, args in [
        ("yt-dlp", "yt-dlp", ["--version"]),
        ("autoclip", "autoclip", ["--version"]),
        ("ffmpeg", "ffmpeg", ["-version"]),
    ]:
        ok, detail = check_cmd(cmd, args)
        mark = "OK" if ok else "MISSING"
        print(f"  [{mark}] {label:10s} -> {detail}")

    # 2. LLM configuration
    provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
    key_var = {
        "gemini": "API_GEMINI_API_KEY",
        "openai": "API_OPENAI_API_KEY",
        "deepseek": "API_DEEPSEEK_API_KEY",
        "dashscope": "API_DASHSCOPE_API_KEY",
    }.get(provider)
    if provider in ("ollama", "lmstudio"):
        print(f"  [OK] llm        -> local provider '{provider}' (no cloud key needed)")
    elif key_var and os.getenv(key_var, "").strip():
        print(f"  [OK] llm        -> {provider} ({key_var} is set)")
    else:
        print(f"  [TODO] llm      -> Set {key_var or 'LLM API key'} in .env (current provider: {provider})")

    # 3. Postiz API connectivity
    postiz_url = os.getenv("POSTIZ_API_URL", "http://localhost:4007/api/public/v1").strip().rstrip("/")
    postiz_key = os.getenv("POSTIZ_API_KEY", "").strip()
    yt_id = os.getenv("POSTIZ_YOUTUBE_INTEGRATION_ID", "").strip()

    if not postiz_key:
        print(f"  [TODO] postiz   -> Set POSTIZ_API_KEY in .env (URL: {postiz_url})")
    else:
        try:
            r = requests.get(f"{postiz_url}/integrations", headers={"Authorization": postiz_key}, timeout=5)
            if r.ok:
                print(f"  [OK] postiz     -> Connected to {postiz_url}")
            else:
                print(f"  [WARN] postiz   -> HTTP {r.status_code} from {postiz_url}")
        except Exception as exc:
            print(f"  [OFFLINE] postiz -> Cannot reach {postiz_url} ({exc})")

    if yt_id:
        print(f"  [OK] youtube_id -> {yt_id}")
    else:
        print("  [TODO] youtube_id -> Run `.venv/bin/python pipeline.py list-channels` once Postiz is running")

    print()


if __name__ == "__main__":
    main()

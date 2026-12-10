#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

echo "=== ScrollStop / ClipStudio Installer ==="

for cmd in git python3 ffmpeg; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERROR: '$cmd' is required. Please install it first."
    exit 1
  fi
done

echo "[1/4] Cloning upstream repositories (yt-dlp, autoclip, postiz-app)..."
[ -d yt-dlp ]     || git clone --depth 1 https://github.com/yt-dlp/yt-dlp.git
[ -d autoclip ]   || git clone --depth 1 https://github.com/zhouxiaoka/autoclip.git
[ -d postiz-app ] || git clone --depth 1 https://github.com/gitroomhq/postiz-app.git

echo "[2/4] Creating Python virtual environment (.venv)..."
if command -v uv >/dev/null 2>&1; then
  uv venv .venv --python 3.12 || uv venv .venv
  PIP_CMD="uv pip install --python .venv/bin/python"
else
  python3 -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
  PIP_CMD=".venv/bin/pip install"
fi

echo "[3/4] Installing dependencies (yt-dlp, autoclip, faster-whisper, YouTube API)..."
grep -v '^yt-dlp' autoclip/requirements.txt > /tmp/autoclip_reqs.txt
$PIP_CMD -r /tmp/autoclip_reqs.txt -e "./yt-dlp[default]" python-dotenv google-api-python-client google-auth-oauthlib "faster-whisper==1.2.1" "av>=11,<19"
$PIP_CMD --no-deps -e ./autoclip
rm -f /tmp/autoclip_reqs.txt

echo "[4/4] Preparing .env configuration..."
if [ ! -f .env ]; then
  cp .env.example .env
fi

chmod +x start_ui.sh pipeline.py setup_check.py

echo ""
echo "Setup complete!"
echo "Next step: run ./start_ui.sh and open http://localhost:8765"
echo "Then go to the Settings tab to add your Gemini API key and connect YouTube."

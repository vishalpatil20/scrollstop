---
name: scrollstop-studio
description: Install, configure, verify, and launch ScrollStop Studio — a local zero-terminal web dashboard that combines yt-dlp, AutoClip, faster-whisper, FFmpeg top-banner overlays, AI YouTube SEO tags/hashtags, and direct YouTube Data API v3 uploading & scheduling.
---

# ScrollStop Studio — Agent Installation & Setup Skill

Use this skill when a user asks you to install, set up, configure, or launch **ScrollStop Studio** (`https://github.com/vishalpatil20/scrollstop`).

## 1. Prerequisites Check

Before installing, verify the user's machine has:
- `git`
- `python3` (3.11 or 3.12 recommended)
- `ffmpeg` and `ffprobe`
- Optional (faster installs): `uv`

Check in one command:
```bash
which git python3 ffmpeg ffprobe && python3 --version
```
If `ffmpeg` is missing:
- **Ubuntu/Debian:** `sudo apt update && sudo apt install -y ffmpeg`
- **macOS:** `brew install ffmpeg`
- **Windows:** `winget install Gyan.FFmpeg`

---

## 2. Clone & Install

If not already inside the cloned repo, clone it and run the automated installer:

```bash
git clone https://github.com/vishalpatil20/scrollstop.git
cd scrollstop
chmod +x install.sh start_ui.sh
./install.sh
```

What `./install.sh` does automatically:
1. Shallow-clones `yt-dlp`, `zhouxiaoka/autoclip`, and `gitroomhq/postiz-app`.
2. Creates a Python virtual environment at `.venv/`.
3. Installs `yt-dlp[default]` (including `yt-dlp-ejs`), `autoclip`, `faster-whisper==1.2.1` + `av>=11,<19` (for local offline transcription fallback if YouTube rate-limits subtitles), `google-api-python-client`, `google-auth-oauthlib`, and `python-dotenv`.
4. Copies `.env.example` to `.env` if `.env` does not exist.

> **Important Note on Dependency Pinning:** `autoclip/requirements.txt` pins an older `yt-dlp` version. `install.sh` intentionally strips the pinned `yt-dlp` line, installs `-e ./yt-dlp[default]`, and then installs `autoclip` with `--no-deps -e ./autoclip` so the newest local `yt-dlp` is used without version conflicts.

---

## 3. Launch the Local Web Dashboard

Start the FastAPI server on port `8765` (run as a background daemon):

```bash
.venv/bin/uvicorn ui_server:app --host 0.0.0.0 --port 8765
```
Or via the launcher script:
```bash
./start_ui.sh
```

---

## 4. Verify Installation

Run these health checks to confirm everything is working before handing off to the user:

```bash
curl -s http://localhost:8765/api/health
curl -s http://localhost:8765/api/system-health
```

Expected:
- `GET /` returns `HTTP 200`
- `yt_dlp.ok == true`, `autoclip.ok == true`, `ffmpeg.ok == true`
- `/api/system-health` returns live CPU %, RAM, free disk GB, and active processes.

---

## 5. Guide the User Through Final Browser-Only Setup (No Terminal Needed)

Once `http://localhost:8765` is running, instruct the user to open **http://localhost:8765 → Settings** and complete these two steps:

### A. AI Model Setup (Free Gemini Tier Recommended)
1. Get a free API key at **https://aistudio.google.com/apikey**.
2. In **Settings → Section 1 (AI Model & Branding Settings)**:
   - **AI Provider:** `Google Gemini`
   - **Model Name:** `gemini-3.5-flash-lite` *(avoid retired `gemini-2.5-flash` for new keys)*
   - **Gemini API Key:** paste the key
   - **Top Banner Brand Name:** set their channel name (e.g. `SCROLLSTOP` or their own brand)
   - Click **Save AI & General Settings**.
   - *(Alternative: choose `OpenAI`, `DeepSeek`, or local `Ollama` for 100% offline clipping.)*

### B. Direct YouTube Upload Setup (Free, No Docker Needed)
1. Open **https://console.cloud.google.com/** signed into the Google account that owns their YouTube channel, and select or create a project.
2. Go to **APIs & Services → Library** → search **YouTube Data API v3** → click **Enable**.
3. Go to **Google Auth Platform → Overview → Get Started** (External) → then **Audience → Test users → + Add users** and add their **exact Gmail address** → **Save**.
4. Go to **Clients → + Create client → Web application**.
5. Under **Authorized redirect URIs**, add:
   ```
   http://localhost:8765/api/youtube/oauth-callback
   ```
6. Click **Create → Download JSON**.
7. Back in **http://localhost:8765 → Settings → Section 2 (Direct YouTube Upload)**:
   - Upload the downloaded `client_secret.json`
   - Click **Connect YouTube** → click **Continue** on Google's unverified personal app warning → approve YouTube permissions.
8. Verify that all 5 top status pills (`yt-dlp`, `AutoClip`, `FFmpeg`, `AI Model`, `YouTube Direct`) turn **green (`Ready`)**.

---

## 6. Key Operational Notes & Troubleshooting

- **Daily Quota:** Free YouTube Data API v3 projects get **10,000 units/day** (`1,600` units per upload = **6 direct uploads/day**). Gemini Flash-Lite free tier easily handles 6–15+ clips/day (~15K tokens per Short).
- **Unverified OAuth App:** Videos uploaded via an unverified personal Google OAuth app default to **Private** until the user flips them to Public/Scheduled in YouTube Studio (or verifies the OAuth app).
- **Error 403 `access_denied` during Google login:** User forgot to add their Gmail under **Google Auth Platform → Audience → Test users**.
- **Error 403 `YouTube Data API v3 has not been used`:** User needs to enable **YouTube Data API v3** in **APIs & Services → Library** for the same project.
- **YouTube Subtitle `HTTP 429`:** Handled automatically — `ui_server.py` downloads video separately from subtitles and falls back to local `faster-whisper` transcription.
- **Disk Space:** Remind the user to periodically clear old folders in `workspace/downloads/` and `workspace/clips/` after uploading.

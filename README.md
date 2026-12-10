# ScrollStop Studio — Local AI YouTube Shorts Pipeline

Turn any long YouTube video (or local `.mp4`) into ready-to-post **9:16 YouTube Shorts** with burned-in captions, a custom top hook banner, AI-generated viral titles, `#hashtags`, 15 SEO tags, and **1-click direct upload & native scheduling to YouTube** — all from a clean local web dashboard.

Powered by **`yt-dlp`** + **`AutoClip`** + **YouTube Data API v3** *(with optional **`Postiz`** support)*.

## Features
- **Zero-terminal Web UI** (`http://localhost:8765`) with **Create Clips**, **My Clips**, **Health**, and **Settings** tabs
- **Smart Download (`yt-dlp`)** with automatic subtitle fallback to local `faster-whisper`
- **AI Highlight Clipping (`AutoClip`)** — works with free **Google Gemini** (`gemini-3.5-flash-lite`), OpenAI, DeepSeek, or free local Ollama
- **Auto YouTube SEO** — generates punchy `#Shorts` titles, descriptions with `#hashtags`, source credits, and 12–15 SEO tags
- **Auto Top Hook Banner** — burns a crisp brand badge + hook headline onto the top of every 9:16 Short via FFmpeg
- **Direct YouTube Upload & Native Scheduling** — no Docker required (6 free API uploads/day)
- **Live Health Tab** — monitor CPU, RAM, free disk space, active FFmpeg/AutoClip workers, and total AI tokens

## Quick Setup (Linux / macOS)

### Prerequisites
- `git`, `python3` (3.11 or 3.12), and `ffmpeg`

### 1. Install
```bash
git clone <YOUR_REPO_URL>
cd <YOUR_REPO_FOLDER>
chmod +x install.sh
./install.sh
```

### 2. Launch the Web UI
```bash
./start_ui.sh
```
Open **http://localhost:8765** in your browser.

### 3. Configure in the Settings Tab (2 Minutes)
1. **AI Model:** Get a free Gemini API key from [aistudio.google.com/apikey](https://aistudio.google.com/apikey), paste it in **Settings**, set your **Top Banner Brand Name**, and click **Save**.
2. **Connect YouTube:** Follow the built-in 6-step guide in **Settings → Direct YouTube Upload** to upload your Google OAuth `client_secret.json` and click **Connect YouTube**.
3. **Create Clips:** Paste any YouTube link and click **Start Clipping**!

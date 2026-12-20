# ReClip

A self-hosted, open-source video and audio downloader with a clean web UI. Paste links from YouTube, TikTok, Instagram, Twitter/X, and 1000+ other sites — download as MP4 or MP3.

![Python](https://img.shields.io/badge/python-3.11+-blue)
![License](https://img.shields.io/badge/license-MIT-green)

https://github.com/user-attachments/assets/419d3e50-c933-444b-8cab-a9724986ba05

![ReClip MP3 Mode](assets/preview-mp3.png)

## Features

- Download videos from 1000+ supported sites (via [yt-dlp](https://github.com/yt-dlp/yt-dlp))
- MP4 video or MP3 audio extraction
- Quality/resolution picker
- Bulk downloads — paste multiple URLs at once
- YouTube playlist expansion
- Reliable Twitter/X video and audio downloads
- Automatic URL deduplication
- Clean, responsive UI — no frameworks, no build step
- Single Python file backend

## Quick Start

Use Python 3.11+ with venv support and ffmpeg. The launcher installs Flask and yt-dlp in a project-local virtual environment.

```bash
brew install python ffmpeg    # or apt install python3 python3-venv ffmpeg
git clone https://github.com/bradycoye/reclip.git
cd reclip
./reclip.sh
```

Open **http://localhost:8899**.

Or run the production-ready Docker setup:

```bash
docker compose up -d --build
```

Downloads are kept in a persistent Docker volume. ReClip refreshes yt-dlp at startup so supported sites keep working; set `RECLIP_NO_UPDATE=1` to skip that update. Direct private-network URLs are blocked by default; trusted local instances can opt in with `RECLIP_ALLOW_PRIVATE_URLS=1`.

For an internet-facing host behind a local reverse proxy, bind ReClip to loopback and install the included container egress guard:

```bash
cp .env.example .env
sudo install -m 755 deploy/reclip-egress-guard.sh /usr/local/sbin/reclip-egress-guard
sudo install -m 644 deploy/reclip-egress-guard.service /etc/systemd/system/
sudo install -m 644 deploy/reclip-egress-guard.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now reclip-egress-guard.service reclip-egress-guard.timer
docker compose -f docker-compose.yml -f deploy/docker-compose.production.yml up -d --build
sudo systemctl start reclip-egress-guard.service
```

## Usage

1. Paste one or more video URLs into the input box
2. Choose **MP4** (video) or **MP3** (audio)
3. Click **Fetch** to load video info and thumbnails
4. Select quality/resolution if available
5. Click **Download** on individual videos, or **Download All**

## Supported Sites

Anything [yt-dlp supports](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md), including:

YouTube, TikTok, Instagram, Twitter/X, Reddit, Facebook, Vimeo, Twitch, Dailymotion, SoundCloud, Loom, Streamable, Pinterest, Tumblr, Threads, LinkedIn, and many more.

## Stack

- **Backend:** Python + Flask
- **Frontend:** Vanilla HTML/CSS/JS (single file, no build step)
- **Download engine:** [yt-dlp](https://github.com/yt-dlp/yt-dlp) + [ffmpeg](https://ffmpeg.org/)
- **Dependencies:** 2 (Flask, yt-dlp)

## Tests

After local setup, activate the environment so the integration test uses the same yt-dlp as the app. It requires ffmpeg and ffprobe and serves a generated clip on loopback only.

```bash
source venv/bin/activate
python -m unittest discover -s tests -v
```

## Disclaimer

This tool is intended for personal use only. Please respect copyright laws and the terms of service of the platforms you download from. The developers are not responsible for any misuse of this tool.

## License

[MIT](LICENSE)

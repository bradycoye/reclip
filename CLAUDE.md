# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the app

```bash
./reclip.sh              # creates venv on first run, installs flask+yt-dlp, starts server
PORT=9000 ./reclip.sh    # override port (default 8899)
HOST=0.0.0.0 python3 app.py   # bind all interfaces (reclip.sh defaults to 127.0.0.1)
docker compose up -d --build
python3 -m unittest discover -s tests -v
```

External binaries are required on PATH: `yt-dlp` and `ffmpeg` (install via `brew` / `apt`). `reclip.sh` refuses to start if either is missing.

There is no frontend build step. Backend tests use the standard-library `unittest` runner.

## Architecture

ReClip is a thin Flask wrapper around the `yt-dlp` CLI. The whole backend is one file (`app.py`) and the frontend is one Jinja template (`templates/index.html`) with inline CSS/JS — no framework, no bundler.

**Twitter/X is a special case.** Twitter URLs are dispatched to the public **FxTwitter** v2 API (`api.fxtwitter.com/2/status/<id>`) to resolve a post to validated `video.twimg.com` MP4 variants, then downloaded with `urllib` (no yt-dlp involvement). Audio mode downloads the smallest variant before running ffmpeg. Detection is host-based via `is_twitter_url`, and Twitter format IDs are derived from resolution and bitrate.

**YouTube playlists are expanded first.** `POST /api/playlist` uses yt-dlp's flat-playlist mode and the frontend turns the result into normal individual cards. Playlist fetch failures must remain visible without leaving the Fetch button disabled.

**Request flow** (all in `app.py`):
1. `POST /api/playlist` — expands a playlist into individual video URLs.
2. `POST /api/info` — returns metadata plus a deduplicated list of video formats.
3. `POST /api/download` — assigns a random `job_id`, stores `{status, url, title}` in the in-memory `jobs` dict, spawns a **daemon thread** running `run_download`, and returns the id immediately.
4. `GET /api/status/<job_id>` — frontend polls this until `status == "done"` or `"error"`.
5. `GET /api/file/<job_id>` — streams the file via `send_file` with the sanitized title as the download name.

**Job state lives only in memory.** The `jobs` dict is process-local and not persisted, so a restart drops all in-flight and completed jobs. Downloads are capped at three concurrent workers. Terminal fields (`file`/`filename` or `error`) must be assigned before publishing the terminal `status`, which the polling routes treat as the readiness signal. Completed jobs and files expire after one hour on the next request.

**Download output convention.** `run_download` writes to `downloads/<job_id>.%(ext)s` so the job id is the only thing that ties a request to its file. After yt-dlp finishes, it picks the `.mp4` or `.mp3` based on `format_choice` and deletes the rest. The original title is reapplied only at download time as a sanitized name capped at 100 characters; the file on disk keeps the job-id name. Failed Twitter/X downloads clean up partial files.

**Format selection.**
- `format == "audio"` → `-x --audio-format mp3`
- `format == "video"` with `format_id` → `-f <id>+bestaudio/best --merge-output-format mp4`
- `format == "video"` without `format_id` → `-f bestvideo+bestaudio/best --merge-output-format mp4`

**Timeouts.** Info fetch: 60s. Download: 300s (5 min). Both are hard `subprocess` timeouts — long videos on slow connections will fail here, not at the HTTP layer.

**Public deployment guardrails.** User-supplied URLs resolve only to public IP addresses by default, yt-dlp downloads are capped at 2 GB, and Twitter media is restricted to HTTPS on `video.twimg.com`. Set `RECLIP_ALLOW_PRIVATE_URLS=1` only for a trusted local instance that intentionally downloads from private-network hosts.

## Things to watch when changing code

- Keep the backend in the single `app.py` file unless there is a compelling reason to change the project's intentionally small structure.
- The frontend has no build step; edit `templates/index.html` directly. Frontend JS calls `/api/playlist`, `/api/info`, `/api/download`, `/api/status/<id>`, and `/api/file/<id>`.
- If you add fields to a job, preserve the terminal-state publication order described above.
- `DOWNLOAD_DIR` is never cleaned up; completed files accumulate. If adding cleanup, don't delete a file while its job is still reachable via `/api/file/<job_id>`.

import os
import re
import uuid
import glob
import ipaddress
import json
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
from flask import Flask, request, jsonify, send_file, render_template

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
DOWNLOAD_DIR = os.path.join(os.path.dirname(__file__), "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

jobs = {}

TWITTER_HOSTS = {
    "x.com",
    "www.x.com",
    "m.x.com",
    "mobile.x.com",
    "twitter.com",
    "www.twitter.com",
    "m.twitter.com",
    "mobile.twitter.com",
}
TWITTER_MEDIA_HOSTS = {"video.twimg.com"}
FXTWITTER_API = "https://api.fxtwitter.com/2/status"
MAX_TWITTER_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024
TWITTER_DOWNLOAD_TIMEOUT = 300
MAX_CONCURRENT_DOWNLOADS = 3
MAX_GENERIC_FILESIZE = "2G"
MAX_GENERIC_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024
GENERIC_DOWNLOAD_TIMEOUT = 300
JOB_TTL_SECONDS = 60 * 60
MAX_JOB_RESERVATION_BYTES = 4 * 1024 * 1024 * 1024
MAX_TOTAL_DOWNLOAD_BYTES = 12 * 1024 * 1024 * 1024
MAX_RETAINED_JOBS = 500
MAX_URL_LENGTH = 4096
MAX_TITLE_LENGTH = 500
MAX_FORMAT_ID_LENGTH = 256
ALLOW_PRIVATE_URLS = os.environ.get("RECLIP_ALLOW_PRIVATE_URLS") == "1"

download_slots = threading.BoundedSemaphore(MAX_CONCURRENT_DOWNLOADS)
job_state_lock = threading.RLock()


class UserFacingError(RuntimeError):
    """An expected failure whose message is safe to show in the UI."""


class DownloadTooLarge(UserFacingError):
    """A download exceeded the service's storage limit."""


def request_data():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def text_field(data, key, default=""):
    value = data.get(key, default)
    return value.strip() if isinstance(value, str) else default


def validate_http_url(url, require_public=True):
    try:
        parsed = urlparse(url)
        parsed.port
    except ValueError as exc:
        raise UserFacingError("Enter a valid http:// or https:// URL") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise UserFacingError("Enter a valid http:// or https:// URL")
    if parsed.username or parsed.password:
        raise UserFacingError("Enter a valid http:// or https:// URL")
    if require_public and not ALLOW_PRIVATE_URLS:
        host = (parsed.hostname or "").lower()
        if host == "localhost" or host.endswith(".localhost"):
            raise UserFacingError("Private-network URLs are not allowed")
        try:
            addresses = {ipaddress.ip_address(host)}
        except ValueError:
            try:
                addresses = {
                    ipaddress.ip_address(item[4][0].split("%", 1)[0])
                    for item in socket.getaddrinfo(
                        host,
                        parsed.port or (443 if parsed.scheme == "https" else 80),
                        type=socket.SOCK_STREAM,
                    )
                }
            except (socket.gaierror, ValueError) as exc:
                raise UserFacingError("Could not resolve this URL") from exc
        if not addresses or any(not address.is_global for address in addresses):
            raise UserFacingError("Private-network URLs are not allowed")
    return parsed


def safe_filename(title, path):
    cleaned = "".join(
        char for char in title.strip()
        if char.isprintable() and char not in r'\/:*?"<>|'
    )[:100].strip().rstrip(".")
    ext = os.path.splitext(path)[1]
    return f"{cleaned}{ext}" if cleaned else os.path.basename(path)


def cleanup_job_files(job_id):
    for path in glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*")):
        try:
            os.remove(path)
        except OSError:
            pass
    return not glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*"))


def set_job_error(job, message):
    with job_state_lock:
        job["error"] = message
        job["finished_at"] = time.time()
        job["status"] = "error"


def set_job_done(job, path):
    with job_state_lock:
        job["file"] = path
        job["filename"] = safe_filename(job.get("title", ""), path)
        job["finished_at"] = time.time()
        job["status"] = "done"


def cleanup_expired_jobs():
    with job_state_lock:
        cutoff = time.time() - JOB_TTL_SECONDS
        for job_id, job in list(jobs.items()):
            if job.get("status") not in {"done", "error"} or job.get("finished_at", 0) > cutoff:
                continue
            if cleanup_job_files(job_id):
                jobs.pop(job_id, None)

        # A restart clears the in-memory job table, but completed and partial
        # files live in the persistent download volume. Remove those old
        # orphaned files, while never touching an active download.
        for path in glob.glob(os.path.join(DOWNLOAD_DIR, "*")):
            if not os.path.isfile(path) or os.path.basename(path).startswith("."):
                continue
            job_id = os.path.basename(path).split(".", 1)[0]
            if job_id in jobs:
                continue
            try:
                # ctime is local filesystem metadata and cannot be future-dated
                # by a remote server's Last-Modified header as mtime can.
                if os.path.getctime(path) <= cutoff and job_id not in jobs:
                    os.remove(path)
            except OSError:
                pass


def is_twitter_url(url):
    try:
        parsed = validate_http_url(url, require_public=False)
    except UserFacingError:
        return False
    return (parsed.hostname or "").lower() in TWITTER_HOSTS


def parse_tweet_id(url):
    if not is_twitter_url(url):
        return None
    path = urlparse(url).path
    m = re.search(r"/(?:i/web/)?status(?:es)?/(\d{2,20})(?:/|$)", path)
    return m.group(1) if m else None


def fxtwitter_fetch(tweet_id):
    req = urllib.request.Request(
        f"{FXTWITTER_API}/{tweet_id}",
        headers={"User-Agent": "reclip/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UserFacingError("This post was not found or is private") from exc
        raise UserFacingError("Twitter/X is temporarily unavailable") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise UserFacingError("Could not reach Twitter/X — try again") from exc

    if len(raw) > 2 * 1024 * 1024:
        raise UserFacingError("Twitter/X returned an invalid response")
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UserFacingError("Twitter/X returned an invalid response") from exc
    if not isinstance(data, dict) or data.get("code") != 200:
        raise UserFacingError("This Twitter/X post is unavailable")
    tweet = data.get("status") or data.get("tweet")
    if not isinstance(tweet, dict):
        raise UserFacingError("Twitter/X returned an invalid response")
    return tweet


def _variant_dimensions(url):
    match = re.search(r"/(\d+)x(\d+)/", url)
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


def _as_nonnegative_int(value):
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


def validate_twitter_media_url(url):
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise UserFacingError("Twitter/X returned an invalid video URL") from exc
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() not in TWITTER_MEDIA_HOSTS
        or port not in {None, 443}
        or parsed.username
        or parsed.password
    ):
        raise UserFacingError("Twitter/X returned an invalid video URL")
    return url


def twitter_variants(tweet):
    videos = ((tweet.get("media") or {}).get("videos") or [])
    if not videos or not isinstance(videos[0], dict):
        raise UserFacingError("No video was found in this Twitter/X post")

    video = videos[0]
    variants = []
    for item in video.get("formats") or []:
        if not isinstance(item, dict) or item.get("container") != "mp4":
            continue
        media_url = item.get("url")
        if not isinstance(media_url, str):
            continue
        try:
            validate_twitter_media_url(media_url)
        except UserFacingError:
            continue
        width, height = _variant_dimensions(media_url)
        variants.append({
            "url": media_url,
            "width": _as_nonnegative_int(item.get("width")) or width,
            "height": _as_nonnegative_int(item.get("height")) or height,
            "bitrate": _as_nonnegative_int(item.get("bitrate")),
            "codec": item.get("codec") or "",
        })

    variants.sort(
        key=lambda item: (
            item["height"],
            item["width"],
            item["bitrate"],
            item["codec"] == "h264",
            item["url"],
        ),
        reverse=True,
    )
    id_counts = {}
    for item in variants:
        base_id = f"tw-{item['height']}-{item['bitrate']}"
        duplicate = id_counts.get(base_id, 0)
        id_counts[base_id] = duplicate + 1
        item["id"] = base_id if duplicate == 0 else f"{base_id}-{duplicate}"
    if not variants:
        raise UserFacingError("No downloadable MP4 was found in this Twitter/X post")
    return video, variants


def twitter_info(url):
    tweet_id = parse_tweet_id(url)
    if not tweet_id:
        raise UserFacingError("Enter a valid Twitter/X post URL")
    tweet = fxtwitter_fetch(tweet_id)
    video, variants = twitter_variants(tweet)
    author = tweet.get("author") or {}
    return {
        "title": tweet.get("text", "")[:120],
        "thumbnail": video.get("thumbnail_url", ""),
        "duration": int(video.get("duration") or 0),
        "uploader": author.get("name", ""),
        "formats": [
            {
                "id": item["id"],
                "label": f"{item['height']}p" if item["height"] else "video",
                "height": item["height"],
            }
            for item in variants
        ],
    }


class TwitterRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_twitter_media_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_twitter_media(url, destination):
    validate_twitter_media_url(url)
    partial = f"{destination}.part"
    opener = urllib.request.build_opener(TwitterRedirectHandler())
    req = urllib.request.Request(url, headers={"User-Agent": "reclip/1.0"})
    started = time.monotonic()
    total = 0
    try:
        with opener.open(req, timeout=30) as response:
            validate_twitter_media_url(response.geturl())
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
            if content_type not in {"video/mp4", "application/octet-stream"}:
                raise UserFacingError("Twitter/X returned an invalid video file")
            length = _as_nonnegative_int(response.headers.get("Content-Length"))
            if length > MAX_TWITTER_DOWNLOAD_BYTES:
                raise UserFacingError("This Twitter/X video is too large to download")

            with open(partial, "wb") as output:
                while True:
                    if time.monotonic() - started > TWITTER_DOWNLOAD_TIMEOUT:
                        raise UserFacingError("Twitter/X download timed out")
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_TWITTER_DOWNLOAD_BYTES:
                        raise UserFacingError("This Twitter/X video is too large to download")
                    output.write(chunk)
        if not total:
            raise UserFacingError("Twitter/X returned an empty video file")
        if length and total != length:
            raise UserFacingError("Twitter/X returned an incomplete video file")
        os.replace(partial, destination)
    except UserFacingError:
        raise
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
        raise UserFacingError("Could not download this Twitter/X video — try again") from exc
    finally:
        try:
            os.remove(partial)
        except OSError:
            pass


def run_twitter_download(job_id, url, format_choice, format_id):
    job = jobs[job_id]
    try:
        tweet_id = parse_tweet_id(url)
        if not tweet_id:
            raise UserFacingError("Enter a valid Twitter/X post URL")
        tweet = fxtwitter_fetch(tweet_id)
        _, variants = twitter_variants(tweet)

        if format_choice == "audio":
            chosen = min(
                variants,
                key=lambda item: (
                    item["height"] or float("inf"),
                    item["bitrate"] or float("inf"),
                ),
            )
        elif format_id:
            chosen = next((item for item in variants if item["id"] == format_id), None)
            if not chosen:
                raise UserFacingError("That video quality is no longer available — fetch it again")
        else:
            chosen = variants[0]

        mp4_path = os.path.join(DOWNLOAD_DIR, f"{job_id}.mp4")
        download_twitter_media(chosen["url"], mp4_path)

        if format_choice == "audio":
            mp3_path = os.path.join(DOWNLOAD_DIR, f"{job_id}.mp3")
            mp3_partial = os.path.join(DOWNLOAD_DIR, f"{job_id}.part.mp3")
            result = subprocess.run(
                ["ffmpeg", "-y", "-i", mp4_path, "-vn", "-ab", "192k", mp3_partial],
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode != 0:
                raise UserFacingError("Audio extraction failed")
            os.replace(mp3_partial, mp3_path)
            os.remove(mp4_path)
            final = mp3_path
        else:
            final = mp4_path

        set_job_done(job, final)
    except subprocess.TimeoutExpired:
        cleanup_job_files(job_id)
        set_job_error(job, "Audio extraction timed out")
    except UserFacingError as exc:
        cleanup_job_files(job_id)
        set_job_error(job, str(exc))
    except Exception:
        app.logger.exception("Unexpected Twitter/X download failure")
        cleanup_job_files(job_id)
        set_job_error(job, "Twitter/X download failed — try again")


def parse_ytdlp_json(stdout):
    """Parse yt-dlp JSON output.

    With ``-j`` yt-dlp prints one JSON object per line. Some extractors
    emit multiple videos even with ``--no-playlist``, so stdout contains
    several objects and a plain ``json.loads`` raises "Extra data".
    Return the first valid object.
    """
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    raise ValueError("yt-dlp returned no data")


def job_files_size(job_id):
    total = 0
    for path in glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*")):
        try:
            if os.path.isfile(path):
                total += os.path.getsize(path)
        except OSError:
            continue
    return total


def projected_download_bytes(extra_job=False):
    active_ids = {
        job_id for job_id, job in jobs.items()
        if job.get("status") == "downloading"
    }
    active_sizes = {job_id: 0 for job_id in active_ids}
    total = 0
    for path in glob.glob(os.path.join(DOWNLOAD_DIR, "*")):
        try:
            if not os.path.isfile(path):
                continue
            size = os.path.getsize(path)
        except OSError:
            continue
        job_id = os.path.basename(path).split(".", 1)[0]
        if job_id in active_sizes:
            active_sizes[job_id] += size
        else:
            total += size
    total += sum(
        max(MAX_JOB_RESERVATION_BYTES, size)
        for size in active_sizes.values()
    )
    if extra_job:
        total += MAX_JOB_RESERVATION_BYTES
    return total


def stop_download_process(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            process.kill()
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()


def run_ytdlp_download(command, job_id, timeout=GENERIC_DOWNLOAD_TIMEOUT):
    # Set a per-file operating-system limit before yt-dlp starts, then also
    # watch the combined size of fragments and merged output. The wrapper is a
    # separate single-threaded Python process so it is safe to use from Flask's
    # background download threads.
    limit_runner = (
        "import os,resource,sys; "
        "limit=int(sys.argv[1]); "
        "resource.setrlimit(resource.RLIMIT_FSIZE,(limit,limit)); "
        "os.execvp(sys.argv[2],sys.argv[2:])"
    )
    limited_command = [
        sys.executable,
        "-c",
        limit_runner,
        str(MAX_GENERIC_DOWNLOAD_BYTES),
        *command,
    ]
    process = subprocess.Popen(
        limited_command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout
    completed = False
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                stdout, stderr = process.communicate(timeout=min(0.25, remaining))
                break
            except subprocess.TimeoutExpired:
                if job_files_size(job_id) > MAX_GENERIC_DOWNLOAD_BYTES:
                    raise DownloadTooLarge("This download is too large (2 GB limit)")

        total_size = job_files_size(job_id)
        size_error = (
            total_size >= MAX_GENERIC_DOWNLOAD_BYTES
            or "file too large" in stderr.lower()
            or "file size limit exceeded" in stderr.lower()
            or "errno 27" in stderr.lower()
            or process.returncode == -getattr(signal, "SIGXFSZ", 25)
        )
        if process.returncode != 0 and size_error:
            raise DownloadTooLarge("This download is too large (2 GB limit)")
        if total_size >= MAX_GENERIC_DOWNLOAD_BYTES:
            raise DownloadTooLarge("This download is too large (2 GB limit)")
        completed = True
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    finally:
        if not completed:
            stop_download_process(process)


def run_download(job_id, url, format_choice, format_id):
    if is_twitter_url(url):
        run_twitter_download(job_id, url, format_choice, format_id)
        return

    job = jobs[job_id]
    out_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")

    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--max-filesize",
        MAX_GENERIC_FILESIZE,
        "--no-mtime",
        "-o",
        out_template,
    ]

    if format_choice == "audio":
        cmd += ["-x", "--audio-format", "mp3"]
    elif format_id:
        cmd += [
            "-f",
            f"{format_id}+bestaudio/best",
            "--merge-output-format",
            "mp4",
            "--remux-video",
            "mp4",
        ]
    else:
        cmd += [
            "-f",
            "bestvideo+bestaudio/best",
            "--merge-output-format",
            "mp4",
            "--remux-video",
            "mp4",
        ]

    cmd += ["--", url]

    try:
        result = run_ytdlp_download(cmd, job_id)
        if result.returncode != 0:
            cleanup_job_files(job_id)
            error = result.stderr.strip().split("\n")[-1] or "Download failed — try again"
            set_job_error(job, error)
            return

        files = glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*"))
        if not files:
            set_job_error(job, "Download completed but no file was found")
            return

        if format_choice == "audio":
            target = [f for f in files if f.endswith(".mp3")]
            if not target:
                cleanup_job_files(job_id)
                set_job_error(job, "Download completed but MP3 conversion failed")
                return
            chosen = target[0]
        else:
            target = [f for f in files if f.endswith(".mp4")]
            if not target:
                cleanup_job_files(job_id)
                set_job_error(job, "Download completed but MP4 conversion failed")
                return
            chosen = target[0]

        for f in files:
            if f != chosen:
                try:
                    os.remove(f)
                except OSError:
                    pass

        set_job_done(job, chosen)
    except DownloadTooLarge as exc:
        cleanup_job_files(job_id)
        set_job_error(job, str(exc))
    except subprocess.TimeoutExpired:
        cleanup_job_files(job_id)
        set_job_error(job, "Download timed out (5 min limit)")
    except Exception:
        app.logger.exception("Unexpected yt-dlp download failure")
        cleanup_job_files(job_id)
        set_job_error(job, "Download failed — try again")


def run_download_with_slot(job_id, url, format_choice, format_id):
    try:
        run_download(job_id, url, format_choice, format_id)
    finally:
        download_slots.release()


@app.before_request
def remove_expired_downloads():
    cleanup_expired_jobs()


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({"error": "Request is too large"}), 413


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request_data()
    url = text_field(data, "url")
    if not url:
        return jsonify({"error": "No URL provided"}), 400
    if len(url) > MAX_URL_LENGTH:
        return jsonify({"error": "URL is too long"}), 400
    try:
        validate_http_url(url)
    except UserFacingError as exc:
        return jsonify({"error": str(exc)}), 400

    if is_twitter_url(url):
        try:
            return jsonify(twitter_info(url))
        except Exception as e:
            return jsonify({"error": str(e)}), 400

    cmd = ["yt-dlp", "--no-playlist", "-j", "--", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": result.stderr.strip().split("\n")[-1]}), 400

        info = parse_ytdlp_json(result.stdout)

        # Build quality options — keep best format per resolution
        best_by_height = {}
        for f in info.get("formats", []):
            height = f.get("height")
            if height and f.get("vcodec", "none") != "none":
                tbr = f.get("tbr") or 0
                if height not in best_by_height or tbr > (best_by_height[height].get("tbr") or 0):
                    best_by_height[height] = f

        formats = []
        for height, f in best_by_height.items():
            formats.append({
                "id": f["format_id"],
                "label": f"{height}p",
                "height": height,
            })
        formats.sort(key=lambda x: x["height"], reverse=True)

        return jsonify({
            "title": info.get("title", ""),
            "thumbnail": info.get("thumbnail", ""),
            "duration": info.get("duration"),
            "uploader": info.get("uploader", ""),
            "formats": formats,
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching video info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/playlist", methods=["POST"])
def get_playlist_info():
    data = request_data()
    url = text_field(data, "url")
    if not url:
        return jsonify({"error": "No URL provided"}), 400
    if len(url) > MAX_URL_LENGTH:
        return jsonify({"error": "URL is too long"}), 400
    try:
        validate_http_url(url)
    except UserFacingError as exc:
        return jsonify({"error": str(exc)}), 400

    cmd = ["yt-dlp", "--flat-playlist", "-J", "--", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": result.stderr.strip().split("\n")[-1]}), 400

        info = json.loads(result.stdout)
        entries = info.get("entries", [])
        urls = []
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_url = entry.get("webpage_url") or entry.get("url")
            if isinstance(entry_url, str) and entry_url.startswith(("http://", "https://")):
                if entry_url not in seen:
                    seen.add(entry_url)
                    urls.append(entry_url)
        return jsonify({"urls": urls})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching playlist info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/download", methods=["POST"])
def start_download():
    data = request_data()
    url = text_field(data, "url")
    format_choice = text_field(data, "format", "video")
    format_id = data.get("format_id")
    title = text_field(data, "title")

    if not url:
        return jsonify({"error": "No URL provided"}), 400
    if len(url) > MAX_URL_LENGTH:
        return jsonify({"error": "URL is too long"}), 400
    try:
        validate_http_url(url)
    except UserFacingError as exc:
        return jsonify({"error": str(exc)}), 400
    if format_choice not in {"video", "audio"}:
        return jsonify({"error": "Format must be video or audio"}), 400
    if format_id is not None and not isinstance(format_id, str):
        return jsonify({"error": "Invalid quality selection"}), 400
    if isinstance(format_id, str) and len(format_id) > MAX_FORMAT_ID_LENGTH:
        return jsonify({"error": "Invalid quality selection"}), 400
    title = title[:MAX_TITLE_LENGTH]
    if not download_slots.acquire(blocking=False):
        return jsonify({"error": "Too many downloads are running — try again shortly"}), 429

    job_id = uuid.uuid4().hex[:10]
    with job_state_lock:
        if len(jobs) >= MAX_RETAINED_JOBS:
            capacity_error = "Too many recent downloads — try again later"
        elif projected_download_bytes(extra_job=True) > MAX_TOTAL_DOWNLOAD_BYTES:
            capacity_error = "Download storage is temporarily full — try again later"
        else:
            capacity_error = None
            jobs[job_id] = {
                "status": "downloading",
                "url": url,
                "title": title,
                "created_at": time.time(),
            }

    if capacity_error:
        download_slots.release()
        return jsonify({"error": capacity_error}), 503

    thread = threading.Thread(
        target=run_download_with_slot,
        args=(job_id, url, format_choice, format_id),
    )
    thread.daemon = True
    try:
        thread.start()
    except Exception:
        jobs.pop(job_id, None)
        download_slots.release()
        raise

    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def check_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify({
        "status": job["status"],
        "error": job.get("error"),
        "filename": job.get("filename"),
    })


@app.route("/api/file/<job_id>")
def download_file(job_id):
    job = jobs.get(job_id)
    if not job or job["status"] != "done":
        return jsonify({"error": "File not ready"}), 404
    return send_file(job["file"], as_attachment=True, download_name=job["filename"])


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=port)

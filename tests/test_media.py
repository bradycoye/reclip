"""Exercise the installed media tools without relying on an external site."""

import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import app as reclip


@unittest.skipUnless(
    all(shutil.which(tool) for tool in ("yt-dlp", "ffmpeg", "ffprobe")),
    "requires yt-dlp, ffmpeg and ffprobe on PATH",
)
class MediaTest(unittest.TestCase):
    def test_local_clip_round_trip(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root, "source")
            source.mkdir()
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=160x90",
                "-f", "lavfi", "-i", "sine", "-t", "1", "-c:v", "mpeg4",
                "-c:a", "aac", str(source / "clip.mp4"),
            ], check=True, timeout=15)
            handler = partial(SimpleHTTPRequestHandler, directory=str(source))
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    url = f"http://127.0.0.1:{server.server_port}/clip.mp4"
                    with (
                        patch.object(reclip, "DOWNLOAD_DIR", root),
                        patch.object(reclip, "jobs", {}),
                        patch.object(reclip, "ALLOW_PRIVATE_URLS", True),
                    ):
                        self.check_formats(url)
                finally:
                    server.shutdown()
                    thread.join()

    def check_formats(self, url):
        client = reclip.app.test_client()
        info = client.post("/api/info", json={"url": url})
        self.assertEqual(info.status_code, 200, info.get_json())
        for mode, ext, codecs in [
            ("video", "mp4", {"mpeg4", "aac"}),
            ("audio", "mp3", {"mp3"}),
        ]:
            with self.subTest(mode=mode):
                reclip.jobs[mode] = {"status": "downloading", "title": "Sample"}
                reclip.run_download(mode, url, mode, None)
                status = client.get(f"/api/status/{mode}").get_json()
                self.assertEqual(status["status"], "done", status)
                with client.get(f"/api/file/{mode}") as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(f"Sample.{ext}", response.headers["Content-Disposition"])
                    streams = subprocess.check_output([
                        "ffprobe", "-v", "error", "-show_entries", "stream=codec_name",
                        "-of", "json", "pipe:0",
                    ], input=response.data, timeout=15)
                    self.assertEqual(
                        {s["codec_name"] for s in json.loads(streams)["streams"]}, codecs
                    )

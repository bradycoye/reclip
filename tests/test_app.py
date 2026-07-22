import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

import app as reclip


class FakeResponse:
    def __init__(self, body, url="https://video.twimg.com/video.mp4", headers=None):
        self.body = body
        self.url = url
        self.headers = headers or {
            "Content-Type": "video/mp4",
            "Content-Length": str(len(body)),
        }
        self.offset = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, size=-1):
        if size < 0:
            size = len(self.body) - self.offset
        chunk = self.body[self.offset:self.offset + size]
        self.offset += len(chunk)
        return chunk

    def geturl(self):
        return self.url


def sample_tweet():
    return {
        "text": "A public video post",
        "author": {"name": "Example Author"},
        "media": {
            "videos": [{
                "thumbnail_url": "https://pbs.twimg.com/thumb.jpg",
                "duration": 12.8,
                "formats": [
                    {
                        "url": "https://video.twimg.com/path/1280x720/high.mp4",
                        "container": "mp4",
                        "codec": "h264",
                        "bitrate": 2_000_000,
                    },
                    {
                        "url": "https://video.twimg.com/path/640x360/low.mp4",
                        "container": "mp4",
                        "codec": "h264",
                        "bitrate": 500_000,
                    },
                    {
                        "url": "https://video.twimg.com/path/master.m3u8",
                        "container": "m3u8",
                    },
                    {
                        "url": "https://example.com/untrusted.mp4",
                        "container": "mp4",
                        "bitrate": 3_000_000,
                    },
                ],
            }],
        },
    }


class ReclipTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.download_patch = mock.patch.object(reclip, "DOWNLOAD_DIR", self.tempdir.name)
        self.private_url_patch = mock.patch.object(reclip, "ALLOW_PRIVATE_URLS", True)
        self.download_patch.start()
        self.private_url_patch.start()
        reclip.jobs.clear()
        reclip.app.config.update(TESTING=True)
        self.client = reclip.app.test_client()

    def tearDown(self):
        self.private_url_patch.stop()
        self.download_patch.stop()
        self.tempdir.cleanup()

    def test_parse_ytdlp_json_skips_noise_and_uses_first_object(self):
        stdout = 'warning text\n{"title":"first"}\n{"title":"second"}\n'
        self.assertEqual(reclip.parse_ytdlp_json(stdout)["title"], "first")
        with self.assertRaises(ValueError):
            reclip.parse_ytdlp_json("warning only\n")

    def test_twitter_url_and_tweet_id_validation(self):
        accepted = [
            "https://x.com/NASA/status/2077094038226743406",
            "https://mobile.twitter.com/NASA/statuses/2077094038226743406/photo/1",
            "https://twitter.com/i/web/status/2077094038226743406",
            "http://m.x.com/user/status/12",
        ]
        for url in accepted:
            with self.subTest(url=url):
                self.assertTrue(reclip.is_twitter_url(url))
                self.assertIsNotNone(reclip.parse_tweet_id(url))

        rejected = [
            "https://x.com.evil.example/user/status/2077094038226743406",
            "https://x.com/user/status/not-a-number",
            "ftp://x.com/user/status/2077094038226743406",
            "https://user@example.com/x/status/2077094038226743406",
            "https://x.com/user/status/1",
        ]
        for url in rejected:
            with self.subTest(url=url):
                self.assertIsNone(reclip.parse_tweet_id(url))

    def test_fxtwitter_fetch_uses_v2_status_shape(self):
        payload = json.dumps({"code": 200, "status": {"id": "123"}}).encode()
        response = FakeResponse(payload)
        with mock.patch("app.urllib.request.urlopen", return_value=response) as urlopen:
            self.assertEqual(reclip.fxtwitter_fetch("123"), {"id": "123"})
        self.assertEqual(urlopen.call_args.args[0].full_url, f"{reclip.FXTWITTER_API}/123")

    def test_fxtwitter_fetch_maps_not_found_to_friendly_error(self):
        error = urllib.error.HTTPError("url", 404, "not found", {}, None)
        with mock.patch("app.urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(reclip.UserFacingError, "not found or is private"):
                reclip.fxtwitter_fetch("123")

    def test_twitter_variants_are_safe_sorted_and_stable(self):
        video, variants = reclip.twitter_variants(sample_tweet())
        self.assertEqual(video["duration"], 12.8)
        self.assertEqual([item["height"] for item in variants], [720, 360])
        self.assertEqual([item["id"] for item in variants], [
            "tw-720-2000000",
            "tw-360-500000",
        ])

    def test_twitter_info_matches_frontend_contract(self):
        with mock.patch("app.fxtwitter_fetch", return_value=sample_tweet()):
            info = reclip.twitter_info("https://x.com/NASA/status/2077094038226743406")
        self.assertEqual(info["title"], "A public video post")
        self.assertEqual(info["uploader"], "Example Author")
        self.assertEqual(info["duration"], 12)
        self.assertEqual(info["formats"][0]["label"], "720p")

    def test_twitter_video_download_honors_selected_variant(self):
        job_id = "twitterjob"
        reclip.jobs[job_id] = {"status": "downloading", "title": "Title"}

        def write_video(url, destination):
            self.assertTrue(url.endswith("low.mp4"))
            with open(destination, "wb") as output:
                output.write(b"video")

        with (
            mock.patch("app.fxtwitter_fetch", return_value=sample_tweet()),
            mock.patch("app.download_twitter_media", side_effect=write_video),
        ):
            reclip.run_twitter_download(
                job_id,
                "https://x.com/NASA/status/2077094038226743406",
                "video",
                "tw-360-500000",
            )

        self.assertEqual(reclip.jobs[job_id]["status"], "done")
        self.assertEqual(reclip.jobs[job_id]["filename"], "Title.mp4")

    def test_twitter_audio_uses_smallest_variant_and_cleans_video(self):
        job_id = "audiojob"
        reclip.jobs[job_id] = {"status": "downloading", "title": "Audio"}
        selected = []

        def write_video(url, destination):
            selected.append(url)
            with open(destination, "wb") as output:
                output.write(b"video")

        def run_ffmpeg(command, **kwargs):
            with open(command[-1], "wb") as output:
                output.write(b"audio")
            return subprocess.CompletedProcess(command, 0, "", "")

        with (
            mock.patch("app.fxtwitter_fetch", return_value=sample_tweet()),
            mock.patch("app.download_twitter_media", side_effect=write_video),
            mock.patch("app.subprocess.run", side_effect=run_ffmpeg),
        ):
            reclip.run_twitter_download(
                job_id,
                "https://x.com/NASA/status/2077094038226743406",
                "audio",
                "tw-720-2000000",
            )

        self.assertTrue(selected[0].endswith("low.mp4"))
        self.assertEqual(reclip.jobs[job_id]["status"], "done")
        self.assertTrue(reclip.jobs[job_id]["file"].endswith(".mp3"))
        self.assertFalse(os.path.exists(os.path.join(self.tempdir.name, f"{job_id}.mp4")))

    def test_twitter_invalid_quality_fails_without_partial_files(self):
        job_id = "badquality"
        reclip.jobs[job_id] = {"status": "downloading", "title": "Video"}
        with mock.patch("app.fxtwitter_fetch", return_value=sample_tweet()):
            reclip.run_twitter_download(
                job_id,
                "https://x.com/NASA/status/2077094038226743406",
                "video",
                "tw-invalid",
            )
        self.assertEqual(reclip.jobs[job_id]["status"], "error")
        self.assertEqual(os.listdir(self.tempdir.name), [])

    def test_twitter_media_download_is_atomic_and_host_limited(self):
        destination = os.path.join(self.tempdir.name, "media.mp4")
        opener = mock.Mock()
        opener.open.return_value = FakeResponse(b"video-bytes")
        with mock.patch("app.urllib.request.build_opener", return_value=opener):
            reclip.download_twitter_media(
                "https://video.twimg.com/path/video.mp4",
                destination,
            )
        with open(destination, "rb") as downloaded:
            self.assertEqual(downloaded.read(), b"video-bytes")
        self.assertFalse(os.path.exists(f"{destination}.part"))

        with self.assertRaises(reclip.UserFacingError):
            reclip.download_twitter_media("https://example.com/video.mp4", destination)

    def test_twitter_media_download_rejects_short_response(self):
        destination = os.path.join(self.tempdir.name, "short.mp4")
        opener = mock.Mock()
        opener.open.return_value = FakeResponse(
            b"short",
            headers={"Content-Type": "video/mp4", "Content-Length": "100"},
        )
        with mock.patch("app.urllib.request.build_opener", return_value=opener):
            with self.assertRaisesRegex(reclip.UserFacingError, "incomplete"):
                reclip.download_twitter_media(
                    "https://video.twimg.com/path/video.mp4",
                    destination,
                )
        self.assertFalse(os.path.exists(destination))
        self.assertFalse(os.path.exists(f"{destination}.part"))

    def test_public_url_validation_blocks_private_and_mixed_dns(self):
        with mock.patch.object(reclip, "ALLOW_PRIVATE_URLS", False):
            with self.assertRaisesRegex(reclip.UserFacingError, "Private-network"):
                reclip.validate_http_url("http://127.0.0.1/video.mp4")

            mixed_dns = [
                (None, None, None, None, ("93.184.216.34", 443)),
                (None, None, None, None, ("10.0.0.1", 443)),
            ]
            with mock.patch("app.socket.getaddrinfo", return_value=mixed_dns):
                with self.assertRaisesRegex(reclip.UserFacingError, "Private-network"):
                    reclip.validate_http_url("https://example.com/video.mp4")

            public_dns = [(None, None, None, None, ("93.184.216.34", 443))]
            with mock.patch("app.socket.getaddrinfo", return_value=public_dns):
                parsed = reclip.validate_http_url("https://example.com/video.mp4")
            self.assertEqual(parsed.hostname, "example.com")

    def test_info_endpoint_parses_multiple_objects_and_uses_option_separator(self):
        info = {
            "title": "First",
            "thumbnail": "https://example.com/thumb.jpg",
            "duration": 10,
            "uploader": "Uploader",
            "formats": [
                {"height": 360, "vcodec": "h264", "tbr": 500, "format_id": "small"},
                {"height": 720, "vcodec": "h264", "tbr": 1000, "format_id": "large"},
            ],
        }
        result = subprocess.CompletedProcess(
            [], 0, json.dumps(info) + "\n" + json.dumps({"title": "Second"}), ""
        )
        with mock.patch("app.subprocess.run", return_value=result) as run:
            response = self.client.post("/api/info", json={"url": "https://example.com/video"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["title"], "First")
        self.assertEqual(response.get_json()["formats"][0]["id"], "large")
        self.assertEqual(run.call_args.args[0][-2:], ["--", "https://example.com/video"])

    def test_playlist_endpoint_deduplicates_full_urls(self):
        payload = {
            "entries": [
                {"webpage_url": "https://www.youtube.com/watch?v=one", "url": "one"},
                {"url": "https://www.youtube.com/watch?v=two"},
                {"webpage_url": "https://www.youtube.com/watch?v=one"},
                {"url": "raw-id-is-ignored"},
            ],
        }
        result = subprocess.CompletedProcess([], 0, json.dumps(payload), "")
        with mock.patch("app.subprocess.run", return_value=result) as run:
            response = self.client.post(
                "/api/playlist",
                json={"url": "https://www.youtube.com/playlist?list=PL123"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["urls"], [
            "https://www.youtube.com/watch?v=one",
            "https://www.youtube.com/watch?v=two",
        ])
        self.assertEqual(run.call_args.args[0][-2:], [
            "--",
            "https://www.youtube.com/playlist?list=PL123",
        ])

    def test_generic_download_uses_safe_name_and_option_separator(self):
        job_id = "genericjob"
        reclip.jobs[job_id] = {"status": "downloading", "title": "x" * 120 + ":bad"}

        def run_ytdlp(command, requested_job_id):
            self.assertEqual(requested_job_id, job_id)
            with open(os.path.join(self.tempdir.name, f"{job_id}.mp4"), "wb") as output:
                output.write(b"video")
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch("app.run_ytdlp_download", side_effect=run_ytdlp) as run:
            reclip.run_download(job_id, "https://example.com/video", "video", None)

        self.assertEqual(reclip.jobs[job_id]["status"], "done")
        self.assertEqual(reclip.jobs[job_id]["filename"], "x" * 100 + ".mp4")
        self.assertEqual(run.call_args.args[0][-2:], ["--", "https://example.com/video"])
        self.assertIn("--max-filesize", run.call_args.args[0])
        self.assertIn("--remux-video", run.call_args.args[0])

    def test_generic_video_rejects_non_mp4_output(self):
        job_id = "webmjob"
        reclip.jobs[job_id] = {"status": "downloading", "title": "Video"}

        def run_ytdlp(command, requested_job_id):
            self.assertEqual(requested_job_id, job_id)
            with open(os.path.join(self.tempdir.name, f"{job_id}.webm"), "wb") as output:
                output.write(b"video")
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch("app.run_ytdlp_download", side_effect=run_ytdlp):
            reclip.run_download(job_id, "https://example.com/video", "video", None)

        self.assertEqual(reclip.jobs[job_id]["status"], "error")
        self.assertIn("MP4 conversion failed", reclip.jobs[job_id]["error"])
        self.assertEqual(os.listdir(self.tempdir.name), [])

    def test_generic_download_has_an_operating_system_file_limit(self):
        job_id = "hardlimit"
        path = os.path.join(self.tempdir.name, f"{job_id}.part")
        command = [
            sys.executable,
            "-c",
            "import sys; open(sys.argv[1], 'wb', buffering=0).write(b'x' * 4096)",
            path,
        ]
        with mock.patch.object(reclip, "MAX_GENERIC_DOWNLOAD_BYTES", 1024):
            with self.assertRaisesRegex(reclip.DownloadTooLarge, "2 GB limit"):
                reclip.run_ytdlp_download(command, job_id, timeout=5)
        self.assertLessEqual(os.path.getsize(path), 1024)

    def test_ytdlp_runner_replaces_invalid_output_and_reaps_on_monitor_error(self):
        result = reclip.run_ytdlp_download(
            [sys.executable, "-c", "import os; os.write(2, b'\\xff')"],
            "invalidutf8",
            timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("\ufffd", result.stderr)

        process = mock.Mock(pid=123)
        process.communicate.side_effect = RuntimeError("monitor failed")
        with (
            mock.patch("app.subprocess.Popen", return_value=process) as popen,
            mock.patch("app.stop_download_process") as stop,
        ):
            with self.assertRaisesRegex(RuntimeError, "monitor failed"):
                reclip.run_ytdlp_download(["yt-dlp"], "monitor", timeout=5)
        self.assertEqual(popen.call_args.kwargs["errors"], "replace")
        stop.assert_called_once_with(process)

    def test_terminal_state_contains_required_fields_and_expires(self):
        job_id = "finishedjob"
        path = os.path.join(self.tempdir.name, f"{job_id}.mp4")
        with open(path, "wb") as output:
            output.write(b"video")
        job = {"status": "downloading", "title": "Finished"}
        reclip.jobs[job_id] = job

        reclip.set_job_done(job, path)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["filename"], "Finished.mp4")
        response = self.client.get(f"/api/file/{job_id}")
        self.assertEqual(response.status_code, 200)
        response.close()

        job["finished_at"] = 0
        reclip.cleanup_expired_jobs()
        self.assertNotIn(job_id, reclip.jobs)
        self.assertFalse(os.path.exists(path))

    def test_cleanup_removes_old_orphans_but_preserves_active_files(self):
        old_orphan = os.path.join(self.tempdir.name, "orphan.part")
        fresh_orphan = os.path.join(self.tempdir.name, "fresh.part")
        active_path = os.path.join(self.tempdir.name, "active.part")
        for path in (old_orphan, fresh_orphan, active_path):
            with open(path, "wb") as output:
                output.write(b"data")
        old_time = time.time() - reclip.JOB_TTL_SECONDS - 10
        os.utime(old_orphan, (old_time, old_time))
        os.utime(active_path, (old_time, old_time))
        reclip.jobs["active"] = {"status": "downloading"}

        def local_ctime(path):
            return time.time() if path == fresh_orphan else old_time

        with mock.patch("app.os.path.getctime", side_effect=local_ctime):
            reclip.cleanup_expired_jobs()

        self.assertFalse(os.path.exists(old_orphan))
        self.assertTrue(os.path.exists(fresh_orphan))
        self.assertTrue(os.path.exists(active_path))

    def test_cleanup_rechecks_concurrent_jobs_and_ignores_remote_mtime(self):
        concurrent_path = os.path.join(self.tempdir.name, "concurrent.part")
        future_path = os.path.join(self.tempdir.name, "future.part")
        for path in (concurrent_path, future_path):
            with open(path, "wb") as output:
                output.write(b"data")
        future_time = time.time() + 365 * 24 * 60 * 60
        os.utime(future_path, (future_time, future_time))

        def local_ctime(path):
            if path == concurrent_path:
                reclip.jobs["concurrent"] = {"status": "downloading"}
            return 0

        with mock.patch("app.os.path.getctime", side_effect=local_ctime):
            reclip.cleanup_expired_jobs()

        self.assertTrue(os.path.exists(concurrent_path))
        self.assertFalse(os.path.exists(future_path))

    def test_cleanup_keeps_job_record_when_file_deletion_fails(self):
        job_id = "retained"
        path = os.path.join(self.tempdir.name, f"{job_id}.mp4")
        with open(path, "wb") as output:
            output.write(b"video")
        reclip.jobs[job_id] = {
            "status": "done",
            "file": path,
            "finished_at": 0,
        }

        with mock.patch("app.os.remove", side_effect=PermissionError):
            reclip.cleanup_expired_jobs()

        self.assertIn(job_id, reclip.jobs)
        self.assertTrue(os.path.exists(path))

    def test_download_endpoint_returns_busy_when_capacity_is_full(self):
        slots = mock.Mock()
        slots.acquire.return_value = False
        with mock.patch.object(reclip, "download_slots", slots):
            response = self.client.post(
                "/api/download",
                json={"url": "https://example.com/video", "format": "video"},
            )
        self.assertEqual(response.status_code, 429)
        self.assertIn("Too many downloads", response.get_json()["error"])

    def test_download_endpoint_bounds_storage_and_retained_jobs(self):
        slots = mock.Mock()
        slots.acquire.return_value = True
        with (
            mock.patch.object(reclip, "download_slots", slots),
            mock.patch.object(reclip, "MAX_TOTAL_DOWNLOAD_BYTES", 1),
        ):
            response = self.client.post(
                "/api/download",
                json={"url": "https://example.com/video", "format": "video"},
            )
        self.assertEqual(response.status_code, 503)
        self.assertIn("storage", response.get_json()["error"])
        slots.release.assert_called_once_with()
        self.assertEqual(reclip.jobs, {})

        slots.reset_mock()
        slots.acquire.return_value = True
        with (
            mock.patch.object(reclip, "download_slots", slots),
            mock.patch.object(reclip, "MAX_RETAINED_JOBS", 0),
        ):
            response = self.client.post(
                "/api/download",
                json={"url": "https://example.com/video", "format": "video"},
            )
        self.assertEqual(response.status_code, 503)
        self.assertIn("recent downloads", response.get_json()["error"])
        slots.release.assert_called_once_with()

    def test_api_rejects_invalid_json_urls_and_formats_without_starting_jobs(self):
        self.assertEqual(self.client.post("/api/info", data="not json").status_code, 400)
        self.assertEqual(
            self.client.post("/api/info", json={"url": "--exec=bad"}).status_code,
            400,
        )
        response = self.client.post(
            "/api/download",
            json={"url": "https://example.com/video", "format": "archive"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(reclip.jobs, {})

    def test_api_limits_request_and_retained_field_sizes(self):
        response = self.client.post(
            "/api/info",
            json={"url": "https://example.com/" + "x" * (70 * 1024)},
        )
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.get_json()["error"], "Request is too large")

        response = self.client.post(
            "/api/info",
            json={"url": "https://example.com/" + "x" * reclip.MAX_URL_LENGTH},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "URL is too long")

        slots = mock.Mock()
        slots.acquire.return_value = True
        thread = mock.Mock()
        with (
            mock.patch.object(reclip, "download_slots", slots),
            mock.patch("app.threading.Thread", return_value=thread),
        ):
            response = self.client.post(
                "/api/download",
                json={
                    "url": "https://example.com/video",
                    "format": "video",
                    "title": "x" * 1000,
                },
            )
        self.assertEqual(response.status_code, 200)
        job = reclip.jobs[response.get_json()["job_id"]]
        self.assertEqual(len(job["title"]), reclip.MAX_TITLE_LENGTH)
        thread.start.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()

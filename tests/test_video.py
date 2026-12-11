import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote

import imageio_ffmpeg
from yt_dlp.networking.exceptions import RequestError

from app import prepare_uploaded_video
from media_worker import (
    SafeRedirect, available_qualities, available_sources, select_sources, upstream_video_error, validate_media_url,
)
from video_service import (
    MAX_SOURCE_BYTES, VideoError, download_disposition, media_times, mp4_movie_duration, parse_share_link,
    requested_export, requested_interval, transcode, uploaded_mp4_duration, valid_media_header,
)


class LinkTests(unittest.TestCase):
    def test_recognizes_public_share_links(self):
        examples = {
            "https://youtu.be/aqz-KE-bpKQ?si=tracking": ("youtube", "https://www.youtube.com/watch?v=aqz-KE-bpKQ"),
            "https://www.youtube.com/shorts/QAVideo0001": ("youtube", "https://www.youtube.com/watch?v=QAVideo0001"),
            "https://vm.tiktok.com/ZTR45GpSF/": ("tiktok", "https://vm.tiktok.com/ZTR45GpSF/"),
            "https://www.instagram.com/reel/Chunk8-jurw/?igsh=tracking": ("instagram", "https://www.instagram.com/reel/Chunk8-jurw/"),
            "https://x.com/test/status/123456/video/2?s=20": ("x", "https://x.com/i/web/status/123456/video/2"),
            "https://www.facebook.com/share/r/Example123/": ("facebook", "https://www.facebook.com/share/r/Example123/"),
        }
        for url, expected in examples.items():
            with self.subTest(url=url):
                result = parse_share_link(url)
                self.assertEqual((result.platform, result.url), expected)

    def test_rejects_urls_outside_public_video_paths(self):
        for url in (
            "file:///example.mp4", "http://www.youtube.com/watch?v=aqz-KE-bpKQ",
            "https://127.0.0.1/media", "https://www.youtube.com.example.org/watch?v=aqz-KE-bpKQ",
            "https://www.youtube.com@example.org/watch?v=aqz-KE-bpKQ",
            "https://www.youtube.com/redirect?q=https://example.org",
        ):
            with self.subTest(url=url), self.assertRaises(VideoError):
                parse_share_link(url)

    def test_applies_same_https_policy_to_redirects(self):
        validate_media_url("https://video.twimg.com/example.mp4")
        for url in ("https://cdninstagram.com.example.org/media", "http://video.twimg.com/example.mp4"):
            with self.subTest(url=url), self.assertRaises(RequestError):
                SafeRedirect().redirect_request(None, None, 302, "", {}, url)

    def test_reports_google_interstitials_without_following_the_redirect(self):
        examples = (
            ("https://www.google.com/sorry/index?continue=opaque", "youtube_verification_required"),
            ("https://accounts.google.com/ServiceLogin?continue=opaque", "youtube_sign_in_required"),
            ("https://consent.google.com/m?continue=opaque", "youtube_consent_required"),
            ("https://www.google.com.example.org/sorry/index", "youtube_redirect_blocked"),
        )
        for url, code in examples:
            with self.subTest(url=url):
                with self.assertRaises(RequestError) as failure:
                    SafeRedirect().redirect_request(None, None, 302, "", {}, url)
                mapped = upstream_video_error("youtube", failure.exception)
                self.assertEqual(mapped.code, code)
                self.assertNotIn("opaque", str(mapped))

    def test_reports_only_the_public_hostname_of_unexpected_redirects(self):
        with self.assertRaises(RequestError) as failure:
            validate_media_url("https://redirect.example.org/path?token=opaque")
        message = str(upstream_video_error("youtube", failure.exception))
        self.assertIn("(redirect.example.org)", message)
        self.assertNotIn("opaque", message)
        with self.assertRaises(RequestError) as local:
            validate_media_url("https://127.0.0.1/path?token=opaque")
        self.assertNotIn("127.0.0.1", str(upstream_video_error("youtube", local.exception)))


class MediaTests(unittest.TestCase):
    def test_uploaded_mp4_is_converted_to_a_named_fragment(self):
        with TemporaryDirectory(prefix="recorte-test-") as directory:
            source = Path(directory) / "video.source"
            subprocess.run([
                imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-nostdin",
                "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=3",
                "-c:v", "libx264", "-f", "mp4", str(source),
            ], check=True, timeout=15)
            self.assertAlmostEqual(uploaded_mp4_duration(source), 3, delta=0.04)
            result, size, disposition = prepare_uploaded_video(source, "Original de prueba", (1, 2), "mp4", 144)
            payload = result.read_bytes()
            self.assertEqual(len(payload), size)
            self.assertAlmostEqual(mp4_movie_duration(payload), 1, delta=0.04)
            self.assertIn('filename="Original de prueba.mp4"', disposition)

    def test_uploaded_file_requires_an_mp4_header_and_duration(self):
        with TemporaryDirectory(prefix="recorte-test-") as directory:
            source = Path(directory) / "video.source"
            for data, code in ((b"not media", "invalid_upload"), (b"\x00\x00\x00\x18ftypisom", "no_duration")):
                with self.subTest(code=code):
                    source.write_bytes(data)
                    with self.assertRaises(VideoError) as failure:
                        uploaded_mp4_duration(source)
                    self.assertEqual(failure.exception.code, code)

    def test_distinguishes_youtube_server_verification_from_video_privacy(self):
        cases = (
            ("Sign in to confirm you’re not a bot.", "youtube_verification_required"),
            ("Private video. Sign in if you have been granted access to this video.", "youtube_private"),
            ("Sign in to confirm your age", "youtube_age_restricted"),
            ("Unable to download API page: HTTP Error 403: Forbidden", "youtube_http_rejection"),
            ("Video unavailable", "youtube_unavailable"),
        )
        for message, code in cases:
            with self.subTest(code=code):
                error = upstream_video_error("youtube", RequestError(message))
                self.assertEqual((error.code, error.status), (code, 422))
        self.assertEqual(upstream_video_error("tiktok", RequestError("HTTP Error 403")).code, "unavailable")

    def test_selects_unmarked_tiktok_video_when_available(self):
        formats = [
            {"format_id": "download", "format_note": "watermarked", "width": 720, "height": 1280,
             "ext": "mp4", "protocol": "https", "url": "https://example.tiktokcdn.com/logo/video.mp4"},
            {"format_id": "play_addr", "width": 360, "height": 640, "ext": "mp4",
             "protocol": "https", "url": "https://example.tiktokcdn.com/play/video.mp4"},
        ]
        videos, audio = available_sources(formats, 10, "tiktok")
        self.assertEqual(available_qualities(videos, audio)["mp4"], [360, 240, 144])
        chosen = select_sources(videos, audio, "mp4", 360, 10)
        self.assertEqual(chosen[0][1]["format_id"], "play_addr")
        self.assertEqual(select_sources(videos, audio, "mp3", 96, 10)[0][1]["format_id"], "play_addr")

    def test_qualities_match_supported_video_and_audio_renditions(self):
        formats = [
            {"width": 1920, "height": 1080, "vcodec": "avc1", "acodec": "none", "ext": "mp4",
             "protocol": "https", "url": "https://example.googlevideo.com/large.mp4",
             "filesize": MAX_SOURCE_BYTES + 1},
            {"width": 1280, "height": 720, "vcodec": "avc1", "acodec": "none", "ext": "mp4",
             "protocol": "https", "url": "https://example.googlevideo.com/video.mp4"},
            {"vcodec": "none", "acodec": "aac", "abr": 145, "ext": "m4a",
             "protocol": "https", "url": "https://example.googlevideo.com/audio.m4a"},
        ]
        videos, audio = available_sources(formats, 60, "youtube")
        choices = available_qualities(videos, audio)
        self.assertEqual(choices["mp4"], [720, 480, 360, 240, 144])
        self.assertEqual(choices["mp3"], [128, 96, 64, 48, 32])
        self.assertEqual(select_sources(videos, audio, "mp4", 720, 60), (
            ("video.source", formats[1]), ("audio.source", formats[2]),
        ))
        self.assertEqual(select_sources(videos, audio, "mp3", 96, 60), (("audio.source", formats[2]),))
        self.assertEqual(available_qualities(videos, [])["mp3"], [])

    def test_tiktok_quality_uses_the_stream_tier_when_post_dimensions_differ(self):
        video = {"format_id": "h264_540p_561123-0", "width": 576, "height": 1024}
        self.assertEqual(available_qualities([video], [])["mp4"], [540, 480, 360, 240, 144])

    def test_validates_requested_format_and_quality(self):
        self.assertEqual(requested_export({}), ("mp4", None))
        self.assertEqual(requested_export({"format": "mp4", "quality": 576}), ("mp4", 576))
        self.assertEqual(requested_export({"format": "mp3", "quality": 96}), ("mp3", 96))
        for fmt, quality in (("html", None), ("mp4", 1440), ("mp3", 720), ("mp4", True)):
            with self.subTest(fmt=fmt, quality=quality), self.assertRaises(VideoError):
                requested_export({"format": fmt, "quality": quality})

    def test_download_filename_preserves_unicode_and_removes_invalid_characters(self):
        title = "Canción de niñez 🎵"
        header = download_disposition(title, "mp3")
        self.assertIn('filename="Cancion de ninez.mp3"', header)
        self.assertEqual(unquote(header.partition("filename*=UTF-8''")[2]), title + ".mp3")

        header = download_disposition('CON.\\clip/\r\n"final".', "mp4")
        name = unquote(header.partition("filename*=UTF-8''")[2])
        self.assertEqual(name, "_CON. clip final.mp4")
        self.assertIn("Pregunta%20con%20emoji", download_disposition("Pregunta ? con emoji 🎵", "mp3"))
        self.assertNotIn("\n", header)
        self.assertLessEqual(len(unquote(download_disposition("🎵" * 180, "mp3").split("''")[1]).encode()), 184)

    def test_validates_and_bounds_timestamps(self):
        self.assertEqual(requested_interval({"start": 0.1, "end": 180.1}), (0.1, 180.1))
        for start, end in ((3, 2), (-1, 3), (1, 182), (True, 5), (1, float("inf"))):
            with self.subTest(start=start, end=end), self.assertRaises(VideoError):
                requested_interval({"start": start, "end": end})
        reported, times = media_times({"duration": 90, "section_start": 10, "section_end": 30}, (1, 3), True)
        self.assertEqual((reported, times), (20, (11, 13)))

    def test_generates_a_new_mp4_with_the_requested_duration(self):
        with TemporaryDirectory(prefix="recorte-test-") as directory:
            path = Path(directory)
            subprocess.run([
                imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-nostdin",
                "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=4",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                "-map", "0:v:0", "-metadata", "comment=source-only-metadata", "-c:v", "libx264",
                "-f", "mp4", str(path / "video.source"),
                "-map", "1:a:0", "-c:a", "aac", "-f", "ipod", str(path / "audio.source"),
            ], check=True, timeout=15)
            output, size = transcode(path, {"separate_audio": True, "interval": (1, 2.5), "quality": 144})
            data = output.read_bytes()
            self.assertEqual(len(data), size)
            self.assertEqual(data[4:8], b"ftyp")
            self.assertAlmostEqual(mp4_movie_duration(data), 1.5, delta=0.04)
            self.assertNotIn(b"source-only-metadata", data)
            playback = subprocess.run([
                imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-nostdin",
                "-i", str(output), "-f", "null", "-",
            ], capture_output=True, text=True, check=True, timeout=15)
            self.assertIn("192x144", playback.stderr)
            self.assertIn("Audio: aac", playback.stderr)

    def test_exports_the_requested_audio_bitrate_without_source_metadata(self):
        with TemporaryDirectory(prefix="recorte-test-") as directory:
            path = Path(directory)
            subprocess.run([
                imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-nostdin",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                "-metadata", "comment=source-only-metadata", "-c:a", "aac",
                "-f", "ipod", str(path / "audio.source"),
            ], check=True, timeout=15)
            output, size = transcode(path, {"format": "mp3", "quality": 96, "interval": (1, 2.5)})
            data = output.read_bytes()
            self.assertEqual(output.suffix, ".mp3")
            self.assertEqual(len(data), size)
            self.assertTrue(valid_media_header(data[:4], "mp3"))
            self.assertEqual(data[2] >> 4, 7)  # MPEG-1 Layer III index for 96 kbps.
            self.assertNotIn(b"source-only-metadata", data)
            playback = subprocess.run([
                imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-nostdin",
                "-i", str(output), "-f", "null", "-",
            ], capture_output=True, text=True, check=True, timeout=15)
            duration = playback.stderr.split("Duration: 00:00:", 1)[1].split(",", 1)[0]
            self.assertAlmostEqual(float(duration), 1.5, delta=0.1)

    def test_refuses_to_export_a_nonvideo_file(self):
        with TemporaryDirectory(prefix="recorte-test-") as directory:
            path = Path(directory)
            (path / "video.source").write_bytes(b"Not a video file.")
            with self.assertRaises(VideoError) as failure:
                transcode(path, {"separate_audio": False, "interval": (0, 2)})
            self.assertEqual(failure.exception.code, "invalid_media")

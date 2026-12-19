import hashlib
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from aita_download import (
    download_file,
    download_lesson,
    transcript_json,
    transcript_srt,
    transcript_txt,
)


PAYLOAD = b"AITA media bytes " * 2048


class TranscriptFormatTests(unittest.TestCase):
    def segments(self):
        return [{"begin": 0.0, "end": 1.5, "text": "同学们上课"},
                {"begin": 2, "end": 3, "text": ""},
                {"begin": 3.25, "end": 4.0, "text": "今天讲第一章"}]

    def test_srt_uses_millisecond_clocks_and_skips_empty_rows(self):
        lines = transcript_srt(self.segments()).splitlines()
        self.assertEqual(lines[0], "1")
        self.assertEqual(lines[1], "00:00:00,000 --> 00:00:01,500")
        self.assertEqual(lines[2], "同学们上课")
        self.assertEqual(lines[3:6], ["", "2", "00:00:03,250 --> 00:00:04,000"])
        self.assertIn("今天讲第一章", lines)

    def test_txt_keeps_non_empty_lines(self):
        self.assertEqual(transcript_txt(self.segments()), "同学们上课\n今天讲第一章\n")
        self.assertEqual(transcript_txt([]), "")

    def test_json_records_source_and_segments(self):
        data = json.loads(transcript_json("456", self.segments()))
        self.assertEqual(data["source"], "search-trans-result")
        self.assertEqual(data["sub_id"], "456")
        self.assertEqual(len(data["segments"]), 3)
        self.assertEqual(data["segments"][1]["begin"], 2)


class TranscriptDownloadTests(unittest.TestCase):
    """Transcript-only runs touch no media, so no ffmpeg is required."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def lesson(self):
        return {"provider": "aita", "course_id": "C1", "id": "S2", "title": "课次"}

    def test_transcript_only_writes_three_formats_without_media(self):
        segments = [{"begin": 0.5, "end": 1.25, "text": "开场"}]

        class Client:
            @staticmethod
            def get_lesson_transcript(sub_id):
                self.assertEqual(sub_id, "S2")
                return segments

            @staticmethod
            def get_lesson_media(*_args):
                raise AssertionError("转录-only 不应请求课次媒体")

        states = []
        result = download_lesson(self.lesson(), "课程", {"want_transcript": True},
                                 output_root=self.root / "out", client=Client(),
                                 progress_callback=lambda *a: states.append(a))
        self.assertEqual(sorted(Path(p).name for p in result),
                         ["transcript.json", "transcript.srt", "transcript.txt"])
        srt = (self.root / "out").rglob("transcript.srt").__next__().read_text(encoding="utf-8")
        self.assertIn("00:00:00,500 --> 00:00:01,250", srt)
        self.assertIn("开场", srt)
        self.assertEqual(states[-1][2], 2)

    def test_unpublished_transcript_is_a_clear_failure(self):
        class Client:
            @staticmethod
            def get_lesson_transcript(_sub_id):
                return []

        states = []
        with self.assertRaisesRegex(Exception, "尚未发布"):
            download_lesson(self.lesson(), "课程", {"want_transcript": True},
                            output_root=self.root / "out", client=Client(),
                            progress_callback=lambda *a: states.append(a))
        self.assertFalse(any(state[2] == 2 for state in states))
        self.assertFalse(list((self.root / "out").rglob("transcript.srt")))


class MediaHandler(http.server.BaseHTTPRequestHandler):
    requests = []
    files = {}
    missing_paths = set()

    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.requests.append((self.path, self.headers.get("Range"), self.headers.get("Authorization"),
                              self.headers.get("User-Agent"), self.headers.get("Referer")))
        path = self.path.split("?", 1)[0]
        if path == "/missing.m3u8" or path in self.missing_paths:
            self.send_error(404)
            return
        if path in self.files:
            body = self.files[path]
            mime = "application/vnd.apple.mpegurl" if path.endswith(".m3u8") else "video/mp4"
        elif path == "/html":
            body = b"<html>login</html>"
            mime = "text/html"
        else:
            body = PAYLOAD * 40 if path == "/big" else PAYLOAD
            mime = "video/mp4"
        range_header = self.headers.get("Range")
        if range_header and path not in ("/ignore", "/html"):
            offset = int(range_header.removeprefix("bytes=").split("-", 1)[0])
            if path == "/wrong":
                offset += 1
            end = min(len(body) - 1, offset + 999) if path == "/capped" else len(body) - 1
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {offset}-{end}/{len(body)}")
            self.send_header("Content-Length", str(end - offset + 1))
            self.send_header("Content-Type", mime)
            self.end_headers()
            self.wfile.write(body[offset:end + 1])
            return
        if path == "/capped":
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 0-999/{len(body)}")
            self.send_header("Content-Length", "1000")
            self.send_header("Content-Type", mime)
            self.end_headers()
            self.wfile.write(body[:1000])
            return
        self.send_response(200)
        if path != "/no-length":
            self.send_header("Content-Length", str(len(body) + (100 if path == "/short" else 0)))
        self.send_header("Content-Type", mime)
        self.end_headers()
        self.wfile.write(body)


class DownloadFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MediaHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        MediaHandler.requests.clear()
        MediaHandler.missing_paths.clear()
        self.dest = Path(self.tmp.name) / "clip.mp4"

    def test_downloads_real_bytes_without_credentials(self):
        self.assertEqual(download_file(self.origin + "/media", self.dest), str(self.dest))
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)
        self.assertIsNone(MediaHandler.requests[0][2])

    def test_large_file_reports_progress_before_completion(self):
        events = []
        download_file(self.origin + "/big", self.dest, progress_callback=lambda *args: events.append(args))
        self.assertGreater(len(events), 1)
        self.assertLess(events[0][0], self.dest.stat().st_size)

    def test_missing_content_length_is_not_published(self):
        with self.assertRaisesRegex(Exception, "长度|Content-Length"):
            download_file(self.origin + "/no-length", self.dest)
        self.assertFalse(self.dest.exists())

    def test_resumes_206_from_matching_partial(self):
        url = self.origin + "/media"
        Path(str(self.dest) + ".part").write_bytes(PAYLOAD[:100])
        Path(str(self.dest) + ".part.source").write_text(hashlib.sha256(url.encode()).hexdigest())
        download_file(url, self.dest)
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)
        self.assertIn(("/media", "bytes=100-", None), [r[:3] for r in MediaHandler.requests])

    def test_server_capped_206_retrieves_all_ranges(self):
        download_file(self.origin + "/capped", self.dest)
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)
        self.assertGreater(len(MediaHandler.requests), 2)

    def test_ignored_range_restarts_without_duplicate_bytes(self):
        url = self.origin + "/ignore"
        Path(str(self.dest) + ".part").write_bytes(PAYLOAD[:100])
        Path(str(self.dest) + ".part.source").write_text(hashlib.sha256(url.encode()).hexdigest())
        download_file(url, self.dest)
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)

    def test_wrong_range_rejected(self):
        url = self.origin + "/wrong"
        Path(str(self.dest) + ".part").write_bytes(PAYLOAD[:100])
        Path(str(self.dest) + ".part.source").write_text(hashlib.sha256(url.encode()).hexdigest())
        with self.assertRaisesRegex(Exception, "Range|续传"):
            download_file(url, self.dest)
        self.assertFalse(self.dest.exists())

    def test_short_and_html_responses_rejected(self):
        for suffix in ("short", "html"):
            with self.subTest(suffix=suffix), self.assertRaises(Exception):
                download_file(self.origin + "/" + suffix, self.dest)
            self.assertFalse(self.dest.exists())

    def test_existing_file_is_verified_and_different_url_cannot_reuse_name(self):
        url = self.origin + "/media"
        download_file(url, self.dest)
        self.dest.write_bytes(b"corrupted")
        with self.assertRaisesRegex(Exception, "校验|损坏"):
            download_file(url, self.dest)
        self.dest.write_bytes(PAYLOAD)
        with self.assertRaisesRegex(Exception, "来源|URL"):
            download_file(self.origin + "/other", self.dest)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
class LessonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        DownloadFileTests.setUpClass()

    @classmethod
    def tearDownClass(cls):
        DownloadFileTests.tearDownClass()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        MediaHandler.missing_paths.clear()
        self.clip = self.root / "sample.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=10:d=1", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:v", "mpeg4", "-c:a", "aac", "-shortest", str(self.clip)], check=True)
        MediaHandler.files["/sample.mp4"] = self.clip.read_bytes()

    def lesson(self):
        return {"provider": "aita", "course_id": "C/1", "id": "S/2", "title": "../课次"}

    def test_two_segments_and_student_are_valid_and_ordered(self):
        class Client:
            def get_lesson_media(_self, course_id, sub_id):
                url = DownloadFileTests.origin + "/sample.mp4"
                return {"main": [{"url": url, "duration": 1, "start_time": 20}, {"url": url, "duration": 1, "start_time": 10}], "vga": [], "student": [{"url": url, "duration": 1, "start_time": 0}], "audio": []}
        states = []
        result = download_lesson(self.lesson(), "../危险课程", {"want_main": True, "want_student": True}, output_root=self.root / "out", client=Client(), progress_callback=lambda *a: states.append(a))
        self.assertEqual(len(result), 2)
        self.assertTrue(all(Path(p).resolve().is_relative_to((self.root / "out").resolve()) for p in result))
        durations = [float(json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", p]))["format"]["duration"]) for p in result]
        self.assertTrue(any(d > 1.8 for d in durations), durations)
        self.assertEqual(states[-1][2], 2)

    def test_numeric_start_times_sort_numerically(self):
        red = self.root / "red.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=red:s=64x64:r=10:d=1", "-c:v", "mpeg4", str(red)], check=True)
        MediaHandler.files["/red.mp4"] = red.read_bytes()
        class Client:
            def get_lesson_media(_self, *_args):
                origin = DownloadFileTests.origin
                return {"main": [{"url": origin + "/sample.mp4", "duration": 1, "start_time": 10}, {"url": origin + "/red.mp4", "duration": 1, "start_time": 2}], "vga": [], "student": [], "audio": []}
        output = download_lesson(self.lesson(), "课程", {"want_main": True}, output_root=self.root / "out", client=Client())[0]
        frame = subprocess.check_output(["ffmpeg", "-v", "error", "-i", output, "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
        self.assertGreater(frame[0], frame[2])  # red before blue

    def test_hls_success_and_two_video_merge_with_audio(self):
        playlist = self.root / "live.m3u8"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(self.clip), "-c:v", "libx264", "-c:a", "copy", "-hls_time", "0.5", "-hls_segment_filename", str(self.root / "seg%d.ts"), str(playlist)], check=True)
        MediaHandler.files["/live.m3u8"] = playlist.read_bytes()
        MediaHandler.files["/vod4"] = playlist.read_bytes()
        for segment in self.root.glob("seg*.ts"):
            MediaHandler.files["/" + segment.name] = segment.read_bytes()
        class Client:
            def get_lesson_media(_self, *_args):
                origin = DownloadFileTests.origin
                return {"main": [{"url": origin + "/vod4", "duration": 1, "start_time": 0}], "vga": [{"url": origin + "/sample.mp4", "duration": 1, "start_time": 0}], "student": [], "audio": [{"url": origin + "/sample.mp4", "duration": 1, "start_time": 0}]}
        states = []
        result = download_lesson(self.lesson(), "课程", {"want_main": True, "want_vga": True, "want_bluetooth": True, "want_main_audio": True, "want_vga_audio": True}, output_root=self.root / "out", client=Client(), progress_callback=lambda *args: states.append(args))
        self.assertTrue(any(0 < event[0] < 1 for event in states), states)
        self.assertEqual(len(result), 1)
        data = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", result[0]]))
        kinds = [s["codec_type"] for s in data["streams"]]
        self.assertEqual(kinds.count("video"), 2)
        self.assertEqual(kinds.count("audio"), 3)
        self.assertTrue(Path(result[0] + ".source.json").is_file())
        self.assertEqual(download_lesson(self.lesson(), "课程", {"want_main": True, "want_vga": True, "want_bluetooth": True, "want_main_audio": True, "want_vga_audio": True}, output_root=self.root / "out", client=Client()), result)
        class Cancelled(Exception):
            pass
        cancelled_states = []
        def cancel_on_progress(*event):
            cancelled_states.append(event)
            if 0 < event[0] < 1:
                raise Cancelled()
        with self.assertRaises(Cancelled):
            download_lesson(self.lesson(), "课程", {"want_main": True}, output_root=self.root / "cancel",
                            client=Client(), progress_callback=cancel_on_progress)
        self.assertFalse(any(event[2] == 2 for event in cancelled_states))
        self.assertFalse(list((self.root / "cancel").rglob("main-001.mp4")))

    def test_multiple_bluetooth_segments_are_adts(self):
        aac = self.root / "sound.aac"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(self.clip), "-vn", "-c:a", "copy", str(aac)], check=True)
        MediaHandler.files["/sound.aac"] = aac.read_bytes()
        class Client:
            def get_lesson_media(_self, *_args):
                item = {"url": DownloadFileTests.origin + "/sound.aac", "duration": 1, "start_time": 0}
                return {"main": [], "vga": [], "student": [], "audio": [item, dict(item, start_time=1)]}
        output = download_lesson(self.lesson(), "课程", {"want_bluetooth": True}, output_root=self.root / "out", client=Client())[0]
        data = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=format_name,duration", "-of", "json", output]))
        self.assertEqual(data["format"]["format_name"], "aac")
        self.assertGreater(float(data["format"]["duration"]), 1.8)
        self.assertTrue(Path(output + ".source.json").is_file())
        self.assertEqual(download_lesson(self.lesson(), "课程", {"want_bluetooth": True}, output_root=self.root / "out", client=Client()), [output])

    def test_remuxed_aac_has_record_and_second_lesson_run_reuses_it(self):
        aac = self.root / "sound.aac"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(self.clip), "-vn", "-c:a", "copy", str(aac)], check=True)
        MediaHandler.files["/repeat.aac"] = aac.read_bytes()
        class Client:
            def get_lesson_media(_self, *_args):
                return {"main": [], "vga": [], "student": [], "audio": [{"url": DownloadFileTests.origin + "/repeat.aac", "duration": 1, "start_time": 42}]}
        args = (self.lesson(), "课程", {"want_bluetooth": True})
        first = download_lesson(*args, output_root=self.root / "out", client=Client())
        target = Path(first[0])
        self.assertTrue(Path(str(target) + ".source.json").is_file())
        original = target.read_bytes()
        second = download_lesson(*args, output_root=self.root / "out", client=Client())
        self.assertEqual(second, first)
        self.assertEqual(target.read_bytes(), original)

    def test_legacy_aac_backfill_requires_verified_identical_source(self):
        aac = self.root / "sound.aac"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(self.clip), "-vn", "-c:a", "copy", str(aac)], check=True)
        MediaHandler.files["/legacy.aac"] = aac.read_bytes()
        class Client:
            def get_lesson_media(_self, *_args):
                return {"main": [], "vga": [], "student": [], "audio": [{"url": DownloadFileTests.origin + "/legacy.aac", "duration": 1, "start_time": 42}]}
        args = (self.lesson(), "课程", {"want_bluetooth": True})
        target = Path(download_lesson(*args, output_root=self.root / "out", client=Client())[0])
        record = Path(str(target) + ".source.json")
        record.unlink(missing_ok=True)  # Simulate the old version's missing transformed-output record.
        self.assertEqual(download_lesson(*args, output_root=self.root / "out", client=Client())[0], str(target))
        self.assertTrue(record.is_file())
        record.unlink()
        target.write_bytes(b"unrelated user data")
        with self.assertRaisesRegex(Exception, "来源|校验|验证"):
            download_lesson(*args, output_root=self.root / "out", client=Client())
        self.assertEqual(target.read_bytes(), b"unrelated user data")

    def test_hls_aac_second_lesson_run_reuses_verified_output(self):
        playlist = self.root / "audio.m3u8"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(self.clip), "-vn", "-c:a", "copy", "-hls_time", "0.5", "-hls_segment_filename", str(self.root / "aud%d.ts"), str(playlist)], check=True)
        MediaHandler.files["/audio-vod4"] = playlist.read_bytes()
        for segment in self.root.glob("aud*.ts"):
            MediaHandler.files["/" + segment.name] = segment.read_bytes()
        class Client:
            def get_lesson_media(_self, *_args):
                return {"main": [], "vga": [], "student": [], "audio": [{"url": DownloadFileTests.origin + "/audio-vod4", "duration": 1, "start_time": 42}]}
        args = (self.lesson(), "课程", {"want_bluetooth": True})
        first = download_lesson(*args, output_root=self.root / "out", client=Client())
        self.assertTrue(Path(str(first[0]) + ".source.json").is_file())
        self.assertEqual(download_lesson(*args, output_root=self.root / "out", client=Client()), first)

    def test_missing_requested_track_does_not_report_complete(self):
        class Client:
            def get_lesson_media(_self, *_args):
                return {"main": [], "vga": [], "student": [], "audio": []}
        states = []
        with self.assertRaisesRegex(Exception, "摄像头|main"):
            download_lesson(self.lesson(), "课程", {"want_main": True}, output_root=self.root / "out", client=Client(), progress_callback=lambda *a: states.append(a))
        self.assertFalse(any(s[2] == 2 for s in states))

    def test_cross_source_audio_selection_creates_aac_outputs(self):
        url = DownloadFileTests.origin + "/sample.mp4"
        class Client:
            def get_lesson_media(_self, *_args):
                item = {"url": url, "duration": 1, "start_time": 42}
                return {"main": [item], "vga": [item], "student": [item], "audio": []}
        combinations = [
            ({"want_student": True, "want_main_audio": True}, {"student-001.mp4", "main-audio.aac"}),
            ({"want_main": True, "want_vga_audio": True}, {"main-001.mp4", "vga-audio.aac"}),
            ({"want_vga": True, "want_main_audio": True}, {"vga-001.mp4", "main-audio.aac"}),
            ({"want_main": True, "want_main_audio": True}, {"main-001.mp4"}),
            ({"want_main": True, "want_student": True, "want_main_audio": True},
             {"main-001.mp4", "student-001.mp4"}),
            ({"want_student": True, "want_main_audio": True, "want_vga_audio": True},
             {"student-001.mp4", "main-audio.aac", "vga-audio.aac"}),
        ]
        for index, (tracks, expected) in enumerate(combinations):
            with self.subTest(tracks=tracks):
                states = []
                output = download_lesson(self.lesson(), "课程", tracks, output_root=self.root / f"out-{index}",
                                         client=Client(), progress_callback=lambda *event: states.append(event))
                self.assertEqual({Path(path).name for path in output}, expected)
                for path in output:
                    data = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
                                                               "stream=codec_type", "-of", "json", path]))
                    stream_types = {stream["codec_type"] for stream in data["streams"]}
                    self.assertIn("audio" if path.endswith(".aac") else "video", stream_types)
                self.assertEqual(states[-1][2], 2)

    def test_cross_source_audio_missing_media_or_embedded_stream_never_completes(self):
        silent = self.root / "silent.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=c=black:s=64x64:r=10:d=1", "-c:v", "mpeg4", str(silent)], check=True)
        MediaHandler.files["/silent.mp4"] = silent.read_bytes()
        student = {"url": DownloadFileTests.origin + "/sample.mp4", "duration": 1, "start_time": 42}
        class Client:
            def __init__(_self, main, vga=None):
                _self.main = main
                _self.vga = vga or []
            def get_lesson_media(_self, *_args):
                return {"main": _self.main, "vga": _self.vga, "student": [student], "audio": []}
        for index, (main, expected_error) in enumerate((([], "摄像头|main"),
                                                          ([{"url": DownloadFileTests.origin + "/silent.mp4",
                                                             "duration": 1, "start_time": 42}], "音轨|audio"))):
            with self.subTest(index=index):
                states = []
                with self.assertRaisesRegex(Exception, expected_error):
                    download_lesson(self.lesson(), "课程", {"want_student": True, "want_main_audio": True},
                                    output_root=self.root / f"missing-{index}", client=Client(main),
                                    progress_callback=lambda *event: states.append(event))
                self.assertFalse(any(state[2] == 2 for state in states))
        states = []
        with self.assertRaisesRegex(Exception, "屏幕|vga"):
            download_lesson(self.lesson(), "课程", {"want_main": True, "want_vga_audio": True},
                            output_root=self.root / "missing-vga", client=Client([student]),
                            progress_callback=lambda *event: states.append(event))
        self.assertFalse(any(state[2] == 2 for state in states))
        states = []
        with self.assertRaisesRegex(Exception, "音轨|audio"):
            download_lesson(self.lesson(), "课程", {"want_main": True, "want_main_audio": True},
                            output_root=self.root / "silent-own", client=Client([{"url": DownloadFileTests.origin + "/silent.mp4",
                                                                             "duration": 1, "start_time": 42}]),
                            progress_callback=lambda *event: states.append(event))
        self.assertFalse(any(state[2] == 2 for state in states))

    def test_hls_missing_is_clear_failure(self):
        class Client:
            def get_lesson_media(_self, *_args):
                return {"main": [{"url": DownloadFileTests.origin + "/missing.m3u8", "duration": 1, "start_time": 0}], "vga": [], "student": [], "audio": []}
        with self.assertRaisesRegex(Exception, "HLS|播放|404"):
            download_lesson(self.lesson(), "课程", {"want_main": True}, output_root=self.root / "out", client=Client())

    def test_hls_missing_middle_segment_never_completes(self):
        playlist = self.root / "gapped.m3u8"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=c=blue:s=64x64:r=10:d=3", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                        "-c:v", "libx264", "-g", "10", "-keyint_min", "10", "-sc_threshold", "0",
                        "-c:a", "aac", "-hls_time", "1", "-hls_playlist_type", "vod",
                        "-hls_segment_filename", str(self.root / "gap%d.ts"), str(playlist)], check=True)
        segments = sorted(self.root.glob("gap*.ts"))
        self.assertGreaterEqual(len(segments), 3)
        MediaHandler.files["/gapped.m3u8"] = playlist.read_bytes()
        for segment in segments:
            MediaHandler.files["/" + segment.name] = segment.read_bytes()
        MediaHandler.missing_paths.add("/" + segments[1].name)
        class Client:
            def get_lesson_media(_self, *_args):
                return {"main": [{"url": DownloadFileTests.origin + "/gapped.m3u8",
                                  "duration": 3, "start_time": 0}], "vga": [], "student": [], "audio": []}
        states = []
        with self.assertRaisesRegex(Exception, "HLS|片段|播放") as caught:
            download_lesson(self.lesson(), "课程", {"want_main": True}, output_root=self.root / "out",
                            client=Client(), progress_callback=lambda *event: states.append(event))
        self.assertTrue(any(path.split("?", 1)[0] in MediaHandler.missing_paths
                            for path, *_ in MediaHandler.requests))
        self.assertNotIn("gapped.m3u8", str(caught.exception))
        self.assertFalse(any(state[2] == 2 for state in states))
        self.assertFalse(list((self.root / "out").rglob("main-001.mp4")))

    def test_hls_output_shorter_than_metadata_is_rejected(self):
        playlist = self.root / "short.m3u8"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(self.clip),
                        "-c:v", "libx264", "-c:a", "copy", "-hls_time", "0.5",
                        "-hls_playlist_type", "vod",
                        "-hls_segment_filename", str(self.root / "sh%d.ts"), str(playlist)], check=True)
        MediaHandler.files["/short-vod4"] = playlist.read_bytes()
        for segment in self.root.glob("sh*.ts"):
            MediaHandler.files["/" + segment.name] = segment.read_bytes()
        class Client:
            def get_lesson_media(_self, *_args):
                return {"main": [{"url": DownloadFileTests.origin + "/short-vod4",
                                  "duration": 100, "start_time": 0}], "vga": [], "student": [], "audio": []}
        states = []
        with self.assertRaisesRegex(Exception, "时长"):
            download_lesson(self.lesson(), "课程", {"want_main": True}, output_root=self.root / "out",
                            client=Client(), progress_callback=lambda *a: states.append(a))
        self.assertFalse(any(state[2] == 2 for state in states))

    def test_transcript_downloads_alongside_media(self):
        segments = [{"begin": 0, "end": 1, "text": "你好"}]
        class Client:
            @staticmethod
            def get_lesson_media(_course_id, _sub_id):
                return {"main": [{"url": DownloadFileTests.origin + "/sample.mp4",
                                  "duration": 1, "start_time": 0}], "vga": [], "student": [], "audio": []}
            @staticmethod
            def get_lesson_transcript(_sub_id):
                return segments
        states = []
        result = download_lesson(self.lesson(), "课程", {"want_main": True, "want_transcript": True},
                                 output_root=self.root / "out", client=Client(),
                                 progress_callback=lambda *a: states.append(a))
        names = {Path(p).name for p in result}
        # 单段产物直接沿用分段文件名（_join 对单元素返回 parts[0]）
        self.assertEqual(names, {"main-001.mp4", "transcript.srt", "transcript.txt", "transcript.json"})
        self.assertEqual(states[-1][2], 2)


class HlsWatchdogTests(unittest.TestCase):
    def test_wait_timeout_is_normalized_to_download_error(self):
        import aita_download as dl

        class FakeProcess:
            def __init__(self):
                def stdout_gen():
                    yield "out_time_us=1000000\n"
                self.stdout = stdout_gen()

            def kill(self):
                pass

            def wait(self, timeout=None):
                if timeout is not None:
                    raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout)
                return 0

            def poll(self):
                return None

        with patch.object(dl.subprocess, "Popen", return_value=FakeProcess()):
            with self.assertRaisesRegex(Exception, "期限"):
                dl._run_hls(["-i", "unused"], duration=1, progress_callback=None)


class SigningClient:
    """Duck-typed client whose media URLs require the player play-auth query."""

    def __init__(self, media):
        self._media = media

    def get_lesson_media(self, *_args):
        return self._media

    def get_lesson_transcript(self, *_args):
        return []

    def signed_media(self, url):
        signed = url + ("&" if "?" in url else "?") + "t=7-1700000000-bfed893b2c2cab28a264c24566885c5b"
        return signed, {"User-Agent": "Mozilla/5.0 TestPlayer", "Referer": "https://aita.yanhekt.cn/livingroom"}


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
class SignedMediaTests(unittest.TestCase):
    """The play-auth path: signed URLs plus browser UA/Referer reach the media."""

    @classmethod
    def setUpClass(cls):
        DownloadFileTests.setUpClass()

    @classmethod
    def tearDownClass(cls):
        DownloadFileTests.tearDownClass()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        MediaHandler.missing_paths.clear()
        self.clip = self.root / "sample.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "color=c=blue:s=64x64:r=10:d=1", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=1", "-c:v", "mpeg4", "-c:a", "aac",
                        "-shortest", str(self.clip)], check=True)
        MediaHandler.files["/signed-sample.mp4"] = self.clip.read_bytes()

    def lesson(self):
        return {"provider": "aita", "course_id": "C1", "id": "S2", "title": "课次"}

    def test_direct_mp4_is_downloaded_with_signature_and_browser_headers(self):
        url = DownloadFileTests.origin + "/signed-sample.mp4"

        class Client(SigningClient):
            def __init__(self):
                super().__init__({"main": [{"url": url, "duration": 1, "start_time": 0}],
                                  "vga": [], "student": [], "audio": []})

        result = download_lesson(self.lesson(), "课程", {"want_main": True},
                                 output_root=self.root / "out", client=Client())
        media_requests = [r for r in MediaHandler.requests if "signed-sample.mp4" in r[0]]
        self.assertTrue(all("?t=7-1700000000-" in r[0] for r in media_requests), media_requests)
        self.assertTrue(all((r[3] or "").startswith("Mozilla/5.0") for r in media_requests))
        self.assertTrue(all(r[4] == "https://aita.yanhekt.cn/livingroom" for r in media_requests))
        record = json.loads(Path(result[0] + ".source.json").read_text())
        self.assertEqual(record["url_sha256"], hashlib.sha256(url.encode()).hexdigest())

    def test_signed_hls_signs_every_segment_request(self):
        playlist = self.root / "signed.m3u8"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "color=c=blue:s=64x64:r=10:d=2", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=2", "-c:v", "libx264", "-g", "10",
                        "-keyint_min", "10", "-sc_threshold", "0", "-c:a", "aac",
                        "-hls_time", "0.4", "-hls_playlist_type", "vod",
                        "-hls_segment_filename", str(self.root / "sg%d.ts"), str(playlist)], check=True)
        segments = sorted(self.root.glob("sg*.ts"))
        self.assertGreaterEqual(len(segments), 2)
        MediaHandler.files["/signed-vod4"] = playlist.read_bytes()
        for segment in segments:
            MediaHandler.files["/" + segment.name] = segment.read_bytes()
        url = DownloadFileTests.origin + "/signed-vod4"

        class Client(SigningClient):
            def __init__(self):
                super().__init__({"main": [{"url": url, "duration": 1, "start_time": 0}],
                                  "vga": [], "student": [], "audio": []})

        result = download_lesson(self.lesson(), "课程", {"want_main": True},
                                 output_root=self.root / "out", client=Client())
        segment_requests = [r for r in MediaHandler.requests if r[0].startswith("/sg") or "/sg" in r[0]]
        self.assertTrue(segment_requests, "没有分段请求")
        self.assertTrue(all("?t=7-1700000000-" in r[0] for r in segment_requests))
        self.assertFalse(list((self.root / "out").rglob("*.hls")), "分段临时目录未清理")
        data = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
                                                   "format=duration", "-of", "json", result[0]]))
        self.assertGreater(float(data["format"]["duration"]), 0.5)
        record = json.loads(Path(result[0] + ".source.json").read_text())
        self.assertEqual(record["url_sha256"], hashlib.sha256(url.encode()).hexdigest())

    def test_dead_mp4_falls_back_to_same_track_hls(self):
        # frim_files 直链 MP4 已 404，同机位 HLS 仍可下载：下载层必须回退而非失败。
        MediaHandler.requests.clear()
        playlist = self.root / "fb.m3u8"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(self.clip),
                        "-c:v", "libx264", "-c:a", "copy", "-hls_time", "0.5",
                        "-hls_playlist_type", "vod",
                        "-hls_segment_filename", str(self.root / "fb%d.ts"), str(playlist)], check=True)
        MediaHandler.files["/fb-vod4"] = playlist.read_bytes()
        for segment in self.root.glob("fb*.ts"):
            MediaHandler.files["/" + segment.name] = segment.read_bytes()
        MediaHandler.missing_paths.add("/dead.mp4")
        origin = DownloadFileTests.origin

        class Client(SigningClient):
            def __init__(self):
                super().__init__({"main": [{"url": origin + "/dead.mp4", "duration": 1, "start_time": 0}],
                                  "vga": [], "student": [], "audio": []})

            def get_lesson_media_with_fallbacks(self, *_args):
                return (self._media,
                        {"main": [{"url": origin + "/fb-vod4", "duration": 1, "start_time": 0}],
                         "vga": [], "student": [], "audio": []})

        states = []
        result = download_lesson(self.lesson(), "课程", {"want_main": True},
                                 output_root=self.root / "out", client=Client(),
                                 progress_callback=lambda *a: states.append(a))
        self.assertEqual(len(result), 1)
        data = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
                                                   "stream=codec_type", "-of", "json", result[0]]))
        self.assertIn("video", [s["codec_type"] for s in data["streams"]])
        self.assertEqual(states[-1][2], 2)
        paths = [r[0].split("?", 1)[0] for r in MediaHandler.requests]
        self.assertIn("/dead.mp4", paths)  # 首选直链被探活
        self.assertTrue(any(p.startswith("/fb") for p in paths))  # 回退 HLS 分片被下载
        self.assertFalse(list((self.root / "out").rglob("*.hls")))

    def test_working_mp4_does_not_use_fallback(self):
        MediaHandler.requests.clear()
        origin = DownloadFileTests.origin
        MediaHandler.files["/fb-vod4"] = b"#EXTM3U\n"  # 备用源存在但不应被请求

        class Client(SigningClient):
            def __init__(self):
                super().__init__({"main": [{"url": origin + "/signed-sample.mp4", "duration": 1, "start_time": 0}],
                                  "vga": [], "student": [], "audio": []})

            def get_lesson_media_with_fallbacks(self, *_args):
                return (self._media,
                        {"main": [{"url": origin + "/fb-vod4", "duration": 1, "start_time": 0}],
                         "vga": [], "student": [], "audio": []})

        result = download_lesson(self.lesson(), "课程", {"want_main": True},
                                 output_root=self.root / "out", client=Client())
        self.assertEqual(len(result), 1)
        paths = [r[0].split("?", 1)[0] for r in MediaHandler.requests]
        self.assertIn("/signed-sample.mp4", paths)
        self.assertFalse(any(p == "/fb-vod4" for p in paths))

    def test_dead_mp4_without_fallback_method_is_clear_failure(self):
        MediaHandler.missing_paths.add("/dead.mp4")

        class Client(SigningClient):
            def __init__(self):
                super().__init__({"main": [{"url": DownloadFileTests.origin + "/dead.mp4",
                                            "duration": 1, "start_time": 0}],
                                  "vga": [], "student": [], "audio": []})

        with self.assertRaisesRegex(Exception, "404|播放|不可用"):
            download_lesson(self.lesson(), "课程", {"want_main": True},
                            output_root=self.root / "out", client=Client())


if __name__ == "__main__":
    unittest.main()

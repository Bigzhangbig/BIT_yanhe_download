import unittest
import tempfile
import argparse
import contextlib
import io
import multiprocessing
import os
import signal
import subprocess
import sys
import time
from queue import Queue
from unittest.mock import patch


def _run_cancellable_aita_hls_worker(ready):
    """Run the real worker/HLS cleanup around a sleeping local ffmpeg stand-in."""
    import aita_download
    import webui_interface as web

    popen = subprocess.Popen
    child = {}

    def launch_fake_ffmpeg(_command, **kwargs):
        child["process"] = popen(
            [sys.executable, "-c", "import time; print('out_time_us=1000000', flush=True); time.sleep(60)"],
            **kwargs,
        )
        return child["process"]

    def download(*args, **kwargs):
        with patch.object(aita_download.subprocess, "Popen", side_effect=launch_fake_ffmpeg):
            aita_download._run_hls([], duration=60, progress_callback=lambda *_: ready.send(child["process"].pid))

    task = {"provider": "aita", "uuid": "cancel-test", "output": "", "name": "测试",
            "lesson": {"course_id": "123", "id": "456"}, "tracks": {"want_main": True}}
    with patch.object(web, "provider_for", return_value=object()), \
         patch.object(aita_download, "download_lesson", side_effect=download):
        web.execute_one_download_task_worker(task, Queue())


class EntrypointTests(unittest.TestCase):
    class FakeProvider:
        def ensure_auth(self, courseID=None):
            return True

        def get_course_info(self, courseID):
            return ([{"provider": "aita", "course_id": courseID, "id": "456",
                      "title": "第一节", "started_at": "2026-09-27"}], "测试课", "教师")

        def get_semesters(self):
            return []

        def search_courses(self, keyword="", page=1, page_size=16, semesters=None):
            return [{"id": "123", "name_zh": "测试课", "professors": ["教师"]}]

        def get_my_courses(self, page=1, page_size=16):
            return self.search_courses()

    def test_aita_url_and_platform_mismatch(self):
        from platforms import parse_course_reference

        self.assertEqual(
            parse_course_reference("https://aita.yanhekt.cn/livingroom?course_id=123&sub_id=456", "aita"),
            ("123", "456"),
        )
        self.assertEqual(parse_course_reference(
            "https://aita.yanhekt.cn/courseDetail?course_id=123", "aita"), ("123", None))
        with self.assertRaises(ValueError):
            parse_course_reference("https://aita.yanhekt.cn/courseDetail?course_id=123", "yanhe")
        with self.assertRaises(ValueError):
            parse_course_reference("https://www.yanhekt.cn/course/40524", "aita")

    def test_aita_dispatch_uses_lesson_and_selected_tracks(self):
        import main

        lesson = {"provider": "aita", "course_id": "123", "id": "456", "title": "第一节"}
        tracks = {"want_main": False, "want_vga": True, "want_student": False,
                  "want_bluetooth": False, "want_main_audio": False, "want_vga_audio": False}
        with patch("aita_download.download_lesson", return_value=["output/a.mp4"]) as download:
            main._download_one(lesson, "测试", tracks=tracks, client=object())
        self.assertEqual(download.call_args.args[:3], (lesson, "测试", tracks))

    def test_web_course_error_does_not_look_empty(self):
        import webui_interface as web

        class BrokenProvider:
            def ensure_auth(self, courseID=None):
                return True

            def get_course_info(self, courseID):
                raise RuntimeError("读取失败")

        with patch.object(web, "provider_for", return_value=BrokenProvider()):
            response = web.app.test_client().post("/get_course", json={
                "platform": "aita", "course_id": "123"})
        self.assertNotEqual(response.status_code, 200)
        self.assertEqual(response.json["code"], 500)

    def test_legacy_worker_rejects_incomplete_download_without_mp4(self):
        import webui_interface as web

        with tempfile.TemporaryDirectory() as output:
            task = {"uuid": "incomplete", "output": output, "name": "课次",
                    "url": "https://example.invalid/playlist.m3u8",
                    "download_type": "1", "download_audio": False, "audio_url": ""}
            with patch.object(web.m3u8dl, "M3u8Download", return_value=None):
                with self.assertRaises(RuntimeError):
                    web.execute_one_download_task_worker(task, object())

    def test_cli_download_failure_exits_nonzero(self):
        import main

        args = argparse.Namespace(platform="aita", course="123", tracks="main")
        with patch.object(main, "provider_for", return_value=self.FakeProvider()), \
             patch.object(main, "_download_one", side_effect=RuntimeError("媒体不可用")), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as exit_result:
                main.main_plain(args)
        self.assertEqual(exit_result.exception.code, 1)

    def test_cli_empty_reference_picks_course_from_my_courses(self):
        import main

        provider = self.FakeProvider()
        inputs = iter(["", "", "0", "0"])
        downloaded = []
        with patch.object(main, "provider_for", return_value=provider), \
             patch.object(main, "_download_one",
                          side_effect=lambda *_a, **_k: downloaded.append(_a)), \
             patch("builtins.input", lambda _prompt="": next(inputs)), \
             contextlib.redirect_stdout(io.StringIO()) as stdout:
            main.main_plain(argparse.Namespace(platform="aita", course=None, tracks=None))
        self.assertEqual(len(downloaded), 1)
        self.assertEqual(downloaded[0][0]["course_id"], "123")
        self.assertEqual(main._TRACKS["want_main"], True)
        self.assertFalse(main._TRACKS["want_transcript"])

    def test_tracks_vocabulary_includes_transcript_for_aita_only_paths(self):
        from platforms import TRACK_NAMES, parse_tracks

        self.assertIn("transcript", TRACK_NAMES)
        tracks = parse_tracks("transcript")
        self.assertTrue(tracks["want_transcript"])
        self.assertFalse(any(tracks[f"want_{name}"] for name in TRACK_NAMES if name != "transcript"))
        with self.assertRaises(ValueError):
            parse_tracks("nope")

    def test_flask_aita_course_and_queued_lesson_metadata(self):
        import webui_interface as web

        with patch.object(web, "provider_for", return_value=self.FakeProvider()), \
             patch.object(web, "all_task_status", []), patch.object(web, "task_queue", Queue()):
            client = web.app.test_client()
            self.assertNotEqual(client.get("/get_course?auth=test").status_code, 200)
            course = client.post("/get_course", json={"platform": "aita", "course_id":
                "https://aita.yanhekt.cn/livingroom?course_id=123&sub_id=456"})
            self.assertEqual(course.status_code, 200)
            self.assertEqual(course.json["videoList"][0]["id"], "456")
            created = client.post("/new_task", json={"platform": "aita", "course_id": "123",
                "course_number": "0", "tracks": "student", "download_version": "1", "download_audio": "2"})
            self.assertEqual(created.json["status"], "success")
            task = web.all_task_status[0]
            self.assertEqual(task["lesson"], {"provider": "aita", "course_id": "123",
                                              "id": "456", "title": "第一节"})
            self.assertTrue(task["tracks"]["want_student"])
            self.assertNotIn("lesson", client.get("/get_status").json[0])
            task["merge_status"] = -1
            task["error"] = "所选学生机位不可用"
            status = client.get("/get_status").json[0]
            self.assertEqual(status["merge_status"], -1)
            self.assertIn("学生", status["error"])
            self.assertNotIn("tracks", status)

    def test_index_does_not_render_auth_value(self):
        import webui_interface as web

        with patch.object(web.utils, "read_auth", return_value="private-token"):
            html = web.app.test_client().get("/").get_data(as_text=True)
        self.assertNotIn("private-token", html)

    def test_legacy_course_picker_keeps_first_page(self):
        import tui

        rows = [{"id": str(index)} for index in range(16)]

        def fetch(page, page_size):
            if page != 1 or page_size != 16:
                raise AssertionError("旧站请求方式发生变化")
            return rows

        self.assertEqual(tui._courses_for_picker("yanhe", fetch), rows)

    def test_aita_repeated_page_fails_instead_of_showing_partial_courses(self):
        import tui

        rows = [{"id": str(index)} for index in range(16)]
        with self.assertRaisesRegex(RuntimeError, "分页重复"):
            tui._courses_for_picker("aita", lambda **_: rows)

    @unittest.skipUnless(os.name == "posix", "SIGTERM cleanup is POSIX-only")
    def test_aita_worker_terminate_reaps_hls_child(self):
        context = multiprocessing.get_context("spawn")
        receiver, sender = context.Pipe(duplex=False)
        worker = context.Process(target=_run_cancellable_aita_hls_worker, args=(sender,))
        child_pid = None
        worker.start()
        sender.close()
        try:
            self.assertTrue(receiver.poll(10), "模拟 ffmpeg 未进入真实 HLS 读取循环")
            child_pid = receiver.recv()
            worker.terminate()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive(), "取消后下载 worker 未退出")
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    return
                time.sleep(0.02)
            self.fail("取消后模拟 ffmpeg 仍在运行或未被回收")
        finally:
            receiver.close()
            if worker.is_alive():
                worker.kill()
                worker.join(timeout=5)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            worker.close()


class TextualEntrypointTests(unittest.IsolatedAsyncioTestCase):
    class PagedProvider(EntrypointTests.FakeProvider):
        def __init__(self):
            self.courses = [
                {"id": str(index), "name_zh": f"物理课程{index:03d}",
                 "professors": ["教师"], "school_year": "2026-2027", "semester": "1"}
                for index in range(1, 53)
            ]

        def get_my_courses(self, page=1, page_size=16):
            start = (page - 1) * page_size
            return self.courses[start:start + page_size]

        def search_courses(self, keyword="", page=1, page_size=16, semesters=None):
            matches = [course for course in self.courses if keyword in course["name_zh"]]
            start = (page - 1) * page_size
            return matches[start:start + page_size]

        def get_course_info(self, courseID):
            lessons, _, professor = super().get_course_info(courseID)
            return lessons, f"物理课程{int(courseID):03d}", professor

    async def test_aita_my_courses_can_select_course_52(self):
        import tui

        app = tui.CourseApp(platform="aita", provider=self.PagedProvider())
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.press("end", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.PickOneScreen)
            self.assertEqual(app.screen.query_one("#pick", tui.OptionList).option_count, 52)
            await pilot.press("end", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.MultiVideoScreen)
            self.assertEqual(app.screen.query_one("#title", tui.Static).content, "课程：物理课程052")

    async def test_aita_search_can_select_keyword_match_on_fourth_page(self):
        import tui

        provider = self.PagedProvider()
        provider.courses.insert(0, {"id": "0", "name_zh": "无关课程", "professors": []})
        app = tui.CourseApp(platform="aita", provider=provider)
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.press("down", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.SearchCourseScreen)
            app.screen.query_one("#keyword", tui.Input).value = "物理"
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.PickOneScreen)
            self.assertEqual(app.screen.query_one("#pick", tui.OptionList).option_count, 52)
            await pilot.press("end", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.MultiVideoScreen)
            self.assertEqual(app.screen.query_one("#title", tui.Static).content, "课程：物理课程052")

    async def test_aita_pilot_shows_own_course_search_and_track_choice(self):
        import tui

        app = tui.CourseApp(platform="aita", provider=EntrypointTests.FakeProvider())
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.ChooseCourseScreen)
            labels = [str(option.prompt) for option in app.screen.query_one(
                "#course-actions", tui.OptionList).options]
            self.assertTrue(any("搜索我的课程" in label for label in labels))
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.InputCourseIdScreen)
            app.screen.query_one("#course-id", tui.Input).value = "123"
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.MultiVideoScreen)
            await pilot.press("space", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.ChooseTracksScreen)


if __name__ == "__main__":
    unittest.main()

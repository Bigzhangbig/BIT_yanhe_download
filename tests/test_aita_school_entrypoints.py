import argparse
import contextlib
import io
import unittest
from datetime import date
from unittest.mock import Mock, patch


class FakeSchoolProvider:
    def __init__(self):
        self.school_results = [
            {"id": "101", "name_zh": "数学分析", "professors": ["张老师"],
             "school_year": "2026-2027", "semester": "1", "college_name": "数学学院"},
            {"id": "102", "name_zh": "高等数学", "professors": ["李老师"],
             "school_year": "2026-2027", "semester": "1", "college_name": "数学学院"},
        ]
        self.school_calls = []
        self.my_calls = []
        self.search_calls = []
        self.auth_calls = []
        self.info_calls = []

    def ensure_auth(self, courseID=None):
        self.auth_calls.append(courseID)
        return True

    def search_all_courses(self, keyword="", search_date=None, ready_only=False,
                           student_type=None, page=1, page_size=16):
        self.school_calls.append({
            "keyword": keyword, "search_date": search_date, "ready_only": ready_only,
            "page": page, "page_size": page_size,
        })
        rows = list(self.school_results)
        if not page_size:
            return rows
        offset = (page - 1) * page_size
        return rows[offset:offset + page_size]

    def search_courses(self, keyword="", page=1, page_size=16, semesters=None):
        self.search_calls.append({
            "keyword": keyword, "page": page, "page_size": page_size, "semesters": semesters,
        })
        return [{"id": "999", "name_zh": "我的搜索课", "professors": ["王老师"]}]

    def get_my_courses(self, page=1, page_size=16):
        self.my_calls.append((page, page_size))
        return [{"id": "555", "name_zh": "我的课程", "professors": ["赵老师"],
                 "school_year": "2026-2027", "semester": "1"}]

    def get_semesters(self):
        return []

    def get_course_info(self, courseID):
        self.info_calls.append(courseID)
        return ([{"provider": "aita", "course_id": courseID, "id": "456",
                  "title": "第一节", "started_at": "2026-12-23"}], "测试课", "张老师")


async def _settle(pilot, turns=5):
    for _ in range(turns):
        await pilot.pause()


class TuiSchoolSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_school_option_only_shown_for_aita(self):
        import tui

        app = tui.CourseApp(platform="aita", provider=FakeSchoolProvider())
        async with app.run_test() as pilot:
            await pilot.pause()
            ol = app.screen.query_one("#course-actions", tui.OptionList)
            ids = [option.id for option in ol.options]
            self.assertEqual(ids, ["by-id", "by-search", "by-school", "by-mine"])

        with patch.object(tui.utils, "read_auth", return_value=""):
            yanhe_app = tui.CourseApp(platform="yanhe", provider=FakeSchoolProvider())
        async with yanhe_app.run_test() as pilot:
            await pilot.pause()
            ol = yanhe_app.screen.query_one("#course-actions", tui.OptionList)
            ids = [option.id for option in ol.options]
            self.assertNotIn("by-school", ids)

    async def test_pilot_school_search_selects_course_into_course_flow(self):
        import tui

        provider = FakeSchoolProvider()
        app = tui.CourseApp(platform="aita", provider=provider)
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.pause()
            await pilot.press("down", "down", "enter")
            await _settle(pilot, 2)
            self.assertIsInstance(app.screen, tui.SearchSchoolScreen)
            self.assertEqual(app.screen.query_one("#search-date", tui.Input).value,
                             date.today().isoformat())
            self.assertTrue(app.screen.query_one("#ready-only", tui.Checkbox).value)

            app.screen.query_one("#keyword", tui.Input).value = "数学"
            app.screen.query_one("#search-date", tui.Input).value = "2026-12-20"
            await pilot.click("#search-btn")
            await _settle(pilot)
            self.assertEqual(provider.school_calls, [{
                "keyword": "数学", "search_date": "2026-12-20", "ready_only": True,
                "page": 1, "page_size": 16,
            }])
            self.assertIsInstance(app.screen, tui.PickOneScreen)
            self.assertEqual(app.screen.query_one("#pick", tui.OptionList).option_count, 2)

            await pilot.press("end", "enter")
            await _settle(pilot, 8)
            self.assertEqual(provider.info_calls, ["102"])
            self.assertIn("102", provider.auth_calls)
            self.assertEqual(provider.my_calls, [])
            self.assertIsInstance(app.screen, tui.MultiVideoScreen)

    async def test_duplicate_course_names_are_selectable_separately(self):
        """反例：两门同名同教师的课，选择列表不能崩溃且能分别选中。"""
        import tui

        provider = FakeSchoolProvider()
        provider.school_results = [
            {"id": "201", "name_zh": "高等数学", "professors": ["张老师"],
             "college_name": "数学学院", "school_year": "2026-2027", "semester": 1},
            {"id": "202", "name_zh": "高等数学", "professors": ["张老师"],
             "college_name": "数学学院", "school_year": "2026-2027", "semester": 1},
        ]
        app = tui.CourseApp(platform="aita", provider=provider)
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.pause()
            await pilot.press("down", "down", "enter")
            await _settle(pilot, 2)
            app.screen.query_one("#search-date", tui.Input).value = ""
            await pilot.click("#search-btn")
            await _settle(pilot)
            pick = app.screen.query_one("#pick", tui.OptionList)
            self.assertEqual(pick.option_count, 2)
            ids = [option.id for option in pick.options]
            self.assertEqual(sorted(ids), ["201", "202"])
            # 直接点选第二门：同名展示文字下必须按课程 id 命中，不能选成第一门
            pick.highlighted = 1
            await pilot.press("enter")
            await _settle(pilot, 8)
            self.assertEqual(provider.info_calls, [ids[1]])

    async def test_invalid_date_shows_message_without_calling_provider(self):
        import tui

        provider = FakeSchoolProvider()
        app = tui.CourseApp(platform="aita", provider=provider)
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.pause()
            screen = tui.SearchSchoolScreen()
            app.push_screen(screen)
            await _settle(pilot, 2)
            screen.query_one("#search-date", tui.Input).value = "2026-13-01"
            screen._do_search()
            await _settle(pilot, 3)
            self.assertIsInstance(app.screen, tui.MessageScreen)
            info = str(app.screen.query_one("#info", tui.Static).content)
            self.assertIn("YYYY-MM-DD", info)
            self.assertEqual(provider.school_calls, [])

    async def test_empty_result_and_ready_only_switch(self):
        import tui

        provider = FakeSchoolProvider()
        provider.school_results = []
        app = tui.CourseApp(platform="aita", provider=provider)
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.pause()
            screen = tui.SearchSchoolScreen()
            app.push_screen(screen)
            await _settle(pilot, 2)
            screen.query_one("#ready-only", tui.Checkbox).value = False
            screen.query_one("#search-date", tui.Input).value = ""
            screen._do_search()
            await _settle(pilot, 3)
            self.assertEqual(provider.school_calls, [{
                "keyword": "", "search_date": None, "ready_only": False,
                "page": 1, "page_size": 16,
            }])
            self.assertIsInstance(app.screen, tui.MessageScreen)
            info = str(app.screen.query_one("#info", tui.Static).content)
            self.assertIn("未找到任何课程", info)


class WebUiSchoolSearchTests(unittest.TestCase):
    def test_scope_all_calls_search_all_courses(self):
        import webui_interface as web

        provider = Mock()
        provider.ensure_auth.return_value = True
        provider.search_all_courses.return_value = [{"id": "101", "name_zh": "数学"}]
        with patch.object(web, "provider_for", return_value=provider):
            client = web.app.test_client()
            response = client.get("/search_courses", query_string={
                "platform": "aita", "scope": "all", "keyword": "数",
                "date": "2026-12-20", "ready_only": "1",
            })
            self.assertEqual(response.status_code, 200)
            body = response.get_json()
            self.assertEqual(body["code"], 0)
            self.assertEqual(body["data"]["data"], [{"id": "101", "name_zh": "数学"}])
            self.assertEqual(body["data"]["current_page"], 1)
            self.assertIn("last_page", body["data"])
            provider.search_all_courses.assert_called_once_with(
                keyword="数", search_date="2026-12-20", ready_only=True,
                page=1, page_size=0)
            provider.search_courses.assert_not_called()
            self.assertEqual(body["data"]["total"], 1)

            provider.search_all_courses.reset_mock()
            default_response = client.get(
                "/search_courses?platform=aita&scope=all&keyword=数")
            self.assertEqual(default_response.status_code, 200)
            provider.search_all_courses.assert_called_once_with(
                keyword="数", search_date=None, ready_only=False,
                page=1, page_size=0)

    def test_default_and_mine_scope_keep_existing_behavior(self):
        import webui_interface as web

        provider = Mock()
        provider.ensure_auth.return_value = True
        provider.search_courses.return_value = [{"id": "999", "name_zh": "我的搜索课"}]
        with patch.object(web, "provider_for", return_value=provider):
            client = web.app.test_client()
            for query in (
                "platform=aita&keyword=数",
                "platform=aita&scope=mine&keyword=数",
                "platform=yanhe&scope=all&keyword=数",
            ):
                with self.subTest(query=query):
                    response = client.get(f"/search_courses?{query}")
                    self.assertEqual(response.status_code, 200)
                    body = response.get_json()
                    self.assertEqual(body["code"], 0)
                    self.assertEqual(body["data"]["data"],
                                     [{"id": "999", "name_zh": "我的搜索课"}])
        provider.search_all_courses.assert_not_called()
        self.assertEqual(provider.search_courses.call_count, 3)
        for call in provider.search_courses.call_args_list:
            self.assertEqual(call.kwargs, {
                "keyword": "数", "page": 1, "page_size": 16, "semesters": None,
            })

    def test_school_pagination_second_page_differs_from_first(self):
        """反例：超过 16 门时第 2 页必须是后半段，不能重复第 1 页。"""
        import webui_interface as web

        provider = Mock()
        provider.ensure_auth.return_value = True
        provider.search_all_courses.return_value = [
            {"id": str(i), "name_zh": f"课程{i:02d}"} for i in range(20)]
        with patch.object(web, "provider_for", return_value=provider):
            client = web.app.test_client()
            first = client.get("/search_courses?platform=aita&scope=all&page=1").get_json()
            second = client.get("/search_courses?platform=aita&scope=all&page=2").get_json()
        self.assertEqual(first["data"]["total"], 20)
        self.assertEqual(first["data"]["last_page"], 2)
        self.assertEqual([c["id"] for c in first["data"]["data"]],
                         [str(i) for i in range(16)])
        self.assertEqual([c["id"] for c in second["data"]["data"]], ["16", "17", "18", "19"])
        self.assertEqual(second["data"]["current_page"], 2)


class CliSchoolSearchTests(unittest.TestCase):
    def test_aita_empty_reference_searches_school_by_keyword(self):
        import main

        provider = FakeSchoolProvider()
        inputs = iter(["", "数学", "1"])
        args = argparse.Namespace(platform="aita", course=None, tracks="main")
        with patch.object(main, "provider_for", return_value=provider), \
             patch.object(main, "_do_download", return_value=[]), \
             patch("builtins.input", side_effect=lambda _prompt="": next(inputs)), \
             contextlib.redirect_stdout(io.StringIO()) as stdout:
            main.main_plain(args)
        self.assertEqual(provider.school_calls, [{
            "keyword": "数学", "search_date": None, "ready_only": False,
            "page": 1, "page_size": 100,
        }])
        self.assertEqual(provider.my_calls, [])
        self.assertEqual(provider.info_calls, ["102"])
        printed = stdout.getvalue()
        self.assertIn("[0] 数学分析", printed)
        self.assertIn("[1] 高等数学", printed)

    def test_aita_school_keyword_eof_falls_back_to_my_courses(self):
        import main

        provider = FakeSchoolProvider()
        calls = []

        def fake_input(prompt=""):
            calls.append(prompt)
            if len(calls) == 1:
                return ""
            if len(calls) == 2:
                raise EOFError
            return "0"

        args = argparse.Namespace(platform="aita", course=None, tracks="main")
        with patch.object(main, "provider_for", return_value=provider), \
             patch.object(main, "_do_download", return_value=[]), \
             patch("builtins.input", side_effect=fake_input), \
             contextlib.redirect_stdout(io.StringIO()):
            main.main_plain(args)
        self.assertEqual(provider.school_calls, [])
        self.assertTrue(provider.my_calls)
        self.assertEqual(provider.info_calls, ["555"])

    def test_yanhe_empty_reference_still_lists_my_courses_directly(self):
        import main

        provider = FakeSchoolProvider()
        inputs = iter(["", "0"])
        args = argparse.Namespace(platform="yanhe", course=None, tracks="main")
        with patch.object(main, "provider_for", return_value=provider), \
             patch.object(main.utils, "ensure_auth", return_value=True), \
             patch.object(main, "_do_download", return_value=[]), \
             patch("builtins.input", side_effect=lambda _prompt="": next(inputs)):
            main.main_plain(args)
        self.assertEqual(provider.school_calls, [])
        self.assertTrue(provider.my_calls)
        self.assertEqual(provider.info_calls, ["555"])


if __name__ == "__main__":
    unittest.main()

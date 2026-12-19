"""Offline AITA contract tests using response shapes from research/06 §§3,16.2b."""

import os
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from http.cookiejar import LWPCookieJar, MozillaCookieJar

import requests

from aita_client import (AitaAuthError, AitaClient, AitaError, CAS_SERVICE,
                         PLAY_REFERER, PLAY_UA, sign_media_url)
import auth_aita


class FakeSession:
    def __init__(self, *responses):
        self.cookies = requests.cookies.RequestsCookieJar()
        self.responses = list(responses)
        self.calls = []
        self.cookie_snapshots = []
        self.trust_env = True

    def close(self):
        pass

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        self.cookie_snapshots.append(self.cookies.get_dict())
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        status, payload = self.responses.pop(0)
        response = requests.Response()
        response.status_code = status
        response._content = requests.compat.json.dumps(payload).encode() if isinstance(payload, dict) else payload
        response.url = url
        return response


def vlab(items, total=None):
    return (200, {"code": 1000, "message": "", "status": 200,
                  "params": {"result": {"data": items, "page": 1,
                                        "total": len(items) if total is None else total,
                                        "per-page": 16}}})


def detail(sub_list, **extra):
    return (200, {"code": 0, "msg": "ok", "data": {"Title": "实验课", "Teacher": "王老师",
                                               "sub_list": sub_list, **extra}})


class AitaClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jar = Path(self.tmp.name) / "aita.lwp"

    def client(self, *responses):
        session = FakeSession(*responses)
        return AitaClient(cookie_file=self.jar, session=session), session

    def test_auth_is_separate_persistent_cookie_and_rejects_legacy_token(self):
        client, session = self.client(vlab([]))
        with self.assertRaises(AitaAuthError):
            client.set_auth("a" * 32)
        encoded_fixture = "serialized%3DeyJabcdefgh.eyJabcdefgh.abcdefgh"
        client.set_auth(f"_token={encoded_fixture}; PHPSESSID=abc")
        self.assertEqual(len(session.calls), 1)
        self.assertTrue(client.has_auth())
        self.assertEqual(self.jar.stat().st_mode & 0o777, 0o600)
        second, _ = self.client()
        self.assertTrue(second.has_auth())
        self.assertEqual(second.session.cookies.get("PHPSESSID"), "abc")

    def test_cookie_file_environment_override(self):
        override = Path(self.tmp.name) / "override.lwp"
        with patch.dict(os.environ, {"AITA_COOKIE_FILE": str(override)}):
            client = AitaClient(session=FakeSession(vlab([])))
            client.set_auth("_token=opaque")
        self.assertTrue(override.exists())
        self.assertEqual(client.cookie_file, override)

    def test_existing_netscape_cookie_jar_loads(self):
        jar = MozillaCookieJar(str(self.jar))
        jar.set_cookie(requests.cookies.create_cookie(name="_token", value="from-file",
                                                      domain=".yanhekt.cn", path="/"))
        jar.save(ignore_discard=True)
        self.assertTrue(AitaClient(cookie_file=self.jar, session=FakeSession()).has_auth())

    def test_load_filters_foreign_cookies_from_existing_lwp(self):
        jar = LWPCookieJar(str(self.jar))
        jar.set_cookie(requests.cookies.create_cookie(name="_token", value="own",
                                                      domain=".yanhekt.cn", path="/"))
        jar.set_cookie(requests.cookies.create_cookie(name="TGC", value="foreign",
                                                      domain="login.bit.edu.cn", path="/"))
        jar.save(ignore_discard=True)
        client = AitaClient(cookie_file=self.jar, session=FakeSession())
        self.assertEqual({cookie.name for cookie in client.session.cookies}, {"_token"})

    def test_root_host_only_cookie_is_not_an_aita_session(self):
        client, session = self.client(vlab([]))
        session.cookies.set("_token", "eyJabcdefgh.eyJabcdefgh.abcdefgh",
                            domain="yanhekt.cn", path="/")
        self.assertFalse(client.has_auth())
        client.get_my_courses()
        self.assertIsNone(session.calls[0][1]["headers"]["Authorization"])

    def test_foreign_same_name_token_never_authenticates_or_enters_aita_jar(self):
        client, session = self.client(vlab([]))
        foreign = "eyJforeign1.eyJforeign2.foreignsig"
        own = "eyJabcdefgh.eyJabcdefgh.abcdefgh"
        session.cookies.set("_token", foreign, domain="login.bit.edu.cn", path="/")
        session.cookies.set("TGC", "foreign-ticket", domain="login.bit.edu.cn", path="/")
        session.cookies.set("_token", own, domain=".YANHEKT.CN", path="/")
        client.get_my_courses()
        self.assertEqual(session.calls[0][1]["headers"]["Authorization"], "Bearer " + own)
        client._save_cookies()
        reloaded = AitaClient(cookie_file=self.jar, session=FakeSession())
        self.assertEqual({c.name for c in reloaded.session.cookies}, {"_token"})
        self.assertEqual(next(iter(reloaded.session.cookies)).value, own)

    def test_token_must_match_aita_host_and_api_path(self):
        client, session = self.client(vlab([]))
        foreign = "eyJforeign1.eyJforeign2.foreignsig"
        session.cookies.set("_token", foreign,
                            domain="login.bit.edu.cn", path="/")
        session.cookies.set("_token", "eyJabcdefgh.eyJabcdefgh.abcdefgh",
                            domain=".yanhekt.cn", path="/casapi")
        self.assertFalse(client.has_auth())
        client.get_my_courses()
        self.assertIsNone(session.calls[0][1]["headers"]["Authorization"])

    def test_set_auth_rejected_candidate_preserves_old_disk_and_memory(self):
        client, session = self.client(vlab([]), (403, b"Auth Forbidden"))
        client.set_auth("_token=old; PHPSESSID=old-session")
        before = self.jar.read_bytes()
        with self.assertRaises(AitaAuthError):
            client.set_auth("_token=bad")
        self.assertEqual(self.jar.read_bytes(), before)
        self.assertEqual(client.session.cookies.get("_token"), "old")
        self.assertEqual(client.session.cookies.get("PHPSESSID"), "old-session")
        self.assertEqual(len(session.calls), 2)
        self.assertEqual([snapshot["_token"] for snapshot in session.cookie_snapshots], ["old", "bad"])

    def test_set_auth_success_replaces_whole_session_after_validation(self):
        client, session = self.client(vlab([]), vlab([]))
        client.set_auth("_token=old; PHPSESSID=old-session")
        client.set_auth("_token=new")
        self.assertEqual(client.session.cookies.get("_token"), "new")
        self.assertNotIn("PHPSESSID", [c.name for c in client.session.cookies])
        self.assertEqual(len(session.calls), 2)

    def test_failed_atomic_replace_keeps_previous_file_and_memory(self):
        client, session = self.client(vlab([]), vlab([]))
        client.set_auth("_token=old")
        before = self.jar.read_bytes()
        with patch("aita_client.os.replace", side_effect=OSError("simulated disk failure")):
            with self.assertRaises(OSError):
                client.set_auth("_token=new")
        self.assertEqual(self.jar.read_bytes(), before)
        self.assertEqual(client.session.cookies.get("_token"), "old")
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(list(Path(self.tmp.name).glob(".aita-cookie-*")), [])

    def test_save_cookie_file_without_unix_fchmod(self):
        client, session = self.client(vlab([]))

        class WindowsLikeOs:
            def __getattr__(self, name):
                if name == "fchmod":
                    raise AttributeError(name)
                return getattr(os, name)

        with patch("aita_client.os", WindowsLikeOs()):
            client.set_auth("_token=portable")
        self.assertEqual(len(session.calls), 1)
        self.assertTrue(self.jar.exists())
        self.assertTrue(AitaClient(cookie_file=self.jar, session=FakeSession()).has_auth())

    def test_cookie_named_token_rejects_legacy_32hex_without_replacing_old(self):
        client, session = self.client(vlab([]))
        client.set_auth("_token=old")
        before = self.jar.read_bytes()
        with self.assertRaises(AitaAuthError):
            client.set_auth("_token=" + "a" * 32)
        self.assertEqual(self.jar.read_bytes(), before)
        self.assertEqual(client.session.cookies.get("_token"), "old")
        self.assertEqual(len(session.calls), 1)

    def test_course_envelope_pagination_and_teacher_metadata(self):
        items = [{"Id": 94562, "Title": "自主移动机器人基础", "Teacher": "王老师",
                  "Teachers": [{"Name": "王老师"}, {"Name": "李老师"}],
                  "Term": "_42_", "TermName": "2026-2027-1"}]
        client, session = self.client(vlab(items, total=52))
        rows = client.get_my_courses(page=2, page_size=1)
        self.assertEqual(rows[0]["professors"], ["王老师", "李老师"])
        self.assertEqual((rows[0]["school_year"], rows[0]["semester"]), ("2026-2027", 1))
        self.assertEqual(session.calls[0][1]["params"], {"nowpage": 2, "per-page": 1})

    def test_search_pages_my_courses_before_filtering(self):
        client, session = self.client(
            vlab([{"Id": 1, "Title": "数学", "Term": "_42_", "TermName": "2026-2027-1"}], total=2),
            vlab([{"Id": 2, "Title": "物理实验", "Term": "_42_", "TermName": "2026-2027-1"}], total=2),
        )
        rows = client.search_courses("物理", page=1, page_size=16, semesters=["42"])
        self.assertEqual([r["id"] for r in rows], [2])
        self.assertEqual(len(session.calls), 2)
        self.assertTrue(all("account-profile/course" in url for url, _ in session.calls))

    def test_term_envelope_without_inner_code(self):
        client, _ = self.client((200, {"success": True, "result": {"data": {
            "a0": [{"id": "42", "term_name": "2026-2027-1"}],
            "a1": {"id": 41, "term_name": "2025-2026-2"}}, "err": ""}}))
        self.assertEqual(client.get_semesters(), [{"id": "42", "name": "2026-2027-1"},
                                                  {"id": "41", "name": "2025-2026-2"}])

    def test_nested_lesson_directory_accepts_strings_and_missing_teacher(self):
        tree = {"2026": {"2026.3.2": [{"id": 12, "sub_title": "第1节", "sub_status": "6",
                                           "class_begin": 123, "room_name": "理教楼"}],
                         "6": {"3": [{"id": 13, "sub_title": "第2节", "sub_status": 5}]}}}
        client, _ = self.client(detail(tree, Teacher=None))
        lessons, name, teacher = client.get_course_info("94562")
        self.assertEqual(([x["id"] for x in lessons], name, teacher), ([12, 13], "实验课", "未知教师"))
        self.assertEqual((lessons[0]["provider"], lessons[0]["status_label"], lessons[0]["location"]),
                         ("aita", "有回放", "理教楼"))
        self.assertEqual(lessons[1]["sub_status"], 5)
        self.assertEqual(lessons[0]["started_at"], "1970-01-01 08:02:03")

    def test_teacher_name_comes_from_person_record_not_numeric_id(self):
        client, _ = self.client(vlab([{"Id": 1, "Title": "课", "Teacher": "12345",
                                      "Teachers": [{"name_zh": "张老师"}, {"Realname": "李老师"}]}]))
        self.assertEqual(client.get_my_courses()[0]["professors"], ["张老师", "李老师"])

    def test_empty_directory_is_valid_course(self):
        client, _ = self.client(detail({}))
        self.assertEqual(client.get_course_info("1")[0], [])

    def test_media_keeps_segments_and_prefers_mp4_without_duplicate_whole_course(self):
        media = {"code": 0, "data": {
            "duration": 600,
            "content": {"playback": {"url": "/play/frim_files/teacher/full.mp4"},
                        "save_playback": {"contents": "/play/teacher/all.m3u8"}},
            "video_list": [{"type": 3, "preview_url": "/play/teacher/all.m3u8"},
                           {"type": 2, "preview_url": "/play/ppt/p.mp4"},
                           {"type": 4, "preview_url": "/play/student/s.mp4"}],
            "segment_video_list": [
                {"start_time": 20, "duration": 20, "teacher_list": [{"url": "/play/teacher/b.mp4"}],
                 "ppt_list": [{"url": "/play/ppt/b.mp4"}]},
                {"start_time": 10, "duration": 10, "teacher_list": [{"url": "/play/teacher/a.mp4"}],
                 "ppt_list": [{"url": "/play/ppt/a.m3u8"}]}],
            "audio_list": [{"url": "/play/audio/late.aac", "start_time": 20},
                           {"url": "/play/audio/early.aac", "start_time": 10}]}}
        client, _ = self.client((200, media))
        tracks = client.get_lesson_media(1, 12)
        self.assertEqual([x["url"].rsplit("/", 1)[-1] for x in tracks["main"]], ["a.mp4", "b.mp4"])
        self.assertEqual([x["url"].rsplit("/", 1)[-1] for x in tracks["vga"]], ["a.m3u8", "b.mp4"])
        self.assertEqual([x["url"].rsplit("/", 1)[-1] for x in tracks["student"]], ["s.mp4"])
        self.assertEqual([x["url"].rsplit("/", 1)[-1] for x in tracks["audio"]], ["early.aac", "late.aac"])

    def test_media_without_segments_prefers_mp4_over_hls(self):
        client, _ = self.client((200, {"code": 0, "data": {
            "content": {"playback": {"url": "/play/main.mp4"},
                        "save_playback": {"contents": "/play/main.m3u8"}},
            "video_list": [{"type": 3, "preview_url": "/play/main.m3u8"}]}}))
        self.assertEqual(client.get_lesson_media(1, 2)["main"][0]["url"],
                         "https://aita.yanhekt.cn/play/main.mp4")

    def test_real_shaped_numeric_keyed_media_maps(self):
        client, _ = self.client((200, {"code": 0, "data": {
            "content": {"playback": {"url": "/play/frim_files/teacher/full.mp4"},
                        "save_playback": {"contents": "/play/teacher/all.m3u8", "contents_duration": 5916}},
            "video_list": {"0": {"type": "4", "preview_url": "/play/student/full.mp4", "duration": "5821"},
                           "1": {"type": "3", "preview_url": "/play/teacher/all.m3u8", "duration": "5916"},
                           "2": {"type": "2", "preview_url": "/play/ppt/full.mp4", "duration": "5915"}},
            "segment_video_list": {"0": {"teacher_list": {"type": "3", "preview_url": "/play/teacher/all.m3u8"},
                                        "student_list": {"type": "4", "preview_url": "/play/student/full.mp4"},
                                        "ppt_list": {"type": "2", "preview_url": "/play/ppt/alternate.m3u8"}}},
            "audio_list": {"0": {"start_time": 42, "url": "/play/audio/42.aac"}}}}))
        tracks = client.get_lesson_media(65826, 1507546)
        self.assertEqual([x["url"].rsplit("/", 1)[-1] for x in tracks["main"]], ["full.mp4"])
        self.assertEqual(tracks["vga"][0]["url"], "https://aita.yanhekt.cn/play/ppt/full.mp4")
        self.assertEqual(len(tracks["student"]), 1)
        self.assertEqual(tracks["audio"][0]["start_time"], 42)

    def test_empty_media_and_auth_errors_are_distinct(self):
        client, _ = self.client((200, {"code": 0, "data": {}}))
        with self.assertRaises(AitaError):
            client.get_lesson_media(1, 2)
        for response in [(403, b"Auth Forbidden"), (200, {"code": 5003, "msg": "expired"})]:
            with self.subTest(response=response[0]):
                client, _ = self.client(response)
                with self.assertRaises(AitaAuthError):
                    client.get_course_info(1)

    def test_transcript_segments_parse_from_research_shape(self):
        envelope = {"code": 0, "msg": "获取同传结果成功", "total": 1, "list": [
            {"all_content": [
                {"BeginSec": 1.5, "EndSec": 3.2, "Text": "同学们上课", "TransText": ""},
                {"BeginSec": 3, "EndSec": 4, "Text": "今天讲第一章", "TransText": ""}]}]}
        client, session = self.client((200, envelope))
        segments = client.get_lesson_transcript("1507546")
        self.assertEqual(segments, [
            {"begin": 1.5, "end": 3.2, "text": "同学们上课"},
            {"begin": 3.0, "end": 4.0, "text": "今天讲第一章"}])
        url, kwargs = session.calls[0]
        self.assertTrue(url.endswith("/courseapi/v3/web-socket/search-trans-result"))
        self.assertEqual(kwargs["params"], {"sub_id": "1507546", "format": "json"})

    def test_transcript_unpublished_is_empty_not_error(self):
        client, _ = self.client((200, {"code": 10002, "msg": "无数据"}))
        self.assertEqual(client.get_lesson_transcript(1), [])
        client, _ = self.client((200, {"code": 0, "msg": "ok", "list": []}))
        self.assertEqual(client.get_lesson_transcript(1), [])

    def test_transcript_unexpected_code_raises_protocol_error(self):
        client, _ = self.client((200, {"code": 7, "msg": "bad"}))
        with self.assertRaisesRegex(AitaError, "转录"):
            client.get_lesson_transcript(1)

    def test_media_two_segments_sharing_one_url_are_both_kept(self):
        media = {"code": 0, "data": {
            "video_list": [],
            "segment_video_list": [
                {"start_time": 10, "duration": 5, "teacher_list": [{"url": "/play/same.mp4"}]},
                {"start_time": 0, "duration": 10, "teacher_list": [{"url": "/play/same.mp4"}]}]}}
        client, _ = self.client((200, media))
        main = client.get_lesson_media(1, 2)["main"]
        self.assertEqual([x["start_time"] for x in main], [0, 10])

    def test_media_missing_start_time_sorts_last_in_server_order(self):
        media = {"code": 0, "data": {
            "audio_list": [{"url": "/play/none.aac"},
                           {"url": "/play/late.aac", "start_time": 20},
                           {"url": "/play/early.aac", "start_time": 5}]}}
        client, _ = self.client((200, media))
        audio = client.get_lesson_media(1, 2)["audio"]
        self.assertEqual([x["url"].rsplit("/", 1)[-1] for x in audio],
                         ["early.aac", "late.aac", "none.aac"])

    def test_single_segment_with_own_mp4_wins_over_whole_course_mp4(self):
        media = {"code": 0, "data": {
            "video_list": [{"type": 3, "preview_url": "/play/whole.mp4"}],
            "segment_video_list": [{"start_time": 0, "duration": 100,
                                    "teacher_list": [{"url": "/play/segment.mp4"}]}]}}
        client, _ = self.client((200, media))
        self.assertEqual(client.get_lesson_media(1, 2)["main"][0]["url"],
                         "https://aita.yanhekt.cn/play/segment.mp4")

    def test_media_with_fallbacks_exposes_hls_when_primary_is_direct_mp4(self):
        # 教师机位 frim_files MP4 可能已被源站清理(404)，而同机位 HLS 仍可播放：
        # 首选契约不变(仍 MP4)，但备用源必须保留同机位 HLS 供下载层回退。
        media = {"code": 0, "data": {
            "content": {"playback": {"url": "/play/frim_files/teacher/full.mp4"},
                        "save_playback": {"contents": "/play/teacher/all.m3u8"}},
            "video_list": [{"type": 3, "preview_url": "/play/teacher/all.m3u8"}],
            "segment_video_list": [{"teacher_list": {"type": 3, "preview_url": "/play/teacher/all.m3u8"}}]}}
        client, _ = self.client((200, media))
        primary, fallbacks = client.get_lesson_media_with_fallbacks(1, 2)
        self.assertEqual(primary["main"][0]["url"],
                         "https://aita.yanhekt.cn/play/frim_files/teacher/full.mp4")
        self.assertEqual([x["url"] for x in fallbacks["main"]],
                         ["https://aita.yanhekt.cn/play/teacher/all.m3u8"])
        client2, _ = self.client((200, media))
        self.assertEqual(client2.get_lesson_media(1, 2)["main"][0]["url"],
                         "https://aita.yanhekt.cn/play/frim_files/teacher/full.mp4")

    def test_media_with_fallbacks_empty_when_primary_already_hls(self):
        client, _ = self.client((200, {"code": 0, "data": {
            "video_list": [{"type": 3, "preview_url": "/play/teacher/all.m3u8"}]}}))
        primary, fallbacks = client.get_lesson_media_with_fallbacks(1, 2)
        self.assertEqual(primary["main"][0]["url"], "https://aita.yanhekt.cn/play/teacher/all.m3u8")
        self.assertEqual(fallbacks["main"], [])

    def test_sign_media_url_matches_player_algorithm(self):
        # Digest precomputed from the cmcPlayer formula: md5(path+uid+tenant+reversed(phone)+ts).
        signed = sign_media_url("https://aita.yanhekt.cn/play/a.m3u8", "7", "21",
                                "13800001234", "1700000000")
        self.assertEqual(signed,
                         "https://aita.yanhekt.cn/play/a.m3u8?t=7-1700000000-bfed893b2c2cab28a264c24566885c5b")

    def test_signed_media_caches_identity_and_sends_browser_headers(self):
        envelope = (200, {"code": 200, "params": {"id": 258254, "tenant_id": 21,
                                                  "phone": "13800001234"}})
        client, session = self.client(envelope, envelope)
        signed, headers = client.signed_media("https://aita.yanhekt.cn/play/a.m3u8")
        self.assertRegex(signed, r"\?t=258254-\d+-[0-9a-f]{32}$")
        self.assertEqual(headers, {"User-Agent": PLAY_UA, "Referer": PLAY_REFERER})
        client.signed_media("https://aita.yanhekt.cn/play/b.m3u8")
        self.assertEqual(len(session.calls), 1)  # identity cached after first call

    def test_signed_media_without_identity_fails_explicitly(self):
        empty = (200, {"code": 200, "params": {}})
        client, _ = self.client(empty, empty)  # 身份链探测两个端点，各给一个空响应
        with self.assertRaisesRegex(AitaAuthError, "身份"):
            client.signed_media("https://aita.yanhekt.cn/play/a.m3u8")

    def test_signed_media_falls_back_to_user_info_when_infosimple_is_null(self):
        # 2026-10-06 实测：部分会话形态下 infosimple 返回 data:null（无 params），
        # /userapi/v1/info 仍带 id/tenant_id/phone —— 回退链必须接住。
        empty = (200, {"code": 200, "data": None})
        full = (200, {"code": 200, "params": {"id": 258254, "tenant_id": 21,
                                              "phone": "13800015189"}})
        client, session = self.client(empty, full)
        signed, headers = client.signed_media("https://aita.yanhekt.cn/play/a.mp4")
        self.assertRegex(signed, r"\?t=258254-\d+-[0-9a-f]{32}$")
        self.assertEqual(headers, {"User-Agent": PLAY_UA, "Referer": PLAY_REFERER})
        client.signed_media("https://aita.yanhekt.cn/play/b.mp4")
        self.assertEqual(len(session.calls), 2)  # 身份缓存，不重取

    def test_signed_media_rejects_verifyphone_flag_as_phone(self):
        # verifyphone 是 "0"/"1" 标志位：拿它当 phone 签名会静默产出坏令牌。
        flag_only = (200, {"code": 200, "params": {"id": 258254, "tenant_id": 21,
                                                   "phone": "", "verifyphone": "0"}})
        client, _ = self.client(flag_only, flag_only)
        with self.assertRaisesRegex(AitaAuthError, "身份"):
            client.signed_media("https://aita.yanhekt.cn/play/a.mp4")

    def test_api_requests_stay_on_aita_origin(self):
        client, session = self.client(vlab([]))
        client.get_my_courses()
        self.assertTrue(session.calls[0][0].startswith("https://aita.yanhekt.cn/"))
        self.assertIsNone(session.calls[0][1]["headers"]["Authorization"])
        self.assertFalse(session.calls[0][1]["allow_redirects"])

    def test_nested_jwt_is_sent_as_bearer_only_on_api_headers(self):
        client, session = self.client(vlab([]), vlab([]))
        client.set_auth("_token=payload%3DeyJabcdefgh.eyJabcdefgh.abcdefgh")
        client.get_my_courses()
        self.assertEqual(session.calls[0][1]["headers"]["Authorization"],
                         "Bearer eyJabcdefgh.eyJabcdefgh.abcdefgh")
        self.assertNotIn("eyJ", session.calls[0][0])

    def test_opaque_token_uses_cookie_without_invalid_bearer(self):
        client, session = self.client(vlab([]), vlab([]))
        client.set_auth("_token=opaque")
        client.get_my_courses()
        self.assertIsNone(session.calls[0][1]["headers"]["Authorization"])

    def test_inherited_foreign_authorization_is_not_sent_without_aita_jwt(self):
        session = requests.Session()
        session.trust_env = False
        session.headers["Authorization"] = "Bearer foreign"
        client = AitaClient(cookie_file=self.jar, session=session)
        seen = []

        def send(prepared, **kwargs):
            seen.append(prepared.headers.get("Authorization"))
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(vlab([])[1]).encode()
            response.url = prepared.url
            return response

        with patch.object(session, "send", side_effect=send):
            client.get_my_courses()
        self.assertEqual(seen, [None])

    def test_default_session_ignores_proxy_and_netrc_environment(self):
        with patch("aita_client.requests.Session", return_value=FakeSession()) as factory:
            client = AitaClient(cookie_file=self.jar)
        factory.assert_called_once_with()
        self.assertFalse(client.session.trust_env)

    def test_cookie_import_keeps_old_jar_when_candidate_validation_fails(self):
        client, _ = self.client(vlab([]))
        client.set_auth("_token=old")
        before = self.jar.read_bytes()
        source = Path(self.tmp.name) / "browser.json"
        source.write_text('{"cookies":[{"name":"_token","value":"new","domain":".yanhekt.cn","path":"/"}]}')
        with self.assertRaises(AitaAuthError):
            auth_aita.import_cookies(source, client=client, session=FakeSession((403, b"Auth Forbidden")))
        self.assertEqual(self.jar.read_bytes(), before)

    def test_cookie_import_validates_and_persists_browser_state(self):
        client, _ = self.client()
        source = Path(self.tmp.name) / "browser.json"
        source.write_text('{"cookies":[{"name":"_token","value":"new","domain":".yanhekt.cn","path":"/"}]}')
        self.assertEqual(auth_aita.import_cookies(source, client=client, session=FakeSession(vlab([]))), 0)
        self.assertTrue(client.has_auth())
        self.assertEqual(self.jar.stat().st_mode & 0o777, 0o600)

    def test_storage_state_negative_expiry_is_session_cookie_but_positive_past_is_rejected(self):
        client, _ = self.client()
        source = Path(self.tmp.name) / "browser.json"
        source.write_text(json.dumps({"cookies": [{"name": "_token", "value": "fresh",
                                                   "domain": ".YANHEKT.CN", "path": "/",
                                                   "expires": -1}]}))
        auth_aita.import_cookies(source, client=client, session=FakeSession(vlab([])))
        self.assertTrue(client.has_auth())
        self.assertIsNone(next(c for c in client.session.cookies if c.name == "_token").expires)
        source.write_text(json.dumps({"cookies": [{"name": "_token", "value": "expired",
                                                   "domain": ".yanhekt.cn", "path": "/",
                                                   "expires": 1}]}))
        before = self.jar.read_bytes()
        with self.assertRaises(AitaAuthError):
            auth_aita.import_cookies(source, client=client, session=FakeSession(vlab([])))
        self.assertEqual(self.jar.read_bytes(), before)

    def test_imported_nested_jwt_authenticates_with_bearer(self):
        source = Path(self.tmp.name) / "browser.json"
        source.write_text('{"cookies":[{"name":"_token","value":"x%3DeyJabcdefgh.eyJabcdefgh.abcdefgh",'
                          '"domain":".yanhekt.cn","path":"/"}]}')
        session = FakeSession(vlab([]))
        client, _ = self.client()
        auth_aita.import_cookies(source, client=client, session=session)
        self.assertEqual(session.calls[0][1]["headers"]["Authorization"],
                         "Bearer eyJabcdefgh.eyJabcdefgh.abcdefgh")

    def test_browser_context_cookies_are_imported_before_close(self):
        source = Path(self.tmp.name) / "not-used"
        client, _ = self.client()
        events = []

        class Context:
            def __init__(self):
                self.pages = []

            def new_page(self):
                return self

            def goto(self, url):
                events.append(("goto", url))

            def cookies(self):
                events.append(("cookies", None))
                return [{"name": "_token", "value": "browser", "domain": ".yanhekt.cn",
                         "path": "/", "expires": -1}]

            def close(self):
                events.append(("close", None))

        class Chromium:
            def launch_persistent_context(self, **kwargs):
                events.append(("launch", kwargs["headless"]))
                return Context()

        class Playwright:
            chromium = Chromium()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        with patch("auth_aita._playwright", return_value=Playwright()):
            count = auth_aita.browser_login(client=client, profile=source, timeout=0.2,
                                            session=FakeSession(vlab([])))
        self.assertEqual(count, 0)
        self.assertTrue(client.has_auth())
        self.assertLess(events.index(("cookies", None)), events.index(("close", None)))

    def test_login_prewarms_exact_service_and_follows_callback_with_same_session(self):
        events = []

        class LoginSession(FakeSession):
            def get(self, url, **kwargs):
                events.append(("get", url))
                if url.endswith("ticket=example"):
                    self.cookies.set("_token", "issued", domain=".yanhekt.cn", path="/")
                    self.cookies.set("TGC", "foreign", domain="login.bit.edu.cn", path="/")
                return super().get(url, **kwargs)

        session = LoginSession((200, {}), (200, {}), vlab([]))

        class Login:
            def __init__(self, *, session, captcha_solver, sms_code_callback):
                self.session = session
                self.captcha_solver = captcha_solver
                self.sms_code_callback = sms_code_callback

            def login(self, username, password, callback_url):
                events.append(("login", callback_url))
                self.assert_same_session()
                return {"callback": "https://aita.yanhekt.cn/casapi/index.php?ticket=example"}

            def assert_same_session(self):
                assert self.session is session

        client, _ = self.client()
        with patch("aita_client.requests.Session", return_value=session), \
             patch("aita_client.importlib.import_module", return_value=SimpleNamespace(__version__="4.0.0", login=Login)):
            client.login("student", "password")
        self.assertEqual(events, [("get", CAS_SERVICE), ("login", CAS_SERVICE),
                                  ("get", "https://aita.yanhekt.cn/casapi/index.php?ticket=example"),
                                  ("get", "https://aita.yanhekt.cn/vlabpassportapi/v1/account-profile/course")])
        self.assertTrue(client.has_auth())
        self.assertNotIn("TGC", [cookie.name for cookie in client.session.cookies])
        reloaded = AitaClient(cookie_file=self.jar, session=FakeSession())
        self.assertNotIn("TGC", [cookie.name for cookie in reloaded.session.cookies])

    def test_login_missing_optional_dependency_is_explicit(self):
        client, _ = self.client()
        with patch("aita_client.importlib.import_module", side_effect=ImportError("cryptography")):
            with self.assertRaisesRegex(AitaAuthError, "依赖不可导入"):
                client.login("student", "password")

    def test_login_failed_course_validation_preserves_old_session_and_filters_foreign(self):
        client, _ = self.client(vlab([]))
        client.set_auth("_token=old")
        before = self.jar.read_bytes()

        class LoginSession(FakeSession):
            def get(self, url, **kwargs):
                if url.endswith("ticket=example"):
                    self.cookies.set("_token", "new", domain=".yanhekt.cn", path="/")
                    self.cookies.set("TGC", "foreign", domain="login.bit.edu.cn", path="/")
                return super().get(url, **kwargs)

        session = LoginSession((200, {}), (200, {}), (403, b"Auth Forbidden"))

        class Login:
            def __init__(self, *, session, captcha_solver, sms_code_callback):
                pass

            def login(self, username, password, callback_url):
                return {"callback": "https://aita.yanhekt.cn/casapi/index.php?ticket=example"}

        with patch("aita_client.requests.Session", return_value=session), \
             patch("aita_client.importlib.import_module", return_value=SimpleNamespace(__version__="4.0.0", login=Login)):
            with self.assertRaises(AitaAuthError):
                client.login("student", "password")
        self.assertEqual(self.jar.read_bytes(), before)
        self.assertEqual(client.session.cookies.get("_token"), "old")
        self.assertEqual(len(session.calls), 3)


if __name__ == "__main__":
    unittest.main()

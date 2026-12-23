"""Offline contract tests for AITA school-wide course search."""

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

import requests

from aita_client import (ORIGIN, SCHOOL_SEARCH, AitaAuthError, AitaClient,
                         AitaError, _aggregate_courses, _flatten_role_items)


class FakeSession:
    def __init__(self, *responses):
        self.cookies = requests.cookies.RequestsCookieJar()
        self.responses = list(responses)
        self.calls = []
        self.trust_env = True

    def close(self):
        pass

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        status, payload = self.responses.pop(0)
        response = requests.Response()
        response.status_code = status
        response._content = requests.compat.json.dumps(payload).encode() if isinstance(payload, dict) else payload
        response.url = url
        return response


def lesson(**overrides):
    item = {"course_id": 101, "sub_id": 1001, "course_title": "数学分析",
            "sub_title": "2026-06-18第1-2节", "lecturer_name": "张老师",
            "sub_status": 6, "term": "_42_", "term_name": "2026-2027-1",
            "kkxy_name": "数学学院", "room_name": "理教楼101",
            "course_begin": "2026-06-18 08:00:00"}
    item.update(overrides)
    return item


def envelope(items, code=0, msg="ok", total=None):
    payload = {"code": code, "msg": msg, "list": items}
    if total is not None:
        payload["total"] = total
    return (200, payload)


class AitaSchoolSearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jar = Path(self.tmp.name) / "aita.lwp"

    def client(self, *responses):
        session = FakeSession(*responses)
        return AitaClient(cookie_file=self.jar, session=session), session

    def test_flat_items_parse_and_request_params(self):
        rows = [lesson()]
        client, session = self.client(envelope(rows, total=1))
        result = client.search_all_courses("数学", search_date="2026-06-18")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["name_zh"], "数学分析")

        url, kwargs = session.calls[0]
        self.assertEqual(url, ORIGIN + SCHOOL_SEARCH)
        params = kwargs["params"]
        self.assertEqual(params["tenant"], 21)
        self.assertEqual(params["search_time"], "2026-06-18")
        self.assertEqual(params["like_title"], "数学")
        self.assertEqual(params["per_page"], 1000)
        # 缺省不传 sub_live_status：不传即全集，显式 IN 列表可能漏掉未知状态码
        self.assertNotIn("sub_live_status", params)
        for forbidden in ("need_time_quantum", "unique_course", "sub_public", "tenant_code",
                          "role_id", "date", "start_date", "end_date", "course_student_type"):
            self.assertNotIn(forbidden, params)

        client, session = self.client(envelope([]))
        self.assertEqual(client.search_all_courses("   ", ready_only=True), [])
        params = session.calls[0][1]["params"]
        self.assertNotIn("like_title", params)
        self.assertEqual(params["sub_live_status"], "6")

    def test_grouped_items_are_flattened(self):
        a = lesson(course_id=1, course_title="课程A", sub_id=11)
        b = lesson(course_id=2, course_title="课程B", sub_id=22)
        grouped = [{"quantum": "1-2", "list": [a, b]}, {"quantum": "3-4", "list": []}]
        client, _ = self.client(envelope(grouped))
        rows = client.search_all_courses()
        self.assertEqual([row["name_zh"] for row in rows], ["课程A", "课程B"])

        self.assertEqual(_flatten_role_items(None), [])
        self.assertEqual(_flatten_role_items([a, grouped[0], None, "bad"]), [a, a, b])

    def test_same_course_aggregates_professors_counts_and_samples(self):
        lessons = [
            lesson(course_id=101, sub_id=11, lecturer_name="王老师",
                   sub_title="2026-06-18第1-2节", course_begin="2026-06-18 08:00:00",
                   room_name="理教楼101"),
            lesson(course_id="101", sub_id=12, lecturer_name="李老师", sub_status="6",
                   sub_title="2026-06-19第3-4节", course_begin="2026-06-19 10:00:00",
                   room_name="理教楼102"),
            lesson(course_id=101, sub_id=13, lecturer_name="王老师",
                   sub_title="2026-06-17第5-6节", course_begin="2026-06-17 14:00:00"),
            lesson(course_id=101, sub_id=14, lecturer_name=""),
            lesson(course_id=101, sub_id=15, lecturer_name="赵老师"),
            lesson(course_id=101, sub_id=16, lecturer_name="赵老师"),
            lesson(course_id=101, sub_id=17, lecturer_name=None),
        ]
        client, _ = self.client(envelope(lessons))
        rows = client.search_all_courses()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], "101")
        self.assertEqual(row["course_id"], "101")
        self.assertEqual(row["professors"], ["王老师", "李老师", "赵老师"])
        self.assertEqual(row["sub_count"], 7)
        self.assertEqual(len(row["lessons_sample"]), 5)
        self.assertEqual(row["lessons_sample"][0], {
            "sub_id": 11, "title": "2026-06-18第1-2节", "sub_status": 6,
            "started_at": "2026-06-18 08:00:00", "location": "理教楼101"})
        self.assertEqual(row["lessons_sample"][1]["sub_status"], "6")
        self.assertEqual((row["earliest"], row["latest"]), ("2026-06-17", "2026-06-19"))
        self.assertEqual(row["college_name"], "数学学院")
        self.assertEqual(row["provider"], "aita")
        self.assertEqual(row["origin_item"], lessons[0])

        # 课程名稳定排序 + 本地分页切片
        batch = [lesson(course_id=i, course_title=name)
                 for i, name in enumerate(["乙课", "甲课", "甲课", "丁课", "丙课", "戊课"], start=1)]
        client, _ = self.client(envelope(batch), envelope(batch))
        page1 = client.search_all_courses(page=1, page_size=3)
        page2 = client.search_all_courses(page=2, page_size=3)
        self.assertEqual([r["name_zh"] for r in page1 + page2],
                         sorted(["乙课", "甲课", "甲课", "丁课", "丙课", "戊课"]))
        self.assertEqual(len(page1), 3)
        self.assertEqual(len(page2), 3)

    def test_stable_sort_keeps_first_seen_order_for_ties(self):
        batch = [lesson(course_id=1, course_title="同名课", sub_id=1),
                 lesson(course_id=2, course_title="同名课", sub_id=2),
                 lesson(course_id=3, course_title="另一门", sub_id=3)]
        self.assertEqual([r["id"] for r in _aggregate_courses(batch)], ["3", "1", "2"])

    def test_course_name_key_fallback_order(self):
        items = [
            lesson(course_id=1, course_title="正名", title="备选1", course_name="备选2"),
            lesson(course_id=2, course_title="  ", title="备选1", course_name="备选2"),
            lesson(course_id=3, course_title=None, title="", course_name="备选2"),
            lesson(course_id=4, course_title=None, title=None, course_name=None,
                   sub_title="大学物理（上）第6-7节"),
            lesson(course_id=5, course_title=None, title=None, course_name=None,
                   sub_title="第6-7节"),
            lesson(course_id=6, course_title=None, title=None, course_name=None,
                   sub_title=""),
        ]
        rows = _aggregate_courses(items)
        by_id = {r["id"]: r["name_zh"] for r in rows}
        self.assertEqual(by_id, {"1": "正名", "2": "备选1", "3": "备选2",
                                 "4": "大学物理（上）", "5": "未命名课程",
                                 "6": "未命名课程"})

    def test_term_name_split_and_term_fallback(self):
        items = [
            lesson(course_id=1, term_name="2026-2027-1", term="_42_"),
            lesson(course_id=2, term_name="2025-2026-2", term="_41_"),
            lesson(course_id=3, term_name="", term="_42_"),
            lesson(course_id=4, term_name=None, term="43"),
            lesson(course_id=5, term_name=None, term=None),
        ]
        rows = {r["id"]: r for r in _aggregate_courses(items)}
        self.assertEqual((rows["1"]["school_year"], rows["1"]["semester"]), ("2026-2027", 1))
        self.assertEqual((rows["2"]["school_year"], rows["2"]["semester"]), ("2025-2026", 2))
        self.assertEqual((rows["3"]["school_year"], rows["3"]["semester"]), ("", "42"))
        self.assertEqual((rows["4"]["school_year"], rows["4"]["semester"]), ("", "43"))
        self.assertEqual((rows["5"]["school_year"], rows["5"]["semester"]), ("", ""))

    def test_ready_only_keeps_only_sub_status_6_sources(self):
        items = [
            lesson(course_id=1, course_title="有回放课", sub_id=11, sub_status=6),
            lesson(course_id=1, course_title="有回放课", sub_id=12, sub_status="6"),
            lesson(course_id=1, course_title="有回放课", sub_id=13, sub_status=3),
            lesson(course_id=2, course_title="未开始课", sub_id=21, sub_status=2),
        ]
        client, session = self.client(envelope(items))
        rows = client.search_all_courses(ready_only=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["id"], rows[0]["sub_count"]), ("1", 2))
        self.assertEqual([s["sub_id"] for s in rows[0]["lessons_sample"]], [11, 12])
        self.assertEqual(session.calls[0][1]["params"]["sub_live_status"], "6")

        client, _ = self.client(envelope(items))
        all_rows = client.search_all_courses(ready_only=False)
        self.assertEqual({r["id"] for r in all_rows}, {"1", "2"})

    def test_student_type_passthrough(self):
        client, session = self.client(envelope([]), envelope([]), envelope([]))
        client.search_all_courses()
        client.search_all_courses(student_type=1)
        client.search_all_courses(student_type=2)
        self.assertNotIn("course_student_type", session.calls[0][1]["params"])
        self.assertEqual(session.calls[1][1]["params"]["course_student_type"], 1)
        self.assertEqual(session.calls[2][1]["params"]["course_student_type"], 2)

    def test_empty_null_code_and_invalid_list_shapes(self):
        client, session = self.client(envelope([]), envelope(None))
        self.assertEqual(client.search_all_courses(), [])
        self.assertEqual(client.search_all_courses(), [])
        self.assertEqual(len(session.calls), 2)

        client, _ = self.client(envelope([], code=40001, msg="参数错误"))
        with self.assertRaisesRegex(AitaError, "参数错误"):
            client.search_all_courses()

        for bad_list in ({}, "bad", 123):
            with self.subTest(bad_list=bad_list):
                client, _ = self.client(envelope(bad_list))
                with self.assertRaises(AitaError) as ctx:
                    client.search_all_courses()
                self.assertIn("AITA 全校搜索响应结构无效", str(ctx.exception))

        for response in ((403, b"Auth Forbidden"), envelope(None, code=5003, msg="expired")):
            client, _ = self.client(response)
            with self.assertRaises(AitaAuthError):
                client.search_all_courses()

    def test_pagination_stops_on_short_page_and_ignores_total(self):
        full_page = [lesson(course_id=i % 20, sub_id=i) for i in range(1000)]
        # total 故意给 5（本页退化的 total），仍应继续拉第二页
        client, session = self.client(envelope(full_page, total=5), envelope([]))
        rows = client.search_all_courses(page_size=1000)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual([c[1]["params"]["page"] for c in session.calls], [1, 2])
        self.assertEqual(len(rows), 20)
        self.assertTrue(all(r["sub_count"] == 50 for r in rows))

    def test_pagination_caps_at_ten_pages(self):
        full_page = [lesson(course_id=i, sub_id=i) for i in range(1000)]
        client, session = self.client(*[envelope(full_page, total=99999) for _ in range(10)])
        rows = client.search_all_courses(page_size=2000)
        self.assertEqual(len(session.calls), 10)
        self.assertEqual(len(rows), 1000)

    def test_search_date_accepts_date_string_and_default_today(self):
        client, session = self.client(envelope([]), envelope([]), envelope([]), envelope([]))
        client.search_all_courses(search_date=date(2026, 6, 18))
        client.search_all_courses(search_date="2026-06-19")
        client.search_all_courses()
        client.search_all_courses(search_date=datetime(2026, 6, 20, 12, 30))
        days = [c[1]["params"]["search_time"] for c in session.calls]
        self.assertEqual(days, ["2026-06-18", "2026-06-19", date.today().isoformat(), "2026-06-20"])


if __name__ == "__main__":
    unittest.main()

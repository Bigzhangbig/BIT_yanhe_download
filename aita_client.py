"""Small AITA course client. The persistent identity is an isolated cookie jar."""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import date, datetime
from http.cookiejar import Cookie, LWPCookieJar, MozillaCookieJar
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests


ORIGIN = "https://aita.yanhekt.cn"
CAS_SERVICE = ("https://aita.yanhekt.cn/casapi/index.php?auType=cas"
               "&forward=https%3A%2F%2Faita.yanhekt.cn%2Fportal%2F"
               "&r=auth/login&tenant_code=21")
COURSES = "/vlabpassportapi/v1/account-profile/course"
DETAIL = "/courseapi/v3/multi-search/get-course-detail"
TERMS = "/courseapi/index.php/v2/course/get-term-years"
SUB_INFO = "/courseapi/v3/portal-home-setting/get-sub-info"
TRANSCRIPT = "/courseapi/v3/web-socket/search-trans-result"
SCHOOL_SEARCH = "/courseapi/v3/course-live-role/search-role-course-list"
INFOSIMPLE = "/userapi/v1/infosimple"
USER_INFO = "/userapi/v1/info"
# Media requests must look like the web player: the edge rejects unknown
# clients regardless of the play token, but needs no credentials.
PLAY_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
           " (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")
PLAY_REFERER = "https://aita.yanhekt.cn/livingroom"
JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
LEGACY = re.compile(r"^[0-9a-fA-F]{32}$")


class AitaError(Exception):
    """AITA request, protocol, or media availability failure."""


class AitaAuthError(AitaError):
    """AITA credentials missing, expired, or requiring human interaction."""


class AitaAuthInteractionRequired(AitaAuthError):
    """CAS requires an interactive challenge; the caller must stop."""


def _cookie(name: str, value: str) -> Cookie:
    return Cookie(0, name, value, None, False, ".yanhekt.cn", True, True,
                  "/", True, True, None, True, None, None, {}, False)


AITA_COOKIE_DOMAINS = frozenset({"aita.yanhekt.cn", ".aita.yanhekt.cn", ".yanhekt.cn"})


def aita_domain(value) -> bool:
    """True for cookie domains that can cover the AITA host (shared with auth_aita)."""
    return str(value or "").lower() in AITA_COOKIE_DOMAINS


def _aita_cookie_domain(cookie: Cookie) -> bool:
    return aita_domain(cookie.domain)


def _aita_cookie_for(cookie: Cookie, path: str) -> bool:
    if not _aita_cookie_domain(cookie) or cookie.is_expired():
        return False
    cookie_path = cookie.path or "/"
    return (path == cookie_path or
            path.startswith(cookie_path if cookie_path.endswith("/") else cookie_path + "/"))


def _aita_jar(cookies) -> requests.cookies.RequestsCookieJar:
    jar = requests.cookies.RequestsCookieJar()
    for cookie in cookies:
        if _aita_cookie_domain(cookie):
            jar.set_cookie(copy.copy(cookie))
    return jar


def load_cookie_jar(path: Path):
    """Read a Netscape or LWP cookie jar file, keeping session and expired cookies."""
    jar_type = MozillaCookieJar if path.read_bytes().startswith(b"# Netscape HTTP Cookie File") else LWPCookieJar
    jar = jar_type(str(path))
    jar.load(ignore_discard=True, ignore_expires=True)
    return jar


def _jwt(value: str) -> str | None:
    found = JWT.search(unquote(value))
    return found.group(0) if found else None


def _as_dict(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _text(value) -> str:
    return str(value).strip() if value is not None else ""


def _safe_number(value):
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def _person_name(value) -> str:
    if isinstance(value, list):
        return next((name for item in value if (name := _person_name(item))), "")
    if isinstance(value, dict):
        for key in ("name_zh", "Realname", "realname", "Name", "name", "lecturer_name"):
            name = _person_name(value.get(key))
            if name:
                return name
        return ""
    name = _text(value)
    return "" if name.isdigit() else name


def _started_at(value) -> str:
    if value is None or value == "":
        return ""
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        stamp = None
    if stamp is not None:
        try:
            return datetime.fromtimestamp(stamp, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
        except (OverflowError, OSError, ValueError):
            return ""
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return _text(value)
    if parsed.tzinfo:
        parsed = parsed.astimezone(ZoneInfo("Asia/Shanghai"))
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _course(item: dict) -> dict:
    teachers = item.get("Teachers") or item.get("teachers") or []
    if not isinstance(teachers, list):
        teachers = []
    names = []
    for teacher in teachers:
        name = _person_name(teacher)
        if name and name not in names:
            names.append(name)
    primary = _person_name(item.get("Teacher") or item.get("teacher"))
    if primary and primary not in names:
        names.insert(0, primary)
    term_name = _text(item.get("TermName") or item.get("term_name"))
    match = re.match(r"^(\d{4}-\d{4})-(\d+)$", term_name)
    return {"id": item.get("Id", item.get("id")),
            "name_zh": _text(item.get("Title") or item.get("title")),
            "professors": names,
            "school_year": match.group(1) if match else "",
            "semester": int(match.group(2)) if match else None,
            "term_id": _text(item.get("Term") or item.get("term")),
            "term_name": term_name}


def _flatten_role_items(raw) -> list[dict]:
    """把全校搜索 list（扁平课堂或节次分组）展平为课堂 dict 列表。"""
    if not isinstance(raw, list):
        return []
    items = []
    for entry in raw:
        if isinstance(entry, dict) and isinstance(entry.get("list"), list):
            items.extend(_flatten_role_items(entry["list"]))
        elif isinstance(entry, dict):
            items.append(entry)
    return items


def _role_course_name(item: dict) -> str:
    for key in ("course_title", "title", "course_name"):
        name = _text(item.get(key))
        if name:
            return name
    sub_title = _text(item.get("sub_title"))
    fallback = sub_title.split("第", 1)[0].strip()
    return fallback or "未命名课程"


def _role_term(item: dict) -> tuple[str, object]:
    term_name = _text(item.get("term_name"))
    match = re.match(r"^(\d{4}-\d{4})-(\d+)$", term_name)
    if match:
        return match.group(1), int(match.group(2))
    return "", _text(item.get("term")).strip("_")


def _role_started_at(item: dict) -> str:
    for key in ("course_begin", "class_begin", "start_at"):
        value = item.get(key)
        if value is not None and value != "":
            return _started_at(value)
    return ""


def _role_lesson_date(item: dict, started_at: str) -> str:
    match = re.match(r"\d{4}-\d{2}-\d{2}", started_at)
    if match:
        return match.group(0)
    match = re.search(r"\d{4}-\d{2}-\d{2}", _text(item.get("sub_title")))
    return match.group(0) if match else ""


def _aggregate_courses(items) -> list[dict]:
    """按 course_id 聚合课堂为课程粒度，并按课程名稳定排序。"""
    groups = {}
    for item in items or ():
        if not isinstance(item, dict):
            continue
        course_id = _text(item.get("course_id"))
        if course_id:
            groups.setdefault(course_id, []).append(item)

    courses = []
    for course_id, lessons in groups.items():
        origin = lessons[0]
        # 同课程各课堂的 title 偶发不一致（实测同课出现过不同名字），取出现次数最多的
        names = [_role_course_name(lesson) for lesson in lessons]
        course_name = max(set(names), key=names.count)
        professors = []
        dates = []
        samples = []
        for lesson in lessons:
            teacher = _text(lesson.get("lecturer_name"))
            if teacher and teacher not in professors:
                professors.append(teacher)
            started_at = _role_started_at(lesson)
            lesson_date = _role_lesson_date(lesson, started_at)
            if lesson_date:
                dates.append(lesson_date)
            if len(samples) < 5:
                samples.append({"sub_id": lesson.get("sub_id"),
                                "title": _text(lesson.get("sub_title") or lesson.get("title")),
                                "sub_status": lesson.get("sub_status"),
                                "started_at": started_at,
                                "location": _text(lesson.get("room_name"))})
        school_year, semester = _role_term(origin)
        courses.append({"id": course_id, "course_id": course_id,
                        "name_zh": course_name,
                        "professors": professors,
                        "school_year": school_year, "semester": semester,
                        "college_name": _text(origin.get("kkxy_name")),
                        "term_id": _text(origin.get("term")),
                        "term_name": _text(origin.get("term_name")),
                        "sub_count": len(lessons),
                        "earliest": min(dates) if dates else "",
                        "latest": max(dates) if dates else "",
                        "lessons_sample": samples,
                        "provider": "aita", "origin_item": origin})
    courses.sort(key=lambda row: row["name_zh"])
    return courses


def _walk_lessons(value):
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk_lessons(child)
    elif isinstance(value, list):
        for child in value:
            if isinstance(child, dict) and "id" in child:
                yield child
            else:
                yield from _walk_lessons(child)


def _url(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    value = raw.strip()
    if value.startswith("/"):
        return urljoin(ORIGIN, value)
    parts = urlsplit(value)
    return value if parts.scheme in ("http", "https") and parts.netloc else None


def _media_item(raw, *, duration=None, start_time=None):
    if isinstance(raw, str):
        url = _url(raw)
        return {"url": url, "duration": duration, "start_time": start_time} if url else None
    if isinstance(raw, dict):
        for key in ("preview_url", "url", "play_url", "mp4", "contents"):
            url = _url(raw.get(key))
            if url:
                return {"url": url,
                        "duration": raw.get("duration", duration),
                        "start_time": raw.get("start_time", start_time)}
    return None


def _entries(raw, *, duration=None, start_time=None):
    if isinstance(raw, list):
        for part in raw:
            yield from _entries(part, duration=duration, start_time=start_time)
    elif isinstance(raw, dict) and not any(k in raw for k in ("preview_url", "url", "play_url", "mp4", "contents")):
        for part in raw.values():
            yield from _entries(part, duration=duration, start_time=start_time)
    else:
        item = _media_item(raw, duration=duration, start_time=start_time)
        if item:
            yield item


def _start_key(item):
    """Sort by start_time; entries without one keep server order at the end."""
    value = _safe_number(item.get("start_time"))
    return (1, 0.0) if value is None else (0, value)


def sign_media_url(url: str, user_id, tenant_id, phone: str, timestamp: str) -> str:
    """Append the player's play-auth query (cmcPlayer bundle, module 1P4N).

    t = {uid}-{unix_seconds}-{md5(path + uid + tenant_id + reversed(phone) + seconds)}
    Verified byte-for-byte against a token captured from a real playback session.
    """
    path = urlsplit(url).path
    digest = hashlib.md5((path + str(user_id) + str(tenant_id)
                          + str(phone or "")[::-1] + timestamp).encode()).hexdigest()
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}t={user_id}-{timestamp}-{digest}"


def media_request_headers() -> dict:
    return {"User-Agent": PLAY_UA, "Referer": PLAY_REFERER}


def _phone_shaped(value) -> bool:
    """Accept only phone-like strings; flags such as verifyphone="0" must not sign."""
    text = str(value or "")
    return len(text) >= 7 and text.isdigit()


def _choose(items, *, prefer_mp4=True):
    # Dedup only fully identical entries (same url, start_time, duration): two
    # distinct segments sharing a URL must both survive — dropping one would
    # silently lose lesson content.
    unique, seen = [], set()
    for item in items:
        identity = (item["url"], _safe_number(item.get("start_time")),
                    _safe_number(item.get("duration")))
        if identity not in seen:
            seen.add(identity)
            unique.append(item)
    mp4 = [x for x in unique if urlsplit(x["url"]).path.lower().endswith(".mp4")]
    chosen = (mp4 or unique) if prefer_mp4 else unique
    chosen.sort(key=_start_key)  # list.sort is stable: ties stay in server order
    return chosen


class AitaClient:
    def __init__(self, cookie_file=None, session=None):
        self.cookie_file = Path(cookie_file or os.environ.get("AITA_COOKIE_FILE") or "aita-cookies.lwp").expanduser()
        self.session = session if session is not None else requests.Session()
        if session is None:
            self.session.trust_env = False
        if not hasattr(self.session, "cookies"):
            raise TypeError("session must expose a cookie jar")
        self._play_identity = None
        self._load_cookies()

    def _load_cookies(self):
        if not self.cookie_file.exists():
            return
        try:
            jar = load_cookie_jar(self.cookie_file)
        except (OSError, ValueError):
            raise AitaAuthError("AITA cookie 文件格式不可读取") from None
        for cookie in jar:
            if _aita_cookie_domain(cookie):
                self.session.cookies.set_cookie(cookie)

    def _save_cookies(self, cookies=None):
        self.cookie_file.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".aita-cookie-", dir=self.cookie_file.parent)
        try:
            try:
                fchmod = getattr(os, "fchmod", None)
                if callable(fchmod):
                    fchmod(fd, 0o600)
                else:
                    os.chmod(temporary, 0o600)
            finally:
                os.close(fd)
            jar = LWPCookieJar(temporary)
            for cookie in _aita_jar(self.session.cookies if cookies is None else cookies):
                jar.set_cookie(cookie)
            jar.save(ignore_discard=True, ignore_expires=True)
            os.replace(temporary, self.cookie_file)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _install_cookies(self, cookies):
        """Publish the verified candidate on disk first, then swap in-memory jar."""
        candidate = _aita_jar(cookies)
        self._save_cookies(candidate)
        self.session.cookies = candidate

    def _candidate(self):
        candidate = copy.copy(self)
        candidate.session = copy.copy(self.session)
        candidate.session.cookies = requests.cookies.RequestsCookieJar()
        return candidate

    def has_auth(self) -> bool:
        return any(cookie.name == "_token" and bool(cookie.value) and _aita_cookie_for(cookie, COURSES)
                   for cookie in self.session.cookies)

    def set_auth(self, value: str) -> None:
        text = value.strip() if isinstance(value, str) else ""
        if not text or LEGACY.fullmatch(text):
            raise AitaAuthError("需要 AITA cookie 或内嵌 JWT，旧站 32 位 token 不适用")
        if text.lower().startswith("cookie:"):
            text = text[7:].strip()
        if (
            "_token=" in text
            or ";" in text
        ):
            pairs = [piece.strip().split("=", 1) for piece in text.split(";") if "=" in piece]
            cookies = {name.strip(): raw.strip() for name, raw in pairs if name.strip()}
            if not cookies.get("_token"):
                raise AitaAuthError("cookie 中缺少 _token")
        else:
            if text.startswith("Bearer "):
                text = text[7:].strip()
            cookies = {"_token": text}
        if LEGACY.fullmatch(cookies["_token"]):
            raise AitaAuthError("旧站 32 位 token 不适用于 AITA")
        candidate = self._candidate()
        for name, raw in cookies.items():
            if "\r" in name + raw or "\n" in name + raw:
                raise AitaAuthError("cookie 格式无效")
            candidate.session.cookies.set_cookie(_cookie(name, raw))
        candidate.get_my_courses(page=1, page_size=1)
        self._install_cookies(candidate.session.cookies)

    def _request(self, path: str, params=None):
        if not path.startswith("/") or path.startswith("//"):
            raise AitaError("AITA API 路径无效")
        token = next((derived for cookie in self.session.cookies
                      if cookie.name == "_token" and _aita_cookie_for(cookie, path)
                      if (derived := _jwt(cookie.value))), None)
        # None removes any inherited Session Authorization during requests' header merge.
        headers = {"Authorization": "Bearer " + token if token else None}
        try:
            response = self.session.get(ORIGIN + path, params=params, timeout=20, headers=headers,
                                        allow_redirects=False)
        except requests.RequestException:
            raise AitaError("AITA API 网络请求失败") from None
        if response.status_code in (301, 302, 303, 307, 308, 401, 403):
            raise AitaAuthError("AITA 会话失效或无权访问")
        if response.status_code != 200:
            raise AitaError(f"AITA API HTTP {response.status_code}")
        try:
            data = response.json()
        except (ValueError, requests.RequestException):
            raise AitaError("AITA API 返回非 JSON 数据") from None
        if not isinstance(data, dict):
            raise AitaError("AITA API 响应结构无效")
        code = data.get("code")
        inner = data.get("result") if isinstance(data.get("result"), dict) else {}
        if str(code) in {"5003", "401", "403", "99998"} or str(inner.get("code")) in {"5003", "401", "403", "99998"}:
            raise AitaAuthError("AITA 会话失效")
        return data

    def _course_page(self, page, page_size):
        data = self._request(COURSES, {"nowpage": page, "per-page": page_size})
        if str(data.get("code")) != "1000":
            raise AitaError("AITA 我的课程响应失败")
        result = _as_dict(_as_dict(data.get("params")).get("result"))
        rows = result.get("data")
        if not isinstance(rows, list):
            raise AitaError("AITA 我的课程分页结构无效")
        return [_course(item) for item in rows if isinstance(item, dict)], result

    def get_my_courses(self, page=1, page_size=16) -> list[dict]:
        return self._course_page(page, page_size)[0]

    def search_courses(self, keyword='', page=1, page_size=16, semesters=None) -> list[dict]:
        """Search *my enrolled courses* by collecting its pages, then filtering locally."""
        needle = str(keyword).strip().casefold()
        wanted = {str(x).strip("_") for x in semesters or ()}
        all_rows = []
        source_page = 1
        while True:
            rows, meta = self._course_page(source_page, 100)
            all_rows.extend(rows)
            total = _safe_number(meta.get("total"))
            if not rows or (total is not None and len(all_rows) >= total):
                break
            if total is None and len(rows) < 100:
                break
            source_page += 1
            if source_page > 1000:
                raise AitaError("AITA 我的课程分页超出安全上限")
        filtered = [row for row in all_rows if
                    (not needle or needle in row["name_zh"].casefold() or
                     any(needle in name.casefold() for name in row["professors"])) and
                    (not wanted or row["term_id"].strip("_") in wanted or row["term_name"] in wanted)]
        offset = (page - 1) * page_size
        return filtered[offset:offset + page_size]

    def search_all_courses(self, keyword='', search_date=None, ready_only=False,
                           student_type=None, page=1, page_size=16) -> list[dict]:
        """搜索全校课程（不限本人选课）。

        - search_date: 'YYYY-MM-DD' 或 datetime.date；None 表示今天
        - ready_only: True 时只保留 sub_status=6（有回放）的课堂来源课程
        - student_type: None 不过滤；1 本科；2 研究生
        - 服务端一次请求 per_page=1000（total 会退化为本页条数不可信，
          按“本页 < per_page”终止翻页，上限 10 页防御）
        - 课堂按 course_id 聚合为课程粒度返回，按课程名稳定排序后在本地
          按 page/page_size 切片（page_size 为 0 时返回全部，不分页）；
          字段兼容 TUI _format_course
        """
        if search_date is None:
            search_day = date.today().isoformat()
        elif isinstance(search_date, date):
            search_day = search_date.isoformat()[:10]
        else:
            search_day = _text(search_date) or date.today().isoformat()

        per_page = 1000
        base_params = {
            "tenant": 21,
            "search_time": search_day,
            "per_page": per_page,
        }
        # 只在需要时传 sub_live_status：缺省即全集（调研 §17.2 实测不传 = 不过滤），
        # 显式 IN 列表反而可能漏掉未知状态码；IN 列表只用纯数字，watchable 别名
        # 混入列表会被服务端静默丢弃。
        if ready_only:
            base_params["sub_live_status"] = "6"
        keyword_text = _text(keyword)
        if keyword_text:
            base_params["like_title"] = keyword_text
        if student_type is not None:
            base_params["course_student_type"] = student_type

        items = []
        for source_page in range(1, 11):
            data = self._request(SCHOOL_SEARCH, dict(base_params, page=source_page))
            if str(data.get("code")) != "0":
                msg = _text(data.get("msg"))
                raise AitaError(f"AITA 全校搜索失败：{msg}" if msg else "AITA 全校搜索失败")
            raw = data.get("list")
            if raw is None:
                raw = []
            if not isinstance(raw, list):
                raise AitaError("AITA 全校搜索响应结构无效")
            items.extend(_flatten_role_items(raw))
            if len(raw) < per_page:
                break

        if ready_only:
            items = [item for item in items if _safe_number(item.get("sub_status")) == 6]
        courses = _aggregate_courses(items)
        if not page_size:
            return courses
        offset = (page - 1) * page_size
        return courses[offset:offset + page_size]

    def get_semesters(self) -> list[dict]:
        data = self._request(TERMS, {"tenant": 21})
        if data.get("success") is not True:
            raise AitaError("AITA 学期响应失败")
        entries = _as_dict(data.get("result")).get("data")

        def walk(value):
            if isinstance(value, dict):
                if value.get("id") is not None and "term_name" in value:
                    yield {"id": _text(value["id"]), "name": _text(value["term_name"])}
                else:
                    for child in value.values():
                        yield from walk(child)
            elif isinstance(value, list):
                for child in value:
                    yield from walk(child)

        return list(walk(entries))

    def get_course_info(self, courseID) -> tuple[list[dict], str, str]:
        data = self._request(DETAIL, {"course_id": courseID})
        if str(data.get("code")) != "0":
            raise AitaError("AITA 课程详情响应失败")
        info = data.get("data")
        if not isinstance(info, dict):
            raise AitaError("AITA 课程详情结构无效")
        lessons = []
        for entry in _walk_lessons(info.get("sub_list") or {}):
            teacher = _text(entry.get("lecturer_name") or entry.get("teacher_name"))
            status = entry.get("sub_status")
            labels = {"2": "未开始", "5": "无回放", "6": "有回放"}
            lessons.append({"provider": "aita", "course_id": courseID, "id": entry["id"],
                            "title": _text(entry.get("sub_title") or entry.get("title")),
                            "started_at": _started_at(entry.get("class_begin") if entry.get("class_begin") is not None
                                                      else entry.get("start_at")),
                            "location": _text(entry.get("room_name")), "sub_status": status,
                            "status_label": _text(entry.get("status_label")) or labels.get(str(status), "状态未知"),
                            "lecturer_name": teacher})
        name = _text(info.get("Title") or info.get("title") or info.get("course_title"))
        primary = _person_name(info.get("Teachers") or info.get("teachers") or
                               info.get("Teacher") or info.get("teacher") or info.get("lecturer_name"))
        return lessons, name, primary or "未知教师"

    def _resolve_lesson_media(self, course_id, sub_id):
        """Parse lesson media into (primary, fallbacks).

        primary keeps the MP4-first contract. fallbacks[track] lists same-track HLS
        sources the download layer can retry when a preferred direct MP4/AAC source
        is unavailable (e.g. a cleaned-up frim_files MP4 returns 404 while the HLS
        locator still plays). The client never probes media itself.
        """
        data = self._request(SUB_INFO, {"course_id": course_id, "sub_id": sub_id})
        if str(data.get("code")) != "0":
            raise AitaError("AITA 课次媒体响应失败")
        info = data.get("data")
        if not isinstance(info, dict):
            raise AitaError("AITA 课次媒体结构无效")
        content = _as_dict(info.get("content")) or _as_dict(info.get("sub_content"))
        duration = info.get("duration")
        full_lesson = {track: [] for track in ("main", "vga", "student", "audio")}
        segment_media = {track: [] for track in full_lesson}
        playback = _as_dict(content.get("playback"))
        full_lesson["main"].extend(_entries(playback, duration=duration))
        full_lesson["main"].extend(_entries(_as_dict(content.get("save_playback")).get("contents"), duration=duration))
        track_for_type = {2: "vga", 3: "main", 4: "student"}
        videos = info.get("video_list") or []
        for entry in (videos.values() if isinstance(videos, dict) else videos):
            if not isinstance(entry, dict):
                continue
            try:
                track = track_for_type.get(int(entry.get("type")))
            except (TypeError, ValueError):
                track = None
            if track:
                full_lesson[track].extend(_entries(entry.get("preview_url") or entry.get("url"),
                                                   duration=entry.get("duration", duration),
                                                   start_time=entry.get("start_time")))
        fields = {"main": "teacher_list", "vga": "ppt_list", "student": "student_list"}
        segment_data = info.get("segment_video_list") or []
        segment_rows = list(segment_data.values() if isinstance(segment_data, dict) else segment_data)
        for segment in segment_rows:
            if not isinstance(segment, dict):
                continue
            for track, field in fields.items():
                candidates = list(_entries(segment.get(field), duration=segment.get("duration", duration),
                                           start_time=segment.get("start_time")))
                segment_media[track].extend(_choose(candidates))
        full_lesson["audio"].extend(_entries(info.get("audio_list") or [], duration=None))
        output = {}
        fallbacks = {}
        for track in full_lesson:
            complete = _choose(full_lesson[track])
            parts = _choose(segment_media[track], prefer_mp4=False)
            if len(segment_rows) == 1 and complete and \
                    urlsplit(complete[0]["url"]).path.lower().endswith(".mp4"):
                # A single segment can describe the same full lesson as video_list.
                # The segment's own MP4 is authoritative about content and timing;
                # the whole-course MP4 only substitutes when the segment offers
                # just an HLS locator.
                segment_mp4 = [x for x in parts if urlsplit(x["url"]).path.lower().endswith(".mp4")]
                output[track] = segment_mp4 or complete
            else:
                output[track] = parts or complete
            # 直链 MP4/AAC 可能已被源站清理（frim_files 返回 404），而同机位 HLS 仍在。
            # 保留同机位 HLS 作备用源（按 URL 去重，避免把整课 HLS 误当多段），供下载层
            # 在直链探活失败时回退；不改变首选 MP4 的既有契约。
            chosen = output[track]
            chosen_urls = {x["url"] for x in chosen}
            primary_is_hls = bool(chosen) and all(
                urlsplit(x["url"]).path.lower().endswith(".m3u8") for x in chosen)
            hls_alts = _choose(
                [x for x in (full_lesson[track] + segment_media[track])
                 if urlsplit(x["url"]).path.lower().endswith(".m3u8") and x["url"] not in chosen_urls],
                prefer_mp4=False)
            unique_hls, seen = [], set()
            for item in hls_alts:
                if item["url"] not in seen:
                    seen.add(item["url"])
                    unique_hls.append(item)
            fallbacks[track] = unique_hls if (chosen and not primary_is_hls and unique_hls) else []
        if not any(output.values()) and not any(fallbacks.values()):
            raise AitaError("该 AITA 课次没有可下载媒体")
        return output, fallbacks

    def get_lesson_media(self, course_id, sub_id) -> dict[str, list[dict]]:
        return self._resolve_lesson_media(course_id, sub_id)[0]

    def get_lesson_media_with_fallbacks(self, course_id, sub_id):
        """Return (primary, fallbacks); fallbacks[track] are same-track HLS sources
        to retry when the preferred direct MP4/AAC source is unavailable."""
        return self._resolve_lesson_media(course_id, sub_id)

    def get_lesson_transcript(self, sub_id) -> list[dict]:
        """ASR transcript segments [{begin, end, text}] in seconds from lesson start.

        Source: /courseapi/v3/web-socket/search-trans-result (session required).
        Returns [] when the transcript has not been published yet (code 10002):
        transcripts and replays are independent async pipelines, so absence is
        a "not ready" state, not a protocol error.
        """
        data = self._request(TRANSCRIPT, {"sub_id": sub_id, "format": "json"})
        code = str(data.get("code"))
        if code == "10002":
            return []
        if code != "0":
            raise AitaError(f"AITA 转录响应失败（code {code}）")
        rows = data.get("list")
        segments = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            for entry in row.get("all_content") or []:
                if not isinstance(entry, dict):
                    continue
                segments.append({"begin": _safe_number(entry.get("BeginSec")),
                                 "end": _safe_number(entry.get("EndSec")),
                                 "text": _text(entry.get("Text"))})
        return segments

    def signed_media(self, url: str) -> tuple[str, dict]:
        """Return (play-authenticated URL, required request headers) for one media URL.

        The play token signs the URL path with the account identity and is
        minted at request time, like the web player. The edge additionally
        requires a browser-like User-Agent and a same-site Referer, but no
        cookies (2026-10-06 cross-verification: sending session cookies with a
        plain-requests client turns a valid token into 403).

        Identity resolution: /userapi/v1/infosimple first; some session shapes
        get `data: null` there (params missing), so fall back to
        /userapi/v1/info which has proven to carry id/tenant_id/phone. Only a
        phone-shaped string (>=7 digits) is accepted — `verifyphone` is a
        "0"/"1" flag, never a phone, and must not leak into the digest.
        """
        if self._play_identity is None:
            chosen = None
            for endpoint in (INFOSIMPLE, USER_INFO):
                try:
                    data = self._request(endpoint)
                except AitaError:
                    continue
                params = data.get("params") if isinstance(data.get("params"), dict) else {}
                if str(params.get("id") or "") and _phone_shaped(params.get("phone")):
                    chosen = params
                    break
            if chosen is None:
                raise AitaAuthError("AITA 账号身份读取失败（infosimple 与 user/info "
                                    "均未给出可用身份），无法签署播放地址")
            self._play_identity = (str(chosen.get("id") or ""),
                                   str(chosen.get("tenant_id") or ""),
                                   str(chosen.get("phone") or ""))
        user_id, tenant_id, phone = self._play_identity
        signed = sign_media_url(url, user_id, tenant_id, phone, str(int(time.time())))
        return signed, media_request_headers()

    def ensure_auth(self, courseID=None) -> bool:
        # courseID is accepted and ignored: AITA auth is account-wide. Keeping the
        # parameter makes yanhe and AITA providers share one call shape.
        if self.has_auth():
            try:
                self.get_my_courses(page=1, page_size=1)
                return True
            except AitaAuthError:
                pass
        self.login()
        self.get_my_courses(page=1, page_size=1)
        return True

    def login(self, username=None, password=None) -> None:
        env_pair = ((os.environ.get("STUDENT_ID"), os.environ.get("PASSWORD"))
                    if os.environ.get("STUDENT_ID") and os.environ.get("PASSWORD")
                    else (os.environ.get("BIT_USERNAME"), os.environ.get("BIT_PASSWORD")))
        username = username or env_pair[0]
        password = password or env_pair[1]
        if not username or not password:
            raise AitaAuthError("缺少 BIT 账号密码；可运行 auth_aita.py 使用浏览器登录")
        extra = os.environ.get("AITA_BIT_LOGIN_PATH")
        if extra and extra not in sys.path:
            sys.path.insert(0, extra)
        try:
            bit_login = importlib.import_module("bit_login")
        except ImportError as exc:
            missing = getattr(exc, "name", None) or "bit_login"
            raise AitaAuthError(f"BIT-Login v4 依赖不可导入：{missing}") from None
        version = _text(getattr(bit_login, "__version__", ""))
        if not version.startswith("4.") or not isinstance(getattr(bit_login, "login", None), type):
            raise AitaAuthError("需要 BIT-Login v4 CAS 表单客户端")
        login_session = requests.Session()
        login_session.trust_env = False
        try:
            warm = login_session.get(CAS_SERVICE, timeout=20)
            if warm.status_code >= 400:
                raise AitaAuthError(f"AITA CAS 预热失败：HTTP {warm.status_code}")

            def interaction(*_args, **_kwargs):
                raise AitaAuthInteractionRequired("CAS 要求人工验证码或短信验证；请运行 auth_aita.py")

            client = bit_login.login(session=login_session, captcha_solver=interaction,
                                     sms_code_callback=interaction)
            try:
                result = client.login(username, password, callback_url=CAS_SERVICE)
            except Exception as exc:
                cause = exc
                while cause is not None:
                    if isinstance(cause, AitaAuthInteractionRequired):
                        raise AitaAuthInteractionRequired("CAS 要求人工验证；请运行 auth_aita.py") from None
                    cause = cause.__cause__
                raise AitaAuthError("BIT CAS 登录失败；请核对账号或改用 auth_aita.py") from None
            callback = result.get("callback") if isinstance(result, dict) else None
            if callback:
                target = urlsplit(callback)
                if target.scheme != "https" or target.hostname != "aita.yanhekt.cn":
                    raise AitaAuthError("CAS 回调地址不属于 AITA")
                landed = login_session.get(callback, timeout=20)
                if landed.status_code >= 400:
                    raise AitaAuthError(f"AITA CAS 回调失败：HTTP {landed.status_code}")
            candidate = copy.copy(self)
            candidate.session = login_session
            login_session.cookies = _aita_jar(login_session.cookies)
            if not candidate.has_auth():
                raise AitaAuthError("CAS 回调后没有 AITA 会话 cookie")
            candidate.get_my_courses(page=1, page_size=1)
            self._install_cookies(login_session.cookies)
        except requests.RequestException:
            raise AitaAuthError("BIT CAS 网络请求失败") from None
        finally:
            login_session.close()

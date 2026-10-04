"""Entry point selection and shared vocabulary for the two independent Yanhe systems."""
from urllib.parse import parse_qs, urlparse

import utils


YANHE = "yanhe"
AITA = "aita"
PLATFORMS = (YANHE, AITA)

# 轨道名单是 CLI --tracks / TUI 选轨 / WebUI tracks 参数的唯一来源；
# transcript 是 AITA 平台转录（srt/txt/json），旧站会忽略它。
TRACK_NAMES = ("main", "vga", "student", "bluetooth", "main_audio", "vga_audio", "transcript")


def parse_tracks(value):
    """Parse a comma-separated track list into the shared want_* dict."""
    chosen = {part.strip() for part in str(value).split(",") if part.strip()}
    unknown = chosen - set(TRACK_NAMES)
    if not chosen or unknown:
        raise ValueError(f"请选择轨道：{', '.join(TRACK_NAMES)}")
    return {f"want_{name}": name in chosen for name in TRACK_NAMES}


def filter_lessons(lessons, sub_id):
    """Keep only the requested lesson when a sub_id is given (identity is str(id))."""
    if not sub_id:
        return lessons
    return [lesson for lesson in lessons if str(lesson.get("id")) == str(sub_id)]


def provider_for(platform=YANHE, client=None):
    # yanhe 有意直接返回 utils 模块：两个 provider 的公开方法名一致
    # （ensure_auth 均接受 courseID=None），调用方无需区分。
    if platform == YANHE:
        return utils
    if platform == AITA:
        if client is not None:
            return client
        from aita_client import AitaClient
        return AitaClient()
    raise ValueError("平台必须为 yanhe 或 aita")


def parse_course_reference(value, platform=YANHE):
    """Return course and optional lesson ID; reject URLs for the other platform."""
    value = str(value or "").strip()
    if platform not in PLATFORMS:
        raise ValueError("平台必须为 yanhe 或 aita")
    if not value:
        raise ValueError("请输入课程编号或课程链接")
    if "://" not in value:
        return value, None
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    hosts = {"yanhekt.cn": YANHE, "www.yanhekt.cn": YANHE,
             "aita.yanhekt.cn": AITA}
    url_platform = hosts.get(host)
    if url_platform is None:
        raise ValueError("不支持此课程链接域名")
    if platform != url_platform:
        raise ValueError("课程链接与显式选择的平台不匹配")
    query = parse_qs(parsed.query)
    parts = [p for p in parsed.path.split("/") if p]
    course_id = (query.get("course_id") or query.get("courseId") or [None])[0]
    sub_id = (query.get("sub_id") or query.get("subId") or [None])[0]
    if not course_id:
        for marker in ("course", "courses"):
            if marker in parts and parts.index(marker) + 1 < len(parts):
                course_id = parts[parts.index(marker) + 1]
                break
    if not sub_id:
        for marker in ("sub", "lesson", "session"):
            if marker in parts and parts.index(marker) + 1 < len(parts):
                sub_id = parts[parts.index(marker) + 1]
                break
    if not course_id:
        raise ValueError("课程链接缺少 course_id")
    return str(course_id), str(sub_id) if sub_id else None

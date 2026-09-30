"""Entry point selection for the two independent Yanhe systems."""
from urllib.parse import parse_qs, urlparse

import utils


PLATFORMS = ("yanhe", "aita")


def provider_for(platform="yanhe", client=None):
    if platform == "yanhe":
        return utils
    if platform == "aita":
        if client is not None:
            return client
        from aita_client import AitaClient
        return AitaClient()
    raise ValueError("平台必须为 yanhe 或 aita")


def parse_course_reference(value, platform="yanhe"):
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
    hosts = {"yanhekt.cn": "yanhe", "www.yanhekt.cn": "yanhe",
             "aita.yanhekt.cn": "aita"}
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

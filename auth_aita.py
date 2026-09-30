"""Human AITA login and verified cookie import. No secrets are printed."""

from __future__ import annotations

import argparse
import json
import tempfile
import time
from http.cookiejar import LWPCookieJar, MozillaCookieJar
from pathlib import Path

import requests

from aita_client import AitaAuthError, AitaClient


LOGIN_URL = "https://aita.yanhekt.cn/yjlogin"


def _browser_cookies(path: Path):
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, ValueError):
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("cookies"), list):
        return _cookie_records(payload["cookies"])
    jar_type = MozillaCookieJar if path.read_bytes().startswith(b"# Netscape HTTP Cookie File") else LWPCookieJar
    jar = jar_type(str(path))
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except (OSError, ValueError):
        raise AitaAuthError("导入文件不是可读取的浏览器状态或 cookie jar") from None
    return jar


def _aita_domain(value: str) -> bool:
    domain = str(value).lower()
    return domain in {".yanhekt.cn", "aita.yanhekt.cn", ".aita.yanhekt.cn"}


def _expires(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise AitaAuthError("浏览器 cookie 到期值无效") from None
    return None if number < 0 else number


def _cookie_records(records):
    jar = requests.cookies.RequestsCookieJar()
    for item in records:
        if not isinstance(item, dict):
            continue
        name, value, domain = item.get("name"), item.get("value"), item.get("domain", "")
        if not name or not isinstance(value, str) or not _aita_domain(domain):
            continue
        jar.set_cookie(requests.cookies.create_cookie(
            name=name, value=value, domain=domain.lower(), path=item.get("path") or "/",
            secure=bool(item.get("secure", True)), expires=_expires(item.get("expires"))))
    return jar


def _verify_and_install(supplied, *, client=None, session=None) -> int:
    with tempfile.TemporaryDirectory(prefix="aita-import-") as tmp:
        candidate = AitaClient(cookie_file=Path(tmp) / "candidate.lwp",
                               session=session if session is not None else requests.Session())
        if session is None:
            candidate.session.trust_env = False
        for cookie in supplied:
            if _aita_domain(cookie.domain):
                candidate.session.cookies.set_cookie(cookie)
        if not candidate.has_auth():
            raise AitaAuthError("导入文件中没有有效的 AITA _token")
        rows = candidate.get_my_courses(page=1, page_size=1)
        destination = client if client is not None else AitaClient()
        destination._install_cookies(candidate.session.cookies)
        return len(rows)


def import_cookies(source, *, client=None, session=None) -> int:
    """Validate a candidate before replacing the destination jar; return course count."""
    source = Path(source).expanduser()
    try:
        supplied = _browser_cookies(source)
    except OSError:
        raise AitaAuthError("找不到可读取的 cookie 导入文件") from None
    return _verify_and_install(supplied, client=client, session=session)


def _playwright():
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        raise AitaAuthError("需要本项目 dev 依赖 patchright 才能使用浏览器登录") from None
    return sync_playwright()


def browser_login(*, client=None, profile=None, timeout=300, session=None):
    """Read live browser-context cookies while the person completes login."""
    profile_path = Path(profile or Path.home() / ".config" / "BIT_yanhe_download" / "aita-patchright-profile")
    profile_path.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = client if client is not None else AitaClient()
    with _playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(user_data_dir=str(profile_path), headless=False)
        try:
            context.new_page().goto(LOGIN_URL)
            print("请在浏览器完成 AITA 登录；正在等待会话验证。")
            deadline = time.monotonic() + timeout
            observed = None
            attempts = 0
            while time.monotonic() < deadline:
                records = context.cookies()
                token_state = next((item.get("value") for item in records
                                    if item.get("name") == "_token" and _aita_domain(item.get("domain", ""))), None)
                if token_state and (token_state != observed or attempts < 3):
                    attempts = attempts + 1 if token_state == observed else 1
                    observed = token_state
                    try:
                        return _verify_and_install(_cookie_records(records), client=destination, session=session)
                    except AitaAuthError:
                        pass
                time.sleep(2)
            raise AitaAuthError("浏览器登录未在期限内生成可验证的 AITA 会话")
        finally:
            context.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="AITA 浏览器登录、cookie 导入与检查")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--import-cookies", metavar="PATH", help="导入 LWP/Netscape jar 或 Patchright storage state")
    action.add_argument("--check", action="store_true", help="仅验证当前 AITA cookie")
    action.add_argument("--browser-login", action="store_true", help="打开浏览器供本人登录（默认）")
    parser.add_argument("--cookie-file", default=None)
    parser.add_argument("--profile", default=None)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args(argv)
    try:
        client = AitaClient(cookie_file=args.cookie_file)
        if args.import_cookies:
            count = import_cookies(args.import_cookies, client=client)
        elif args.check:
            count = len(client.get_my_courses(page=1, page_size=1))
        else:
            count = browser_login(client=client, profile=args.profile, timeout=args.timeout)
        print(f"AITA 会话已验证；首页返回 {count} 门课程。")
        return 0
    except AitaAuthError as exc:
        print(f"AITA 鉴权失败：{exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

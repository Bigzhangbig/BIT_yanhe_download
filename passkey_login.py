"""
使用项目专用的通行密钥 (bit-virtual-passkey.json) 通过纯 Python HTTP + PyCryptodome
完成北理工统一身份认证 (sso.bit.edu.cn) 真实 WebAuthn 登录，并在认证成功后
自动递增并原子写回 bit-virtual-passkey.json 中的 signCount 计数器。

独立运行:
    uv run python passkey_login.py
    uv run python passkey_login.py --passkey-file bit-virtual-passkey.json --auth-file auth.txt
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import struct
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

import requests
from Crypto.Cipher import AES, PKCS1_v1_5
from Crypto.Hash import SHA256
from Crypto.PublicKey import ECC, RSA
from Crypto.Signature import DSS
from Crypto.Util.Padding import pad, unpad

import utils


SSO_ORIGIN = "https://sso.bit.edu.cn"
SSO_CAS_BASE = f"{SSO_ORIGIN}/cas/"
SERVICE_URL = "https://cbiz.yanhekt.cn/v1/cas/callback"
SSO_LOGIN_URL = f"{SSO_ORIGIN}/cas/login?service={quote(SERVICE_URL, safe='')}"
SSO_LOGIN_POST_URL = f"{SSO_ORIGIN}/cas/login"
WEBAUTHN_AUTHENTICATE_URL = f"{SSO_ORIGIN}/cas/webauthn/authenticate"

DEFAULT_PASSKEY_FILE = Path(__file__).parent / "bit-virtual-passkey.json"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 来自 https://sso.bit.edu.cn/gate/public/webauthJs/webauthn.js?v=2.0.1
RSA_PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAjVr1zKwohU3xA0afprWLSQvIymaSH/V27MedFc+CecXSnORIFMAp4uEIb4taDq/2X4eMeTI66Mu/rB5GKSFDbExF2Gu4NaO/CNDpf1gHMScUrIFCh4CDqzBnx17kclvezLkIK0T8FVa4cRsINvzjbnA6jUSMaf6Fm1n9wTAtW6QYBjssGOEtCj+c38PTBdFMmJbXp3brt1tEBesz6lb3Fjp76FGvDZ08xtYG8fxYPuiMwKU04eS+mcX/BunwgpU3zwekHYB+PWRIvq0lBry9Wms25sJE5T/RAv5fEuMLbBkfcZK3+7ivSZthTmPpr2Ap/ji70ZZ6u2jvR5VJq+LJHQIDAQAB
-----END PUBLIC KEY-----"""

REQUIRED_CREDENTIAL_FIELDS = ("credentialId", "rpId", "privateKey")
TOKEN_RE = re.compile(r"[?&]token=([0-9a-fA-F]{32})")
HEX32_RE = re.compile(r"\b([0-9a-fA-F]{32})\b")
EXPECTED_MIN_SIGN_COUNT_RE = re.compile(r"Expected minimum:\s*(\d+)", re.IGNORECASE)


def parse_expected_min_sign_count(resp_text: str) -> int | None:
    """从 WebAuthn finish 报错中解析服务端要求的最小 signCount。"""
    candidates: list[str] = []
    try:
        parsed = json.loads(resp_text)
        if isinstance(parsed, dict):
            msgs = parsed.get("messages")
            if isinstance(msgs, list):
                candidates.extend(str(m) for m in msgs)
            msg = parsed.get("message")
            if isinstance(msg, str):
                candidates.append(msg)
    except (json.JSONDecodeError, TypeError):
        pass
    candidates.append(resp_text or "")

    for text in candidates:
        m = EXPECTED_MIN_SIGN_COUNT_RE.search(text)
        if m:
            val = int(m.group(1))
            if 1 <= val <= 0xFFFFFFFF:
                return val
            return None
    return None


def resolve_passkey_path(passkey_file: str | Path | None = None) -> Path:
    """解析通行密钥文件路径: 显式参数 > 环境变量 BIT_PASSKEY_FILE > 默认 bit-virtual-passkey.json。

    若当前位于 .worktrees/<name> 且工作树内没有该文件，自动回退到主仓根目录的
    bit-virtual-passkey.json，确保主仓与工作树共用同一份凭据与 signCount。
    """
    if passkey_file:
        return Path(passkey_file).expanduser()
    env_path = os.environ.get("BIT_PASSKEY_FILE")
    if env_path:
        return Path(env_path).expanduser()
    if not DEFAULT_PASSKEY_FILE.is_file() and DEFAULT_PASSKEY_FILE.parent.parent.name == ".worktrees":
        main_repo_candidate = DEFAULT_PASSKEY_FILE.parent.parent.parent / DEFAULT_PASSKEY_FILE.name
        if main_repo_candidate.is_file():
            return main_repo_candidate
    return DEFAULT_PASSKEY_FILE


def load_passkey_data(path: str | Path) -> dict[str, Any]:
    """读取并校验通行密钥 JSON 文件。"""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"未找到通行密钥文件: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"通行密钥文件 JSON 解析失败 ({p}): {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"通行密钥文件根节点必须为 JSON 对象: {p}")
    creds = data.get("credentials")
    if not isinstance(creds, list) or not creds:
        raise ValueError(f"通行密钥文件缺少非空 credentials 列表: {p}")
    for idx, cred in enumerate(creds):
        if not isinstance(cred, dict):
            raise ValueError(f"credentials[{idx}] 必须为对象")
        missing = [k for k in REQUIRED_CREDENTIAL_FIELDS if not cred.get(k)]
        if missing:
            raise ValueError(f"credentials[{idx}] 缺少必需字段: {', '.join(missing)}")
    return data


def b64_to_bytes(value: str) -> bytes:
    """将标准 Base64 字符串解码为字节。"""
    return base64.b64decode(value.strip())


def b64url_encode(raw: bytes) -> str:
    """将字节编码为无 padding 的 Base64URL 字符串。"""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(value: str) -> bytes:
    """将无 padding 的 Base64URL 字符串解码为字节。"""
    s = value.strip()
    padding = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + padding)


def aes_ecb_encrypt_b64(key_b64: str, plaintext: str) -> str:
    """使用 Base64 编码的 AES 密钥做 AES-ECB + PKCS7 加密并返回标准 Base64。"""
    key_bytes = base64.b64decode(key_b64)
    cipher = AES.new(key_bytes, AES.MODE_ECB)
    ct = cipher.encrypt(pad(plaintext.encode("utf-8"), AES.block_size))
    return base64.b64encode(ct).decode("ascii")


def encrypt_authenticate_request(username: str) -> tuple[bytes, str, str]:
    """加密 /cas/webauthn/authenticate 请求体。

    返回 (aes_key_bytes, encrypted_body_b64, encrypted_aes_key_b64)。
    注意: 服务端 RSA 解密后得到的是 Base64 编码后的 AES 密钥字符串。
    """
    aes_key_bytes = os.urandom(16)
    aes_key_b64 = base64.b64encode(aes_key_bytes).decode("ascii")
    body_str = json.dumps({"username": username}, separators=(",", ":"))
    encrypted_body = base64.b64encode(
        AES.new(aes_key_bytes, AES.MODE_ECB).encrypt(pad(body_str.encode("utf-8"), AES.block_size))
    ).decode("ascii")
    rsa_cipher = PKCS1_v1_5.new(RSA.import_key(RSA_PUBLIC_KEY))
    encrypted_aes_key = base64.b64encode(rsa_cipher.encrypt(aes_key_b64.encode("utf-8"))).decode("ascii")
    return aes_key_bytes, encrypted_body, encrypted_aes_key


def decrypt_authenticate_response(aes_key_bytes: bytes, text: str, max_depth: int = 5) -> dict[str, Any]:
    """按 SSO 前端 getUnPackBody 逻辑解密响应，明文 JSON 直接解析。"""
    raw = text.strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    cur = raw
    for _ in range(max_depth):
        try:
            ct = base64.b64decode(cur)
            dec = unpad(AES.new(aes_key_bytes, AES.MODE_ECB).decrypt(ct), AES.block_size).decode("utf-8")
        except Exception as e:
            raise RuntimeError(f"webauthn/authenticate 响应解密失败: {e}") from e
        try:
            parsed = json.loads(dec)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            cur = dec
            continue
    raise RuntimeError("webauthn/authenticate 响应解密超过最大层数")


def _extract_hidden_p(html: str, element_id: str) -> str:
    m = re.search(rf'<p[^>]*id="{re.escape(element_id)}"[^>]*>([^<]*)</p>', html)
    return m.group(1).strip() if m else ""


def _parse_sso_login_fields(html: str) -> dict[str, str]:
    m = re.search(r'name="execution"\s+value="([^"]+)"', html)
    execution = m.group(1).strip() if m else _extract_hidden_p(html, "login-page-flowkey")
    if not execution:
        raise RuntimeError("未在 SSO 登录页找到 execution 字段")
    return {
        "execution": execution,
        "croypto": _extract_hidden_p(html, "login-croypto"),
        "risk_system_switch": _extract_hidden_p(html, "riskSystemSwitch"),
        "target_system": _extract_hidden_p(html, "targetSystem"),
        "site_id": _extract_hidden_p(html, "siteId"),
    }


def _extract_token_from_url(url: str) -> str:
    m = TOKEN_RE.search(url)
    if m:
        return m.group(1)
    m = HEX32_RE.search(url)
    if m:
        return m.group(1)
    raise RuntimeError(f"未从回调 URL 提取到 token: {url}")


def select_matching_credential(
    credentials: list[dict[str, Any]],
    allow_credentials: list[dict[str, Any]] | None,
    rp_id: str | None = None,
) -> dict[str, Any]:
    """从本地凭据列表中匹配服务端允许的通行密钥。"""
    if allow_credentials:
        allowed_ids = {
            item["id"].strip()
            for item in allow_credentials
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
        }
        for cred in credentials:
            local_b64url = b64url_encode(b64_to_bytes(cred["credentialId"]))
            if local_b64url in allowed_ids:
                return cred
        raise RuntimeError("bit-virtual-passkey.json 中的凭据均不在服务端 allowCredentials 列表中")

    if rp_id:
        for cred in credentials:
            if cred.get("rpId") == rp_id:
                return cred
    return credentials[0]


def build_assertion_credential(
    cred: dict[str, Any],
    challenge: str,
    rp_id: str,
    origin: str = SSO_ORIGIN,
    sign_count: int | None = None,
) -> tuple[dict[str, Any], int]:
    """本地使用 NIST P-256 私钥生成 WebAuthn Assertion，并自动将 signCount + 1。

    返回 (credential_dict, next_sign_count)。
    """
    effective_rp_id = rp_id or cred["rpId"]
    next_sign_count = int(cred.get("signCount", 0)) + 1 if sign_count is None else int(sign_count)
    if next_sign_count < 0 or next_sign_count > 0xFFFFFFFF:
        raise ValueError(f"signCount 超出 uint32 范围: {next_sign_count}")

    client_data_obj = {
        "type": "webauthn.get",
        "challenge": challenge,
        "origin": origin,
        "crossOrigin": False,
    }
    client_data_bytes = json.dumps(client_data_obj, separators=(",", ":")).encode("utf-8")

    rp_id_hash = hashlib.sha256(effective_rp_id.encode("utf-8")).digest()
    flags = 0x01 | 0x04  # UP | UV
    if cred.get("backupEligibility"):
        flags |= 0x08  # BE
    if cred.get("backupState"):
        flags |= 0x10  # BS
    authenticator_data = rp_id_hash + bytes([flags]) + struct.pack(">I", next_sign_count)

    client_data_hash = hashlib.sha256(client_data_bytes).digest()
    ecc_key = ECC.import_key(b64_to_bytes(cred["privateKey"]))
    signature_der = DSS.new(ecc_key, "fips-186-3", encoding="der").sign(
        SHA256.new(authenticator_data + client_data_hash)
    )

    cred_id_bytes = b64_to_bytes(cred["credentialId"])
    user_handle_raw = cred.get("userHandle")
    user_handle_b64url = b64url_encode(b64_to_bytes(user_handle_raw)) if user_handle_raw else None

    credential_obj = {
        "type": "public-key",
        "id": b64url_encode(cred_id_bytes),
        "response": {
            "authenticatorData": b64url_encode(authenticator_data),
            "clientDataJSON": b64url_encode(client_data_bytes),
            "signature": b64url_encode(signature_der),
            "userHandle": user_handle_b64url,
        },
        "clientExtensionResults": {},
    }
    return credential_obj, next_sign_count


def persist_sign_count(path: str | Path, credential_id: str, new_sign_count: int) -> bool:
    """将递增后的 signCount 原子写回通行密钥 JSON 文件（保留 0600 权限）。"""
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    changed = False
    for cred in data.get("credentials", []):
        if cred.get("credentialId") == credential_id:
            old_count = int(cred.get("signCount", 0))
            if new_sign_count > old_count:
                cred["signCount"] = int(new_sign_count)
                changed = True
    if not changed:
        return False

    tmp = p.with_suffix(p.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, p)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    return True


def passkey_login(
    passkey_file: str | Path | None = None,
    *,
    username: str | None = None,
    timeout_sec: int = 15,
    verbose: bool = True,
    session: requests.Session | None = None,
    max_counter_retries: int = 2,
) -> str:
    """执行纯 Python HTTP + PyCryptodome 通行密钥登录并返回延河课堂 32 hex token。"""
    path = resolve_passkey_path(passkey_file)
    data = load_passkey_data(path)
    credentials = data["credentials"]

    effective_username = (username or "").strip() or (credentials[0].get("userName") or "").strip()
    if not effective_username:
        raise ValueError(f"未指定用户名，且 {path} 中缺少 userName 字段")

    s = session or requests.Session()
    s.headers.update(
        {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
    )

    # Step 1: GET CAS 登录页，建立 SESSION 并获取隐藏表单字段
    if verbose:
        print(f"[passkey] GET {SSO_LOGIN_URL}")
    r1 = s.get(SSO_LOGIN_URL, allow_redirects=True, timeout=timeout_sec)
    if r1.status_code != 200:
        raise RuntimeError(f"GET SSO 登录页失败: HTTP {r1.status_code}")
    fields = _parse_sso_login_fields(r1.text)

    override_sign_count: int | None = None
    finish_resp: dict[str, Any] | None = None
    for attempt in range(max_counter_retries + 1):
        # Step 2: 加密请求 /cas/webauthn/authenticate 获取 challenge
        aes_key_bytes, enc_body, enc_aes_key = encrypt_authenticate_request(effective_username)
        if verbose:
            print(f"[passkey] POST {WEBAUTHN_AUTHENTICATE_URL}")
        r2 = s.post(
            WEBAUTHN_AUTHENTICATE_URL,
            data=enc_body,
            headers={
                "X-CSRF-TOKEN": "csrfToken",
                "Content-Type": "application/json",
                "hasCrypto": "true",
                "privateKey": enc_aes_key,
            },
            timeout=timeout_sec,
        )
        if r2.status_code != 200:
            raise RuntimeError(f"webauthn/authenticate 请求失败: HTTP {r2.status_code}")
        auth_resp = decrypt_authenticate_response(aes_key_bytes, r2.text)
        if not auth_resp.get("success"):
            raise RuntimeError(f"webauthn/authenticate 返回失败: {auth_resp}")

        req_obj = auth_resp.get("request") or {}
        options = req_obj.get("publicKeyCredentialRequestOptions") or {}
        challenge = options.get("challenge")
        request_id = req_obj.get("requestId")
        finish_action = (auth_resp.get("actions") or {}).get("finish") or "webauthn/authenticate/finish"
        finish_url = urljoin(SSO_CAS_BASE, finish_action)
        session_token = req_obj.get("sessionToken") or auth_resp.get("sessionToken")

        if not challenge or not request_id:
            raise RuntimeError(f"webauthn/authenticate 响应缺少 challenge 或 requestId: {list(req_obj.keys())}")

        # Step 3: 匹配凭据并在本地生成 WebAuthn Assertion（计数器 +1 或使用服务端期望最小值）
        cred = select_matching_credential(
            credentials,
            options.get("allowCredentials"),
            rp_id=options.get("rpId"),
        )
        old_count = int(cred.get("signCount", 0))
        rp_id = options.get("rpId") or cred["rpId"]
        credential_obj, next_sign_count = build_assertion_credential(
            cred,
            challenge=challenge,
            rp_id=rp_id,
            origin=SSO_ORIGIN,
            sign_count=override_sign_count,
        )

        # Step 4: POST /cas/webauthn/authenticate/finish 验证断言
        finish_payload = json.dumps(
            {
                "requestId": request_id,
                "credential": credential_obj,
                "sessionToken": session_token,
            },
            separators=(",", ":"),
        )
        if verbose:
            print(f"[passkey] POST {finish_url} (signCount: {old_count} -> {next_sign_count})")
        r3 = s.post(
            finish_url,
            data=finish_payload,
            headers={
                "X-CSRF-TOKEN": "csrfToken",
                "Content-Type": "text/plain;charset=UTF-8",
            },
            timeout=timeout_sec,
        )
        if r3.status_code == 415:
            r3 = s.post(
                finish_url,
                data=finish_payload,
                headers={
                    "X-CSRF-TOKEN": "csrfToken",
                    "Content-Type": "application/json",
                },
                timeout=timeout_sec,
            )

        if r3.status_code != 200:
            expected_min = parse_expected_min_sign_count(r3.text)
            if expected_min is not None and expected_min > next_sign_count and attempt < max_counter_retries:
                if verbose:
                    print(
                        f"[passkey] signCount 不匹配 (sent={next_sign_count}, expected>={expected_min})，"
                        "自动调整计数器并重试"
                    )
                override_sign_count = expected_min
                continue
            raise RuntimeError(f"webauthn/authenticate/finish 请求失败: HTTP {r3.status_code} {r3.text[:300]}")

        try:
            finish_resp = r3.json()
        except ValueError as e:
            raise RuntimeError(f"webauthn/authenticate/finish 返回非 JSON: {r3.text[:300]}") from e

        if not finish_resp.get("success") or not finish_resp.get("sessionToken"):
            expected_min = parse_expected_min_sign_count(r3.text)
            if expected_min is not None and expected_min > next_sign_count and attempt < max_counter_retries:
                if verbose:
                    print(
                        f"[passkey] signCount 不匹配 (sent={next_sign_count}, expected>={expected_min})，"
                        "自动调整计数器并重试"
                    )
                override_sign_count = expected_min
                continue
            raise RuntimeError(f"webauthn/authenticate/finish 验证失败: {finish_resp}")

        # 立即原子持久化递增后的 signCount，避免后续跳转失败导致本地计数器落后
        persist_sign_count(path, cred["credentialId"], next_sign_count)
        if verbose:
            print(f"[passkey] 断言通过，已持久化 signCount={next_sign_count} -> {path}")
        break

    assert finish_resp is not None

    # Step 5: POST /cas/login 提交 validateWebAuthn 表单并逐跳追踪重定向提取 token
    form_data = {
        "username": effective_username,
        "_eventId": "validateWebAuthn",
        "geolocation": "",
        "execution": fields["execution"],
        "token": finish_resp["sessionToken"],
    }
    if fields["risk_system_switch"] == "USTC" and fields["croypto"]:
        form_data["croypto"] = fields["croypto"]
        form_data["risk_payload"] = aes_ecb_encrypt_b64(fields["croypto"], '{"error":true}')
        form_data["targetSystem"] = fields["target_system"]
        form_data["siteId"] = fields["site_id"]
        form_data["riskEngine"] = "true"

    if verbose:
        print(f"[passkey] POST {SSO_LOGIN_POST_URL} (_eventId=validateWebAuthn)")
    r_login = s.post(SSO_LOGIN_POST_URL, data=form_data, allow_redirects=False, timeout=timeout_sec)

    cur_resp = r_login
    last_location = cur_resp.headers.get("Location", "")
    for _ in range(10):
        if cur_resp.status_code not in (301, 302, 303, 307, 308):
            break
        loc = cur_resp.headers.get("Location", "")
        if not loc:
            break
        next_url = urljoin(cur_resp.url or SSO_LOGIN_POST_URL, loc)
        last_location = next_url
        if "token=" in next_url and "yanhekt.cn" in next_url:
            return _extract_token_from_url(next_url)
        cur_resp = s.get(next_url, allow_redirects=False, timeout=timeout_sec)

    if last_location and "yanhekt.cn" in last_location and "token=" in last_location:
        return _extract_token_from_url(last_location)

    raise RuntimeError(
        f"validateWebAuthn 后未跳转到延河课堂 token URL: "
        f"status={cur_resp.status_code} location={last_location!r}"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="使用 bit-virtual-passkey.json 真实登录延河课堂")
    ap.add_argument(
        "--passkey-file",
        default=None,
        help="通行密钥 JSON 文件路径（默认 bit-virtual-passkey.json）",
    )
    ap.add_argument("--username", default=None, help="可选覆盖凭据中的 userName")
    ap.add_argument("--auth-file", default="auth.txt", help="输出 token 文件")
    ap.add_argument("--timeout", type=int, default=15, help="HTTP 超时时间（秒）")
    ap.add_argument("--quiet", action="store_true", help="只打印关键输出")
    args = ap.parse_args()

    try:
        token = passkey_login(
            passkey_file=args.passkey_file,
            username=args.username,
            timeout_sec=args.timeout,
            verbose=not args.quiet,
        )
    except Exception as e:
        print(f"[passkey] FAILED: {e}", file=sys.stderr)
        return 1

    utils.headers["Authorization"] = "Bearer " + token
    if not utils.test_token_valid():
        print("[passkey] 拿到 token 但 test_token_valid 失败", file=sys.stderr)
        return 1

    Path(args.auth_file).write_text(token, encoding="utf-8")
    if not args.quiet:
        print(f"[passkey] token 已写入 {args.auth_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

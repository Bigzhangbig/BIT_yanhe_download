import base64
import hashlib
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from Crypto.Cipher import AES
from Crypto.Hash import SHA256
from Crypto.PublicKey import ECC
from Crypto.Signature import DSS
from Crypto.Util.Padding import pad

import login_sso_unified
import passkey_login
import utils
import webui_interface


def _make_sample_cred(sign_count=1, *, backup_eligibility=False, backup_state=False):
    key = ECC.generate(curve="P-256")
    priv_der = key.export_key(format="DER", use_pkcs8=True)
    cred_id_raw = b"\x01\x02\x03\x04" * 8
    user_handle_raw = b"\xaa\xbb\xcc\xdd" * 8
    cred = {
        "credentialId": base64.b64encode(cred_id_raw).decode("ascii"),
        "isResidentCredential": False,
        "rpId": "sso.bit.edu.cn",
        "privateKey": base64.b64encode(priv_der).decode("ascii"),
        "userHandle": base64.b64encode(user_handle_raw).decode("ascii"),
        "signCount": sign_count,
        "backupEligibility": backup_eligibility,
        "backupState": backup_state,
        "userName": "1120252312",
        "userDisplayName": "1120252312",
        "pageUrl": "https://sso.bit.edu.cn/cas/",
    }
    return key, cred, cred_id_raw, user_handle_raw


class _FakeResp:
    def __init__(self, status_code=200, text="", headers=None, url="", json_data=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self.url = url
        self._json_data = json_data

    def json(self):
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)


class TestPasskeyLogin(unittest.TestCase):
    def _sample_data(self, sign_count=1):
        _, cred, _, _ = _make_sample_cred(sign_count=sign_count)
        return {
            "createdAt": "2026-12-23T14:55:54.620Z",
            "credentials": [cred],
        }

    def test_resolve_passkey_path_falls_back_to_main_repo_from_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            main_pk = root / "bit-virtual-passkey.json"
            main_pk.write_text("{}", encoding="utf-8")
            wt_pk = root / ".worktrees" / "aita-integration" / "bit-virtual-passkey.json"
            wt_pk.parent.mkdir(parents=True, exist_ok=True)
            with (
                mock.patch.object(passkey_login, "DEFAULT_PASSKEY_FILE", wt_pk),
                mock.patch.dict(os.environ, {}, clear=True),
            ):
                self.assertEqual(passkey_login.resolve_passkey_path(), main_pk)

    def test_load_passkey_data_valid(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bit-virtual-passkey.json"
            p.write_text(json.dumps(self._sample_data()), encoding="utf-8")
            data = passkey_login.load_passkey_data(p)
            self.assertEqual(len(data["credentials"]), 1)
            self.assertEqual(data["credentials"][0]["rpId"], "sso.bit.edu.cn")

    def test_load_passkey_data_missing_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "nonexistent.json"
            with self.assertRaises(FileNotFoundError):
                passkey_login.load_passkey_data(p)

    def test_load_passkey_data_invalid_json(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.json"
            p.write_text("{not-json", encoding="utf-8")
            with self.assertRaises(ValueError):
                passkey_login.load_passkey_data(p)

    def test_load_passkey_data_missing_required_field(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.json"
            bad = {"credentials": [{"rpId": "sso.bit.edu.cn"}]}
            p.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                passkey_login.load_passkey_data(p)

    def test_encrypt_and_decrypt_authenticate_response(self):
        aes_key, enc_body, enc_aes_key = passkey_login.encrypt_authenticate_request("1120252312")
        self.assertEqual(len(aes_key), 16)
        self.assertTrue(enc_body)
        self.assertTrue(enc_aes_key)

        payload = {"success": True, "request": {"requestId": "req-1"}}
        # 明文 JSON 兜底
        self.assertEqual(
            passkey_login.decrypt_authenticate_response(aes_key, json.dumps(payload)),
            payload,
        )
        # 单层加密
        enc1 = base64.b64encode(
            AES.new(aes_key, AES.MODE_ECB).encrypt(pad(json.dumps(payload).encode("utf-8"), 16))
        ).decode("ascii")
        self.assertEqual(passkey_login.decrypt_authenticate_response(aes_key, enc1), payload)
        # 双层加密
        enc2 = base64.b64encode(
            AES.new(aes_key, AES.MODE_ECB).encrypt(pad(enc1.encode("utf-8"), 16))
        ).decode("ascii")
        self.assertEqual(passkey_login.decrypt_authenticate_response(aes_key, enc2), payload)

    def test_select_matching_credential(self):
        _, cred, cred_id_raw, _ = _make_sample_cred()
        b64url_id = passkey_login.b64url_encode(cred_id_raw)
        matched = passkey_login.select_matching_credential(
            [cred],
            [{"type": "public-key", "id": "other"}, {"type": "public-key", "id": b64url_id}],
        )
        self.assertEqual(matched["credentialId"], cred["credentialId"])
        with self.assertRaises(RuntimeError):
            passkey_login.select_matching_credential(
                [cred], [{"type": "public-key", "id": "nonexistent"}]
            )

    def test_build_assertion_credential_verifiable(self):
        key, cred, cred_id_raw, user_handle_raw = _make_sample_cred(
            sign_count=7, backup_eligibility=True, backup_state=False
        )
        challenge = "urd8Jx-m0mxuVeq8FH4OPmIfDi5tQR4N_-dvDMvHZtA"
        assertion, next_count = passkey_login.build_assertion_credential(
            cred, challenge=challenge, rp_id="sso.bit.edu.cn"
        )
        self.assertEqual(next_count, 8)
        self.assertEqual(assertion["type"], "public-key")
        self.assertEqual(assertion["id"], passkey_login.b64url_encode(cred_id_raw))
        self.assertEqual(
            assertion["response"]["userHandle"],
            passkey_login.b64url_encode(user_handle_raw),
        )

        auth_data = passkey_login.b64url_decode(assertion["response"]["authenticatorData"])
        self.assertEqual(len(auth_data), 37)
        self.assertEqual(auth_data[:32], hashlib.sha256(b"sso.bit.edu.cn").digest())
        self.assertEqual(auth_data[32], 0x01 | 0x04 | 0x08)  # UP | UV | BE
        self.assertEqual(struct.unpack(">I", auth_data[33:37])[0], 8)

        client_data = passkey_login.b64url_decode(assertion["response"]["clientDataJSON"])
        self.assertEqual(
            json.loads(client_data.decode("utf-8")),
            {
                "type": "webauthn.get",
                "challenge": challenge,
                "origin": "https://sso.bit.edu.cn",
                "crossOrigin": False,
            },
        )

        sig = passkey_login.b64url_decode(assertion["response"]["signature"])
        digest = SHA256.new(auth_data + hashlib.sha256(client_data).digest())
        DSS.new(key.public_key(), "fips-186-3", encoding="der").verify(digest, sig)

    def test_persist_sign_count(self):
        with tempfile.TemporaryDirectory() as td:
            data = self._sample_data(sign_count=1)
            cid = data["credentials"][0]["credentialId"]
            p = Path(td) / "bit-virtual-passkey.json"
            p.write_text(json.dumps(data), encoding="utf-8")

            self.assertFalse(passkey_login.persist_sign_count(p, cid, 1))
            self.assertTrue(passkey_login.persist_sign_count(p, cid, 2))
            updated = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(updated["credentials"][0]["signCount"], 2)
            self.assertEqual(updated["credentials"][0]["privateKey"], data["credentials"][0]["privateKey"])
            mode = os.stat(p).st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_passkey_login_end_to_end_mock(self):
        _, cred, cred_id_raw, _ = _make_sample_cred(sign_count=1)
        tok = "0123456789abcdef0123456789abcdef"
        html = (
            '<p id="login-page-flowkey">exec-123</p>'
            '<p id="login-croypto">eHlDOI0VRCLcNoLXfgJOyQ==</p>'
            '<p id="riskSystemSwitch">USTC</p>'
            '<p id="targetSystem">sso</p>'
            '<p id="siteId">sourceId</p>'
        )
        auth_json = {
            "success": True,
            "actions": {"finish": "webauthn/authenticate/finish"},
            "request": {
                "requestId": "req-abc",
                "publicKeyCredentialRequestOptions": {
                    "challenge": "chal-xyz",
                    "rpId": "sso.bit.edu.cn",
                    "allowCredentials": [
                        {"id": passkey_login.b64url_encode(cred_id_raw), "type": "public-key"}
                    ],
                },
            },
        }

        class _FakeSession:
            def __init__(self):
                self.headers = {}
                self.posts = []

            def get(self, url, allow_redirects=True, timeout=15):
                if "sso.bit.edu.cn/cas/login" in url:
                    return _FakeResp(200, text=html, url=url)
                if "cbiz.yanhekt.cn/v1/cas/callback" in url:
                    return _FakeResp(
                        302,
                        headers={"Location": f"https://www.yanhekt.cn/login?token={tok}&type=Bearer"},
                        url=url,
                    )
                raise AssertionError(f"unexpected GET {url}")

            def post(self, url, data=None, headers=None, allow_redirects=True, timeout=15):
                self.posts.append((url, data, headers))
                if url.endswith("/cas/webauthn/authenticate"):
                    return _FakeResp(200, text=json.dumps(auth_json), url=url)
                if url.endswith("/cas/webauthn/authenticate/finish"):
                    return _FakeResp(200, json_data={"success": True, "sessionToken": "st-ok"}, url=url)
                if url.endswith("/cas/login"):
                    return _FakeResp(
                        302,
                        headers={"Location": "https://cbiz.yanhekt.cn/v1/cas/callback?ticket=ST-1"},
                        url=url,
                    )
                raise AssertionError(f"unexpected POST {url}")

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bit-virtual-passkey.json"
            p.write_text(json.dumps({"createdAt": "now", "credentials": [cred]}), encoding="utf-8")
            fake_sess = _FakeSession()
            got = passkey_login.passkey_login(passkey_file=p, verbose=False, session=fake_sess)
            self.assertEqual(got, tok)
            updated = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(updated["credentials"][0]["signCount"], 2)
            self.assertEqual(len(fake_sess.posts), 3)
            self.assertEqual(fake_sess.posts[2][1]["_eventId"], "validateWebAuthn")
            self.assertEqual(fake_sess.posts[2][1]["token"], "st-ok")

    def test_parse_expected_min_sign_count(self):
        real_body = json.dumps(
            {
                "messages": [
                    "Assertion failed!",
                    "Signature counter must increase. Expected minimum: 4, received value: 1",
                ]
            }
        )
        self.assertEqual(passkey_login.parse_expected_min_sign_count(real_body), 4)
        self.assertEqual(
            passkey_login.parse_expected_min_sign_count("expected minimum: 12, received value: 3"),
            12,
        )
        self.assertIsNone(passkey_login.parse_expected_min_sign_count("Assertion failed!"))
        self.assertIsNone(passkey_login.parse_expected_min_sign_count("Expected minimum: 0"))
        self.assertIsNone(passkey_login.parse_expected_min_sign_count("Expected minimum: 9999999999"))

    def test_passkey_login_auto_syncs_stale_sign_count(self):
        _, cred, cred_id_raw, _ = _make_sample_cred(sign_count=1)
        tok = "f" * 32
        html = (
            '<p id="login-page-flowkey">exec-123</p>'
            '<p id="login-croypto">eHlDOI0VRCLcNoLXfgJOyQ==</p>'
            '<p id="riskSystemSwitch">USTC</p>'
            '<p id="targetSystem">sso</p>'
            '<p id="siteId">sourceId</p>'
        )

        class _StaleCounterSession:
            def __init__(self):
                self.headers = {}
                self.auth_calls = 0
                self.finish_counts = []

            def get(self, url, allow_redirects=True, timeout=15):
                if "sso.bit.edu.cn/cas/login" in url:
                    return _FakeResp(200, text=html, url=url)
                if "cbiz.yanhekt.cn/v1/cas/callback" in url:
                    return _FakeResp(
                        302,
                        headers={"Location": f"https://www.yanhekt.cn/login?token={tok}&type=Bearer"},
                        url=url,
                    )
                raise AssertionError(f"unexpected GET {url}")

            def post(self, url, data=None, headers=None, allow_redirects=True, timeout=15):
                if url.endswith("/cas/webauthn/authenticate"):
                    self.auth_calls += 1
                    auth_json = {
                        "success": True,
                        "actions": {"finish": "webauthn/authenticate/finish"},
                        "request": {
                            "requestId": f"req-{self.auth_calls}",
                            "publicKeyCredentialRequestOptions": {
                                "challenge": f"chal-{self.auth_calls}",
                                "rpId": "sso.bit.edu.cn",
                                "allowCredentials": [
                                    {
                                        "id": passkey_login.b64url_encode(cred_id_raw),
                                        "type": "public-key",
                                    }
                                ],
                            },
                        },
                    }
                    return _FakeResp(200, text=json.dumps(auth_json), url=url)
                if url.endswith("/cas/webauthn/authenticate/finish"):
                    body = json.loads(data)
                    ad = passkey_login.b64url_decode(body["credential"]["response"]["authenticatorData"])
                    sc = struct.unpack(">I", ad[33:37])[0]
                    self.finish_counts.append(sc)
                    if len(self.finish_counts) == 1:
                        err = json.dumps(
                            {
                                "messages": [
                                    "Assertion failed!",
                                    f"Signature counter must increase. Expected minimum: 9, received value: {sc}",
                                ]
                            }
                        )
                        return _FakeResp(400, text=err, url=url)
                    return _FakeResp(200, json_data={"success": True, "sessionToken": "st-ok"}, url=url)
                if url.endswith("/cas/login"):
                    return _FakeResp(
                        302,
                        headers={"Location": "https://cbiz.yanhekt.cn/v1/cas/callback?ticket=ST-1"},
                        url=url,
                    )
                raise AssertionError(f"unexpected POST {url}")

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bit-virtual-passkey.json"
            p.write_text(json.dumps({"createdAt": "now", "credentials": [cred]}), encoding="utf-8")
            sess = _StaleCounterSession()
            got = passkey_login.passkey_login(passkey_file=p, verbose=False, session=sess)
            self.assertEqual(got, tok)
            self.assertEqual(sess.auth_calls, 2)
            self.assertEqual(sess.finish_counts, [2, 9])
            updated = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(updated["credentials"][0]["signCount"], 9)
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)

    def test_passkey_login_fails_when_counter_retry_exhausted_or_non_increasing(self):
        _, cred, cred_id_raw, _ = _make_sample_cred(sign_count=5)
        html = '<p id="login-page-flowkey">exec-123</p>'
        auth_json = {
            "success": True,
            "actions": {"finish": "webauthn/authenticate/finish"},
            "request": {
                "requestId": "req-1",
                "publicKeyCredentialRequestOptions": {
                    "challenge": "chal-1",
                    "rpId": "sso.bit.edu.cn",
                    "allowCredentials": [
                        {"id": passkey_login.b64url_encode(cred_id_raw), "type": "public-key"}
                    ],
                },
            },
        }

        class _NoRetrySession:
            def __init__(self, err_body):
                self.headers = {}
                self.err_body = err_body
                self.finish_calls = 0

            def get(self, url, allow_redirects=True, timeout=15):
                return _FakeResp(200, text=html, url=url)

            def post(self, url, data=None, headers=None, allow_redirects=True, timeout=15):
                if url.endswith("/cas/webauthn/authenticate"):
                    return _FakeResp(200, text=json.dumps(auth_json), url=url)
                if url.endswith("/cas/webauthn/authenticate/finish"):
                    self.finish_calls += 1
                    return _FakeResp(400, text=self.err_body, url=url)
                raise AssertionError(f"unexpected POST {url}")

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bit-virtual-passkey.json"
            p.write_text(json.dumps({"createdAt": "now", "credentials": [cred]}), encoding="utf-8")

            # 无 Expected minimum -> 不重试直接失败
            s1 = _NoRetrySession('{"messages":["Assertion failed!"]}')
            with self.assertRaises(RuntimeError):
                passkey_login.passkey_login(passkey_file=p, verbose=False, session=s1)
            self.assertEqual(s1.finish_calls, 1)
            self.assertEqual(json.loads(p.read_text(encoding="utf-8"))["credentials"][0]["signCount"], 5)

            # expected_min <= sent (sent=6, expected=6) -> 不死循环直接失败
            s2 = _NoRetrySession('{"messages":["Expected minimum: 6, received value: 6"]}')
            with self.assertRaises(RuntimeError):
                passkey_login.passkey_login(passkey_file=p, verbose=False, session=s2)
            self.assertEqual(s2.finish_calls, 1)
            self.assertEqual(json.loads(p.read_text(encoding="utf-8"))["credentials"][0]["signCount"], 5)

    def test_test_auth_rejects_nonzero_code_with_nonempty_data(self):
        fake = _FakeResp(
            200,
            json_data={
                "code": 61101210,
                "message": "课程ID不能小于1",
                "data": {"course_id": ["课程ID不能小于1"]},
            },
        )
        with mock.patch("utils.requests.get", return_value=fake):
            self.assertFalse(utils.test_auth("0"))

    def test_ensure_auth_defaults_to_passkey_when_token_invalid(self):
        tok = "c" * 32
        with (
            mock.patch.object(utils, "read_auth", return_value="0" * 32),
            mock.patch.object(utils, "get_my_courses", return_value=[]),
            mock.patch.object(login_sso_unified, "run_unified_login", return_value=login_sso_unified.EXIT_OK) as m_run,
        ):
            self.assertTrue(utils.ensure_auth())
        m_run.assert_called_once_with(quiet=False)

    def test_webui_sso_config_reports_passkey_default(self):
        with tempfile.TemporaryDirectory() as td:
            pk = Path(td) / "bit-virtual-passkey.json"
            pk.write_text(json.dumps(self._sample_data()), encoding="utf-8")
            with (
                mock.patch("passkey_login.resolve_passkey_path", return_value=pk),
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(webui_interface, "load_dotenv"),
            ):
                resp = webui_interface.app.test_client().get("/sso_config")
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertTrue(body["has_passkey"])
            self.assertEqual(body["default_method"], "passkey")
            self.assertTrue(body["configured"])
            self.assertFalse(body["has_student_id"])
            self.assertFalse(body["has_password"])

    def test_unified_login_prefers_passkey_tier0(self):
        tok = "a" * 32
        with tempfile.TemporaryDirectory() as td:
            pk = Path(td) / "bit-virtual-passkey.json"
            pk.write_text(json.dumps(self._sample_data()), encoding="utf-8")
            auth_file = Path(td) / "auth.txt"
            with (
                mock.patch("passkey_login.passkey_login", return_value=tok) as m_pk,
                mock.patch.object(login_sso_unified, "login_sso_requests") as m_req,
                mock.patch.object(login_sso_unified, "_write_and_verify", return_value=0) as m_wv,
            ):
                rc = login_sso_unified.run_unified_login(
                    auth_file=str(auth_file),
                    passkey_file=str(pk),
                    quiet=True,
                )
            self.assertEqual(rc, login_sso_unified.EXIT_OK)
            m_pk.assert_called_once()
            m_req.assert_not_called()
            m_wv.assert_called_once_with(tok, str(auth_file), "tier0")

    def test_unified_login_falls_back_when_passkey_fails(self):
        tok = "b" * 32
        with tempfile.TemporaryDirectory() as td:
            pk = Path(td) / "bit-virtual-passkey.json"
            pk.write_text(json.dumps(self._sample_data()), encoding="utf-8")
            auth_file = Path(td) / "auth.txt"
            with (
                mock.patch("passkey_login.passkey_login", side_effect=RuntimeError("boom")),
                mock.patch.object(login_sso_unified, "login_sso_requests", return_value=tok) as m_req,
                mock.patch.object(login_sso_unified, "_write_and_verify", return_value=0) as m_wv,
            ):
                rc = login_sso_unified.run_unified_login(
                    username="u",
                    password="p",
                    auth_file=str(auth_file),
                    passkey_file=str(pk),
                    quiet=True,
                )
            self.assertEqual(rc, login_sso_unified.EXIT_OK)
            m_req.assert_called_once()
            m_wv.assert_called_once_with(tok, str(auth_file), "tier1")


if __name__ == "__main__":
    unittest.main()

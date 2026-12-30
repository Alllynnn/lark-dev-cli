"""Offline unit tests for larkx.developer (client, safety guards, and CLI).

Run:
    python3 -m unittest discover -s tests -p 'test_developer.py' -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from larkx.developer.cli import build_standalone_parser, main as dev_main, run_dev
from larkx.developer.client import DeveloperClient, DeveloperError, parse_cookie_string
from larkx.developer.safety import (
    HighRiskBlockedError,
    compute_list_mutation,
    mask_secret,
    normalize_visible_range,
    redact_data,
    require_high_risk_confirmation,
    suggest_next_version,
    validate_id,
    validate_semver,
)


class FakeResponse:
    def __init__(self, status_code=200, text="", json_data=None, headers=None):
        self.status_code = status_code
        self.text = text
        self._json = json_data
        self.headers = headers or {"x-tt-logid": "mock-log-id"}

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json


class TestDeveloperSafety(unittest.TestCase):
    def test_validate_id_blocks_path_traversal(self):
        self.assertEqual(validate_id("cli_abc-123_XYZ"), "cli_abc-123_XYZ")
        for bad in ("../secret", "cli/123", "cli?a=1", "", "cli 123"):
            with self.assertRaises(ValueError):
                validate_id(bad)

    def test_mask_secret_and_redact(self):
        self.assertEqual(mask_secret(""), "")
        self.assertEqual(mask_secret("12345678"), "****")
        self.assertEqual(mask_secret("eQLQ12345678bRaR"), "eQLQ****bRaR")
        raw = {
            "app_id": "cli_test",
            "secret": "eQLQ12345678bRaR",
            "nested": {"verificationToken": "MWy699999999ql3N", "encryptKey": "enc1234567890key"},
        }
        masked = redact_data(raw, reveal=False)
        self.assertEqual(masked["secret"], "eQLQ****bRaR")
        self.assertEqual(masked["nested"]["verificationToken"], "MWy6****ql3N")
        self.assertEqual(masked["nested"]["encryptKey"], "enc1****0key")
        self.assertEqual(redact_data(raw, reveal=True)["secret"], "eQLQ12345678bRaR")

    def test_high_risk_confirmation(self):
        with self.assertRaises(HighRiskBlockedError):
            require_high_risk_confirmation(
                action="version commit", target="cli_test", yes=False, dry_run=False, json_mode=True
            )
        require_high_risk_confirmation(
            action="version commit", target="cli_test", yes=False, dry_run=True, json_mode=True
        )
        require_high_risk_confirmation(
            action="version commit", target="cli_test", yes=True, dry_run=False, json_mode=True
        )

    def test_list_mutation_and_semver(self):
        nxt, diff = compute_list_mutation(
            ["https://a.example.com", "https://b.example.com"],
            add=["https://c.example.com", "https://a.example.com"],
            remove=["https://b.example.com"],
        )
        self.assertEqual(nxt, ["https://a.example.com", "https://c.example.com"])
        self.assertEqual(diff, {"added": ["https://c.example.com"], "removed": ["https://b.example.com"]})

        self.assertEqual(suggest_next_version([]), "1.0.0")
        self.assertEqual(suggest_next_version([{"appVersion": "1.0.3"}, {"appVersion": "1.0.10"}]), "1.0.11")
        self.assertEqual(validate_semver("2.1.0"), "2.1.0")
        with self.assertRaises(ValueError):
            validate_semver("v2.1")

        self.assertEqual(
            normalize_visible_range({"departments": [{"id": "d1"}], "members": ["u1"], "isAll": 1}),
            {"departments": ["d1"], "members": ["u1"], "groups": [], "isAll": 1},
        )


class TestDeveloperClient(unittest.TestCase):
    def _mock_client(self, region="feishu"):
        sess = MagicMock()
        sess.headers = {}
        sess.cookies = MagicMock()
        client = DeveloperClient({"session": "test-session"}, region=region, http_session=sess)
        return client, sess

    def test_region_origin_feishu_and_lark(self):
        c_cn, _ = self._mock_client("feishu")
        c_intl, _ = self._mock_client("lark")
        self.assertEqual(c_cn.origin, "https://open.feishu.cn")
        self.assertEqual(c_intl.origin, "https://open.larksuite.com")

    def test_cookie_parsing_and_file_loading(self):
        parsed = parse_cookie_string("Cookie: session=abc; passport_web_did=123; bad")
        self.assertEqual(parsed, {"session": "abc", "passport_web_did": "123"})
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cookie.txt"
            p.write_text("session=from_file; other=1", encoding="utf-8")
            with DeveloperClient.from_cookie_file(p) as c:
                self.assertEqual(c.auth_source, "cookie_file")
                self.assertEqual(c.cookies["session"], "from_file")

    def test_csrf_bootstrap_and_retry_on_9499(self):
        client, sess = self._mock_client()
        sess.get.side_effect = [
            FakeResponse(200, text='<script>window.csrfToken="tok1";</script>'),
            FakeResponse(200, text='<script>window.csrfToken="tok2";</script>'),
        ]
        sess.request.side_effect = [
            FakeResponse(400, json_data={"code": 9499, "msg": "csrf fail", "data": {}}),
            FakeResponse(200, json_data={"code": 0, "data": {"apps": [{"appID": "cli_1"}]}}),
        ]
        apps = client.list_apps()
        self.assertEqual(apps, [{"appID": "cli_1"}])
        self.assertEqual(client.csrf_token, "tok2")
        self.assertEqual(sess.get.call_count, 2)
        self.assertEqual(sess.request.call_count, 2)
        self.assertFalse(sess.request.call_args.kwargs["allow_redirects"])

    def test_write_dry_run_makes_zero_network_calls(self):
        client, sess = self._mock_client()
        res1 = client.update_scopes("cli_test", app_scope_ids=["12"], user_scope_ids=[], operation="add", dry_run=True)
        res2 = client.commit_version("cli_test", "123", dry_run=True)
        res3 = client.delete_app("cli_test", dry_run=True)
        self.assertTrue(res1["dry_run"] and res2["dry_run"] and res3["dry_run"])
        self.assertTrue(res1["body"]["isDeveloperPanel"])
        sess.get.assert_not_called()
        sess.request.assert_not_called()

    def test_write_timeout_is_not_retried_and_marks_unknown(self):
        client, sess = self._mock_client()
        sess.get.return_value = FakeResponse(200, text='window.csrfToken="tok1"')
        sess.request.side_effect = requests.Timeout("leak-sensitive-cookie")
        with self.assertRaisesRegex(DeveloperError, "结果未知") as ctx:
            client.commit_version("cli_test", "123", dry_run=False)
        self.assertNotIn("leak-sensitive-cookie", str(ctx.exception))
        sess.request.assert_called_once()

    def test_develop_panel_header_sent_for_scope_and_commit(self):
        client, sess = self._mock_client()
        sess.get.return_value = FakeResponse(200, text='window.csrfToken="tok1"')
        sess.request.return_value = FakeResponse(200, json_data={"code": 0, "data": {"ok": True}})
        client.update_scopes("cli_test", app_scope_ids=["101"], user_scope_ids=[], operation="add", dry_run=False)
        headers1 = sess.request.call_args.kwargs["headers"]
        self.assertEqual(headers1["X-AppPlatform-RequestFrom"], "develop_panel")
        client.commit_version("cli_test", "999", dry_run=False)
        headers2 = sess.request.call_args.kwargs["headers"]
        self.assertEqual(headers2["X-AppPlatform-RequestFrom"], "develop_panel")

    def test_resolve_scope_ids(self):
        client, _ = self._mock_client()
        client.get_all_scopes = MagicMock(
            return_value=[
                {"id": "101", "name": "im:message:send_as_bot", "scopeType": [2], "desc": "发消息"},
                {"id": "102", "name": "docx:document:readonly", "scopeType": [1, 2], "desc": "读文档"},
                {"id": "103", "name": "mail:user_only", "scopeType": [1], "desc": "仅用户"},
            ]
        )
        res = client.resolve_scope_ids(
            "cli_1", ["im:message:send_as_bot", "docx:document:readonly", "mail:user_only"], identity="auto"
        )
        self.assertEqual(res["appScopeIDs"], ["101", "102"])
        self.assertEqual(res["userScopeIDs"], ["103"])
        with self.assertRaises(ValueError):
            client.resolve_scope_ids("cli_1", ["missing:scope"])

    def test_env_cookie_override(self):
        with patch.dict(os.environ, {"LARKX_DEV_COOKIE": "session=env_sess; k=v"}):
            c = DeveloperClient()
            self.assertEqual(c.auth_source, "env")
            self.assertEqual(c.cookies["session"], "env_sess")
            c.close()

    def test_extended_p0_p1_endpoints_dry_run_and_payloads(self):
        client, sess = self._mock_client()
        sess.get.return_value = FakeResponse(200, text='window.csrfToken="tok1"')

        # Web app update dry-run
        w = client.update_web(
            "cli_test", status=True, pc_url="https://pc.example.com", mobile_url="https://m.example.com", is_open_in_lark=1, dry_run=True
        )
        self.assertTrue(w["dry_run"])
        self.assertEqual(w["path"], "/developers/v1/web/update/cli_test")
        self.assertEqual(w["body"]["pcURL"], "https://pc.example.com")

        # Contact range update dry-run (including default suggest when equal_to_visible=True)
        cr = client.update_contact_range("cli_test", equal_to_visible=True, dry_run=True)
        self.assertEqual(cr["path"], "/developers/v1/contact_range/update/cli_test")
        self.assertTrue(cr["body"]["equalToVisible"])
        self.assertIn("contactRangeSuggest", cr["body"])

        # Secret reset sends {"type": "secret"}
        sr = client.reset_secret("cli_test", dry_run=True)
        self.assertEqual(sr["body"], {"type": "secret"})

        # Event reset_token auto-generates 32-char value when omitted, and supports clear=True
        rt = client.reset_event_token("cli_test", token_type="verification_token", dry_run=True)
        self.assertEqual(len(rt["body"]["value"]), 32)
        rt_clr = client.reset_event_token("cli_test", token_type="encrypt_key", clear=True, dry_run=True)
        self.assertEqual(rt_clr["body"]["value"], "")

        # HTTP 403 code=10003 preserves permission-denied msg (not expired login)
        sess.request.return_value = FakeResponse(
            403, json_data={"code": 10003, "msg": "无权限访问", "data": {}}
        )
        with self.assertRaises(DeveloperError) as ctx:
            client.stop_app("cli_test", dry_run=False)
        self.assertIn("无权限访问", str(ctx.exception))
        self.assertNotIn("登录态无效", str(ctx.exception))

        # Role add / delete dry-run
        r_add = client.add_roles("cli_test", user_ids=["7001"], role_type=4, dry_run=True)
        self.assertEqual(r_add["body"], {"userIds": ["7001"], "roleType": 4})
        r_del = client.delete_role("cli_test", user_id="7001", dry_run=True)
        self.assertEqual(r_del["body"], {"userID": "7001"})

        # URL preview / alarms / test-app dry-run
        u = client.create_url_preview_route("cli_test", url_match_rule="https://doc.example.com/*", dry_run=True)
        self.assertEqual(u["path"], "/developers/v2/url_preview/route_config/create/cli_test")
        a = client.update_alarms("cli_test", add_user_ids=["7001"], dry_run=True)
        self.assertEqual(a["body"], {"addUserIds": ["7001"]})
        t = client.bind_test_app("cli_test", test_tenant_id="9001", dry_run=True)
        self.assertEqual(t["body"], {"testTenantId": "9001"})

        # Avatar upload dry-run with real temp file
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "logo.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            av = client.set_app_avatar("cli_test", img, dry_run=True)
            self.assertTrue(av["dry_run"])
            self.assertEqual(len(av["steps"]), 2)

        # Read calls: visible search & usage overview
        sess.request.return_value = FakeResponse(200, json_data={"code": 0, "data": {"userList": {"users": []}}})
        client.search_visible("Alice", search_type=1)
        self.assertEqual(sess.request.call_args.kwargs["json"]["searchType"], 1)

        sess.request.return_value = FakeResponse(200, json_data={"code": 0, "data": {"activeUser": {"value": 5}}})
        ov = client.get_usage_overview("cli_test", date="2026-12-29")
        self.assertEqual(ov["activeUser"]["value"], 5)


class TestDeveloperCLI(unittest.TestCase):
    def _invoke(self, argv, mock_client):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("larkx.developer.cli._make_client", return_value=mock_client):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = dev_main(argv)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_cred_get_masks_by_default_and_reveals(self):
        mc = MagicMock()
        mc.__enter__.return_value = mc
        mc.get_secret.return_value = {"secret": "eQLQ12345678bRaR", "showMultiMode": False}

        rc1, out1, _ = self._invoke(["cred", "get", "cli_test", "--json"], mc)
        self.assertEqual(rc1, 0)
        body1 = json.loads(out1)
        self.assertEqual(body1["data"]["app_secret"], "eQLQ****bRaR")
        self.assertTrue(body1["data"]["masked"])

        rc2, out2, err2 = self._invoke(["cred", "get", "cli_test", "--reveal", "--json"], mc)
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(out2)["data"]["app_secret"], "eQLQ12345678bRaR")
        self.assertIn("安全提示", err2)

    def test_high_risk_commands_blocked_without_yes(self):
        mc = MagicMock()
        mc.__enter__.return_value = mc
        for argv in (
            ["scope", "remove", "cli_test", "im:chat:read", "--json"],
            ["version", "commit", "cli_test", "7718", "--json"],
            ["app", "delete", "cli_test", "--json"],
            ["raw", "POST", "/v1/app/create", "--data", "{}", "--json"],
        ):
            with self.subTest(argv=argv):
                rc, out, _ = self._invoke(argv, mc)
                self.assertEqual(rc, 2)
                self.assertEqual(json.loads(out)["error"]["type"], "high_risk_blocked")

    def test_security_redirect_url_dry_run(self):
        mc = MagicMock()
        mc.__enter__.return_value = mc
        mc.get_safe_setting.return_value = {"redirectURL": ["https://a.example.com/cb"]}
        mc.update_safe_setting.return_value = {
            "dry_run": True,
            "method": "POST",
            "path": "/developers/v1/safe_setting/update/cli_test",
            "body": {"redirectURL": ["https://a.example.com/cb", "https://b.example.com/cb"]},
        }
        rc, out, _ = self._invoke(
            ["security", "redirect-url", "cli_test", "--add", "https://b.example.com/cb", "--dry-run", "--json"],
            mc,
        )
        self.assertEqual(rc, 0)
        body = json.loads(out)
        self.assertEqual(body["data"]["diff"]["added"], ["https://b.example.com/cb"])

    def test_new_cli_commands_and_guards(self):
        mc = MagicMock()
        mc.__enter__.return_value = mc

        # bootstrap-bot --list-presets works offline without client
        rc, out, _ = self._invoke(["bootstrap-bot", "--list-presets", "--json"], mc)
        self.assertEqual(rc, 0)
        presets = json.loads(out)["data"]
        self.assertTrue(any(p["name"] == "card-agent" for p in presets))

        # version ship --commit without --yes blocked with exit code 2
        rc2, out2, _ = self._invoke(
            ["version", "ship", "cli_test", "--changelog", "release", "--commit", "--json"], mc
        )
        self.assertEqual(rc2, 2)
        self.assertEqual(json.loads(out2)["error"]["type"], "high_risk_blocked")

        # role remove without --yes blocked with exit code 2
        rc3, out3, _ = self._invoke(
            ["role", "remove", "cli_test", "--user-id", "7001", "--json"], mc
        )
        self.assertEqual(rc3, 2)

        # config apply --prune without --yes blocked with exit code 2
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "cfg.json"
            cfg_file.write_text('{"schema_version": 1}', encoding="utf-8")
            rc4, out4, _ = self._invoke(
                ["config", "apply", "cli_test", "-f", str(cfg_file), "--prune", "--json"], mc
            )
            self.assertEqual(rc4, 2)

        # Default app context fallback via LARKX_DEV_APP_ID
        mc.get_web.return_value = {"status": True, "pcURL": "https://pc.example.com", "mobileURL": "", "is_open_in_lark": 1}
        with patch.dict(os.environ, {"LARKX_DEV_APP_ID": "cli_from_env"}):
            rc5, out5, _ = self._invoke(["web", "get", "--json"], mc)
            self.assertEqual(rc5, 0)
            self.assertEqual(json.loads(out5)["data"]["app_id"], "cli_from_env")

        # Blocking fix #1: config apply disabling an ACTUALLY-ENABLED robot/web requires --yes,
        # while unchanged enabled=false does NOT false-positive block.
        mc.get_app.return_value = {"name": "demo", "desc": "d", "primaryLang": "zh_cn", "i18n": {}}
        mc.get_robot.return_value = {"enable": True, "cardCallbackMode": 4, "cardRequestUrl": ""}
        mc.get_web.return_value = {"status": False, "pcURL": "", "mobileURL": "", "is_open_in_lark": 0}
        mc.get_applied_scopes.return_value = []
        mc.get_event.return_value = {"eventMode": 4, "events": [], "verificationUrl": ""}
        mc.get_callback.return_value = {"callbackMode": 4, "callbacks": [], "verificationUrl": ""}
        mc.get_safe_setting.return_value = {
            "allowRefreshToken": True,
            "redirectURL": [],
            "ipWhiteList": [],
            "safeWebURL": [],
            "safeServerDomain": [],
            "gadgetSafeURL": [],
            "schemaURL": [],
        }
        mc.get_contact_range.return_value = {"equalToVisible": True, "contactRangeDetail": {"isAll": 1}}
        mc.get_online_visible.return_value = {"whiteList": {"isAll": 1}, "blackList": {"isAll": 0}}
        with tempfile.TemporaryDirectory() as tmp:
            disable_cfg = Path(tmp) / "disable.json"
            disable_cfg.write_text(
                '{"schema_version": 1, "robot": {"enabled": false}}',
                encoding="utf-8",
            )
            rc6, out6, _ = self._invoke(
                ["config", "apply", "cli_test", "-f", str(disable_cfg), "--json"], mc
            )
            self.assertEqual(rc6, 2)
            self.assertEqual(json.loads(out6)["error"]["type"], "high_risk_blocked")

            # Unchanged web.enabled=false should NOT false-positive block
            unchanged_cfg = Path(tmp) / "unchanged.json"
            unchanged_cfg.write_text(
                '{"schema_version": 1, "web": {"enabled": false}}',
                encoding="utf-8",
            )
            rc7, out7, _ = self._invoke(
                ["config", "apply", "cli_test", "-f", str(unchanged_cfg), "--json"], mc
            )
            self.assertEqual(rc7, 0)
            self.assertFalse(json.loads(out7)["data"]["diff"]["has_changes"])

    def test_blocking_fixes_url_redaction_and_additive_contact_range(self):
        from larkx.developer.manifest import apply_app_config, export_app_config
        from larkx.developer.safety import sanitize_url_credentials

        # Blocking fix #3: URL credentials and sensitive query params are redacted on export
        self.assertEqual(
            sanitize_url_credentials("https://u:p@hooks.example.com/cb?token=CANARY&ok=1"),
            "https://hooks.example.com/cb?token=%3CREDACTED%3E&ok=1",
        )
        mc = MagicMock()
        mc.get_app.return_value = {"name": "demo", "desc": "d", "primaryLang": "zh_cn", "i18n": {}}
        mc.get_robot.return_value = {
            "enable": True,
            "cardCallbackMode": 1,
            "cardRequestUrl": "https://card.example.com/hook?secret=TOPSECRET",
        }
        mc.get_web.return_value = {"status": False, "pcURL": "", "mobileURL": "", "is_open_in_lark": 0}
        mc.get_applied_scopes.return_value = []
        mc.get_event.return_value = {
            "eventMode": 1,
            "events": [],
            "verificationUrl": "https://ev.example.com/in?token=CANARY",
        }
        mc.get_callback.return_value = {"callbackMode": 4, "callbacks": [], "verificationUrl": ""}
        mc.get_safe_setting.return_value = {
            "allowRefreshToken": True,
            "redirectURL": ["https://auth.example.com/cb?api_key=MYKEY"],
            "ipWhiteList": [],
            "safeWebURL": [],
            "safeServerDomain": [],
            "gadgetSafeURL": [],
            "schemaURL": [],
        }
        mc.get_contact_range.return_value = {
            "equalToVisible": False,
            "contactRangeDetail": {"isAll": 0, "members": ["a", "b"], "departments": [], "groups": []},
        }
        mc.get_online_visible.return_value = {"whiteList": {"isAll": 0}, "blackList": {"isAll": 0}}

        exported = export_app_config(mc, "cli_test")
        dumped = json.dumps(exported)
        self.assertNotIn("CANARY", dumped)
        self.assertNotIn("TOPSECRET", dumped)
        self.assertNotIn("MYKEY", dumped)

        # Blocking fix #2: additive apply (prune=False) never removes contact_range members
        res_add = apply_app_config(
            mc,
            "cli_test",
            {"schema_version": 1, "contact_range": {"detail": {"members": ["a"]}}},
            dry_run=False,
            prune=False,
        )
        mc.update_contact_range.assert_not_called()
        self.assertEqual(res_add["skipped_removals"]["contact_range"]["detail.members"], ["b"])

        # With prune=True, removal is executed
        res_prune = apply_app_config(
            mc,
            "cli_test",
            {"schema_version": 1, "contact_range": {"detail": {"members": ["a"]}}},
            dry_run=False,
            prune=True,
        )
        mc.update_contact_range.assert_called_once()
        self.assertEqual(
            mc.update_contact_range.call_args.kwargs["contact_range_suggest"]["members"],
            ["a"],
        )
        self.assertEqual(res_prune["skipped_removals"], {})


if __name__ == "__main__":
    unittest.main()

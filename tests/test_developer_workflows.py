"""Offline developer workflow and manifest contract tests."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from larkx.developer.client import DeveloperClient, DeveloperError
from larkx.developer.context import (
    clear_default_app_id,
    get_default_app_id,
    load_context,
    resolve_app_id,
    set_default_app_id,
)
from larkx.developer.manifest import apply_app_config, diff_app_config, export_app_config
from larkx.developer.workflows import (
    PRESETS,
    add_events_with_scopes,
    bootstrap_bot,
    list_presets,
    ship_version,
)

APP = "cli_test"


class ContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "data" / "dev_context.json"
        env = patch.dict(os.environ, LARKX_DEV_APP_ID="")
        env.start()
        self.addCleanup(env.stop)

    def test_round_trip_and_priority(self):
        self.assertEqual(load_context(self.path), {})
        saved = set_default_app_id(APP, label="测试", path=self.path)
        self.assertEqual(saved, json.loads(self.path.read_text(encoding="utf-8")))
        self.assertEqual(saved["label"], "测试")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(get_default_app_id(self.path), APP)
        os.environ["LARKX_DEV_APP_ID"] = "cli_example"
        self.assertEqual(resolve_app_id(None, path=self.path), "cli_example")
        self.assertEqual(resolve_app_id(APP, path=self.path), APP)
        self.assertTrue(clear_default_app_id(self.path))
        self.assertFalse(clear_default_app_id(self.path))
        self.assertEqual(get_default_app_id(self.path), "cli_example")

    def test_failed_atomic_replace_preserves_context(self):
        set_default_app_id(APP, path=self.path)
        with patch("os.replace", side_effect=OSError("failed")), self.assertRaises(OSError):
            set_default_app_id("cli_example", path=self.path)
        self.assertEqual(get_default_app_id(self.path), APP)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_missing_or_corrupt(self):
        self.path.parent.mkdir()
        for raw in (b"{", b"[]", b"null", b"\xff"):
            self.path.write_bytes(raw)
            self.assertEqual(load_context(self.path), {})
            with self.assertRaisesRegex(ValueError, "未指定 app_id.*lark-dev use"):
                resolve_app_id(None, path=self.path)

    def test_reject_invalid_ids(self):
        with self.assertRaises(ValueError):
            set_default_app_id("../invalid", path=self.path)
        self.assertFalse(self.path.exists())
        set_default_app_id(APP, path=self.path)
        for explicit in ("", "../invalid"):
            with self.assertRaises(ValueError):
                resolve_app_id(explicit, path=self.path)
        os.environ["LARKX_DEV_APP_ID"] = "bad/id"
        with self.assertRaises(ValueError):
            resolve_app_id(None, path=self.path)


def configured_client():
    """Use the real request builders and scope resolver, with offline reads and transport."""
    client = DeveloperClient(cookies={"session": "test"})
    client.session.request = Mock(side_effect=AssertionError("unexpected network write"))
    client.session.get = Mock(side_effect=AssertionError("unexpected network read"))
    client.get_app = Mock(return_value={
        "primaryLang": "en_us", "i18n": {"en_us": {"name": "Demo", "description": "Test"}},
        "app_secret": "secret-value", "ability": ["web", "bot"], "pcDefaultAbility": "web",
    })
    client.get_robot = Mock(return_value={"enable": True, "cardCallbackMode": 2})
    client.get_web = Mock(return_value={"status": True, "pcURL": "https://example.com", "is_open_in_lark": 1})
    client.get_all_scopes = Mock(return_value=[
        {"id": "1", "name": "a", "scopeType": [2]},
        {"id": "2", "name": "b", "scopeType": [1, 2]},
        {"id": "3", "name": "c", "scopeType": [1]},
        {"id": "4", "name": "d", "scopeType": [2]},
    ])
    client.get_applied_scopes = Mock(return_value=[
        {"id": "2", "name": "b", "scopeIdentityType": 2, "status": 1},
        {"id": "1", "name": "a", "scopeIdentityType": 2, "status": 5},
        {"id": "1", "name": "a", "scopeIdentityType": 2, "status": 5},
        {"id": "3", "name": "c", "scopeIdentityType": 1, "status": 3},
        *[{"id": "4", "name": "d", "scopeIdentityType": 2, "status": s} for s in (0, 2, 4)],
    ])
    client.get_event = Mock(return_value={
        "eventMode": 4, "events": ["y", "x", "y"], "verificationToken": "token-value",
        "encryptKey": "key-value",
    })
    client.get_callback = Mock(return_value={"callbackMode": 1, "callbacks": ["y", "x", "x"]})
    client.get_safe_setting = Mock(return_value={
        "redirectURL": ["https://z.example.com", "https://a.example.com"],
        "ipWhiteList": ["192.0.2.1"], "allowRefreshToken": True, "extra": "private",
    })
    client.get_contact_range = Mock(return_value={"equalToVisible": False, "detail": {"members": ["m"]}})
    client.get_online_visible = Mock(return_value={
        "whiteList": {"members": [{"id": "z", "name": "private"}, {"id": "a"}]},
        "blackList": {"groups": [{"id": "g"}]},
    })
    return client


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.client = configured_client()
        self.current = export_app_config(self.client, APP)
        self.desired = {
            "base": {"name": "New"},
            "robot": {"enabled": False, "card_callback_mode": "webhook",
                      "card_request_url": "https://example.com/card"},
            "web": {"mobile_url": "https://example.com/mobile"},
            "scopes": {"app": ["b", "d"], "user": ["b"]},
            "event": {"mode": "webhook", "events": ["x", "z"], "verification_url": "https://example.com/e"},
            "callback": {"mode": "websocket", "callbacks": ["x", "z"]},
            "security": {"allowRefreshToken": False, "redirectURL": ["https://b.example.com"],
                         "ipWhiteList": []},
            "contact_range": {"equalToVisible": True, "detail": {"members": ["new"]}},
        }

    def test_export_allowlist_and_order(self):
        config = self.current
        encoded = json.dumps(config)
        for forbidden in ("app_secret", "verificationToken", "encryptKey", "secret-value",
                          "token-value", "key-value", "private"):
            self.assertNotIn(forbidden, encoded)
        self.assertEqual(config["schema_version"], 1)
        self.assertEqual(config["source_app_id"], APP)
        self.assertEqual(config["base"], {"name": "Demo", "desc": "Test", "primary_lang": "en_us"})
        self.assertEqual(config["robot"]["card_callback_mode"], "cloud_function")
        self.assertEqual(config["web"]["pc_url"], "https://example.com")
        self.assertEqual(config["scopes"], {"app": ["a", "b"], "user": ["c"]})
        self.assertEqual(config["event"]["events"], ["x", "y"])
        self.assertEqual(config["callback"]["callbacks"], ["x", "y"])
        self.assertEqual(config["security"]["redirectURL"], ["https://a.example.com", "https://z.example.com"])
        self.assertEqual(config["contact_range"]["detail"]["members"], ["m"])
        self.assertEqual(config["visibility"]["whiteList"]["members"], ["a", "z"])
        self.assertEqual(config["visibility"]["blackList"]["groups"], ["g"])

    def test_diff(self):
        diff = diff_app_config(self.current, self.desired)
        self.assertTrue(diff["has_changes"])
        changes = diff["changes"]
        self.assertEqual(set(changes), set(self.desired))
        self.assertEqual(changes["base"], {"name": {"from": "Demo", "to": "New"}})
        self.assertEqual(changes["robot"]["enabled"], {"from": True, "to": False})
        self.assertEqual(changes["web"]["mobile_url"]["from"], "")
        self.assertEqual(changes["scopes"]["app"], {"added": ["d"], "removed": ["a"]})
        self.assertEqual(changes["scopes"]["user"], {"added": ["b"], "removed": ["c"]})
        self.assertEqual(changes["event"]["mode"]["to"], "webhook")
        self.assertEqual(changes["event"]["verification_url"]["from"], "")
        self.assertEqual(changes["callback"]["callbacks"], {"added": ["z"], "removed": ["y"]})
        self.assertEqual(changes["security"]["ipWhiteList"], {"added": [], "removed": ["192.0.2.1"], "next": []})
        self.assertEqual(changes["security"]["allowRefreshToken"], {"from": True, "to": False})
        self.assertEqual(changes["contact_range"]["detail"]["to"]["members"], ["new"])

    def test_partial_and_idempotent(self):
        for desired in (self.current, {}, {"event": {"events": ["y", "x", "x"]}}):
            result = apply_app_config(self.client, APP, desired, prune=True)
            self.assertEqual(result["diff"], {"has_changes": False, "changes": {}})
            self.assertEqual(result["actions"], [])
        self.assertFalse(diff_app_config(self.current, self.desired, sections=set())["has_changes"])
        self.assertEqual(set(diff_app_config(self.current, self.desired, sections={"event"})["changes"]), {"event"})

    def test_additive(self):
        self.client.request = Mock(return_value={})
        result = apply_app_config(self.client, APP, self.desired)
        calls = self.client.request.call_args_list
        self.assertTrue(all(c.kwargs["dry_run"] is False for c in calls))
        bodies = {c.args[1]: c.kwargs["body"] for c in calls}
        self.assertFalse(any(c.kwargs["body"].get("operation") == "del" for c in calls))
        self.assertEqual(bodies[f"/v1/scope/update/{APP}"]["appScopeIDs"], ["4"])
        self.assertEqual(bodies[f"/v1/scope/update/{APP}"]["userScopeIDs"], ["2"])
        self.assertEqual(bodies[f"/v1/event/update/{APP}"]["events"], ["z"])
        self.assertEqual(bodies[f"/v1/callback/update/{APP}"]["callbacks"], ["z"])
        self.assertEqual(bodies[f"/v1/safe_setting/update/{APP}"], {
            "allowRefreshToken": False,
            "redirectURL": ["https://a.example.com", "https://b.example.com", "https://z.example.com"],
        })
        self.assertEqual(bodies[f"/v1/web/update/{APP}"]["pcURL"], "https://example.com")
        self.assertTrue(bodies[f"/v1/contact_range/update/{APP}"]["equalToVisible"])
        self.assertEqual(
            bodies[f"/v1/contact_range/update/{APP}"]["contactRangeSuggest"]["members"],
            ["m", "new"],
        )
        self.assertEqual(bodies[f"/v1/event/check_url/{APP}"]["verificationToken"], "token-value")
        self.assertEqual(
            set(result["skipped_removals"]),
            {"scopes", "event", "callback", "security", "contact_range"},
        )
        self.assertEqual(result["skipped_removals"]["security"]["ipWhiteList"], ["192.0.2.1"])
        self.assertEqual({a["section"] for a in result["actions"]}, set(self.desired))

    def test_skipped_removals_alone_do_not_write(self):
        desired = {"security": {"redirectURL": []}, "event": {"events": []}, "scopes": {"user": []}}
        result = apply_app_config(self.client, APP, desired)
        self.assertEqual(result["actions"], [])
        self.assertEqual(result["skipped_removals"]["scopes"], {"user": ["c"]})

    def test_prune_and_filter(self):
        self.client.request = Mock(return_value={})
        sections = {"scopes", "event", "callback", "security"}
        result = apply_app_config(self.client, APP, self.desired, prune=True, sections=sections)
        deletes = {c.args[1]: c.kwargs["body"] for c in self.client.request.call_args_list
                   if c.kwargs["body"].get("operation") == "del"}
        self.assertEqual(deletes[f"/v1/scope/update/{APP}"]["appScopeIDs"], ["1"])
        self.assertEqual(deletes[f"/v1/scope/update/{APP}"]["userScopeIDs"], ["3"])
        self.assertEqual(deletes[f"/v1/event/update/{APP}"]["events"], ["y"])
        self.assertEqual(deletes[f"/v1/callback/update/{APP}"]["callbacks"], ["y"])
        self.assertEqual(result["skipped_removals"], {})
        self.assertEqual({a["section"] for a in result["actions"]}, sections)
        self.client.request.assert_any_call(
            "POST", f"/v1/safe_setting/update/{APP}",
            body=self.desired["security"], write=True, dry_run=False,
        )

    def test_partial_contact_range_preserves_omitted_members(self):
        desired = {"contact_range": {"detail": {"groups": ["g"]}}}
        result = apply_app_config(self.client, APP, desired, dry_run=True)
        self.assertEqual(len(result["actions"]), 1)
        action = result["actions"][0]
        self.assertEqual(action["action"], "update_contact_range")
        detail = action["result"]["body"]["contactRangeSuggest"]
        self.assertEqual(detail["members"], ["m"])
        self.assertEqual(detail["groups"], ["g"])

    def test_dry_run_real_client_previews(self):
        self.desired["callback"]["verification_url"] = "https://example.com/c"
        result = apply_app_config(self.client, APP, self.desired, dry_run=True, prune=True)
        self.assertTrue(result["actions"])
        self.assertTrue(all(action["result"]["dry_run"] for action in result["actions"]))
        self.assertNotIn("token-value", json.dumps(result))
        self.assertNotIn("key-value", json.dumps(result))
        self.client.session.request.assert_not_called()
        self.client.session.get.assert_not_called()

    def test_invalid_manifest_rejected_before_writes(self):
        for bad in ({"schema_version": 2}, {"event": {"mode": "invalid"}},
                    {"security": {"redirectURL": None}}, {"scopes": {"app": "a"}},
                    {"contact_range": {"detail": {"members": "bad"}}},
                    {"robot": {"enabled": "false"}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                apply_app_config(self.client, APP, {"base": {"name": "New"}, **bad}, prune=True)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.client = configured_client()
        self.client.get_version_diff = Mock(return_value={"ChangeScope": {}})
        self.client.list_versions = Mock(return_value={"versions": [{"appVersion": "1.0.9"}, {"appVersion": "1.0.10"}]})
        self.client.get_version = Mock(return_value={"versionStatus": 1})
        self.client.get_all_events = Mock(return_value=[
            {"id": "x", "relyScopes": [{"name": "a", "id": "1", "scopeType": [2]}]},
            {"id": "y", "relyScopes": [
                {"name": "b", "id": "2", "scopeType": [1]},
                {"name": "d", "id": "4", "scopeType": [2]},
                {"name": "d", "id": "4", "scopeType": [2]},
            ]},
        ])

    def test_rely_scopes_by_identity_before_events(self):
        self.client.request = Mock(return_value={})
        result = add_events_with_scopes(self.client, APP, ["x", "y"], mode="webhook")
        self.assertEqual(sorted(result["missing_scopes"]), ["b", "d"])
        scope, event = self.client.request.call_args_list
        self.assertEqual(scope.kwargs["body"]["appScopeIDs"], ["4"])
        self.assertEqual(scope.kwargs["body"]["userScopeIDs"], ["2"])
        self.assertEqual(event.kwargs["body"]["eventMode"], 1)
        self.assertEqual(event.kwargs["body"]["events"], ["x", "y"])
        self.assertEqual(event.kwargs["body"]["operation"], "add")

    def test_rely_scopes_already_applied(self):
        result = add_events_with_scopes(self.client, APP, ["x"], dry_run=True)
        self.assertEqual(result["missing_scopes"], [])
        self.assertIsNone(result["scope_result"])
        self.client.get_all_scopes.assert_not_called()
        self.assertEqual(result["event_result"]["body"]["eventMode"], 4)

    def test_rely_scopes_dry_run(self):
        result = add_events_with_scopes(self.client, APP, ["y"], dry_run=True)
        self.assertTrue(result["scope_result"]["dry_run"])
        self.assertTrue(result["event_result"]["dry_run"])

    def test_missing_scope_type_uses_catalog_identity(self):
        self.client.get_applied_scopes.return_value = []
        self.client.get_all_events.return_value = [{"id": "x", "relyScopes": [{"name": "c", "id": "3"}]}]
        result = add_events_with_scopes(self.client, APP, ["x"], dry_run=True)
        self.assertEqual(result["scope_result"]["body"]["userScopeIDs"], ["3"])
        self.assertEqual(result["scope_result"]["body"]["appScopeIDs"], [])

    def test_invalid_event_does_not_grant_scopes(self):
        with self.assertRaises(ValueError):
            add_events_with_scopes(self.client, APP, ["y", "unknown"])
        self.client.get_all_scopes.assert_not_called()

    def test_presets_and_offline_bootstrap(self):
        self.assertEqual({p["name"] for p in list_presets()}, {"im-bot", "card-agent", "web-sso", "full-agent"})
        for preset, config in PRESETS.items():
            with self.subTest(preset=preset):
                result = bootstrap_bot(self.client, name="Demo", desc="Sample", preset=preset, dry_run=True)
                self.assertEqual(result["app_id"], "<new_app_id>")
                steps = result["steps"]
                self.assertEqual(steps[0]["step"], "create_app")
                self.assertEqual(steps[-1]["step"], "create_version")
                self.assertTrue(all(s["result"]["dry_run"] for s in steps))
                self.assertIn("<new_app_id>", steps[-1]["result"]["path"])
                self.assertFalse(steps[-1]["result"]["body"]["autoPublish"])
                self.assertEqual("switch_robot" in [s["step"] for s in steps], config["robot"])
                self.assertEqual("update_web" in [s["step"] for s in steps], config["web"])
        self.client.get_all_scopes.assert_not_called()
        self.client.session.request.assert_not_called()
        self.client.session.get.assert_not_called()

    def test_bootstrap_live_sequence(self):
        client = Mock(spec=DeveloperClient)
        client.create_app.return_value = {"ClientID": APP, "app_secret": "secret-value"}
        client.resolve_scope_ids.return_value = {"appScopeIDs": ["1"], "userScopeIDs": []}
        client.create_version.return_value = {"versionId": "23"}
        result = bootstrap_bot(client, name="Demo", desc="Sample", preset="card-agent")
        self.assertEqual(result["app_id"], APP)
        self.assertNotIn("secret-value", str(result))
        self.assertEqual([c[0] for c in client.method_calls], [
            "create_app", "switch_robot", "resolve_scope_ids", "update_scopes", "switch_event_mode",
            "switch_callback_mode", "update_events", "update_callbacks", "create_version",
        ])
        self.assertEqual(client.update_callbacks.call_args.kwargs["callbacks"], ["card.action.trigger"])
        self.assertEqual(client.create_version.call_args.args, (APP,))
        self.assertIs(client.create_version.call_args.kwargs["auto_publish"], False)
        client.commit_version.assert_not_called()

    def test_bootstrap_validates_before_creation(self):
        client = Mock(spec=DeveloperClient)
        for args in ({"preset": "unknown"}, {"version": "bad"}):
            with self.assertRaises(ValueError):
                bootstrap_bot(client, name="Demo", desc="Sample", **args)
        client.create_app.assert_not_called()

    def test_bootstrap_missing_app_id_stops(self):
        client = Mock(spec=DeveloperClient)
        client.create_app.return_value = {}
        with self.assertRaises(DeveloperError):
            bootstrap_bot(client, name="Demo", desc="Sample")
        client.switch_robot.assert_not_called()

    def test_ship_draft_only(self):
        self.client.request = Mock(return_value={"versionId": "23"})
        result = ship_version(self.client, APP, changelog="Update")
        self.assertEqual(result["version"], "1.0.11")
        self.assertEqual(result["version_id"], "23")
        self.client.get_version_diff.assert_called_once_with(APP)
        self.client.request.assert_called_once()
        body = self.client.request.call_args.kwargs["body"]
        self.assertFalse(body["autoPublish"])
        self.assertEqual(body["pcDefaultAbility"], "web")
        self.assertEqual(body["mobileDefaultAbility"], "bot")
        self.assertEqual(body["visibleSuggest"]["members"], ["z", "a"])
        self.assertEqual(body["blackVisibleSuggest"]["groups"], ["g"])
        self.client.get_version.assert_not_called()

    def test_ship_commit_reads_actual_status(self):
        for code, status in ((1, "under_audit"), (2, "published"), (3, "rejected")):
            with self.subTest(status=status):
                client = Mock(spec=DeveloperClient)
                client.get_version_diff.return_value = {}
                client.get_app.return_value = {}
                client.create_version.return_value = {"versionId": 23}
                client.get_version.return_value = {"versionStatus": code}
                result = ship_version(client, APP, version="2.0.0", changelog="Update", commit=True,
                                      visible_override={"members": ["m"]})
                self.assertEqual(client.method_calls[0], call.get_version_diff(APP))
                client.get_online_visible.assert_not_called()
                client.list_versions.assert_not_called()
                self.assertEqual(client.create_version.call_args.kwargs["visible_suggest"]["members"], ["m"])
                client.commit_version.assert_called_once_with(APP, "23", dry_run=False)
                client.get_version.assert_called_once_with(APP, "23")
                self.assertEqual(result["status"], status)

    def test_ship_commit_dry_run(self):
        result = ship_version(self.client, APP, changelog="Update", commit=True, dry_run=True)
        self.assertEqual(result["version_id"], "<new_version_id>")
        self.assertIn("<new_version_id>", result["commit_result"]["path"])
        self.assertTrue(result["commit_result"]["dry_run"])
        self.client.get_version.assert_not_called()
        self.client.session.request.assert_not_called()

    def test_ship_without_status_check(self):
        self.client.request = Mock(side_effect=[{"versionId": "23"}, {}])
        result = ship_version(self.client, APP, changelog="Update", commit=True, check_status=False)
        self.assertEqual(self.client.request.call_count, 2)
        self.client.get_version.assert_not_called()
        self.assertNotEqual(result.get("status"), "published")

    def test_invalid_commit_flag_rejected(self):
        with self.assertRaises(ValueError):
            ship_version(self.client, APP, changelog="Update", commit="false")

    def test_ship_missing_version_id_never_commits(self):
        self.client.request = Mock(return_value={})
        with self.assertRaises(DeveloperError):
            ship_version(self.client, APP, changelog="Update", commit=True)
        self.client.request.assert_called_once()


if __name__ == "__main__":
    unittest.main()

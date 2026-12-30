"""Portable developer configuration. Online visibility is exported for version creation only."""

from __future__ import annotations

from .client import DeveloperClient
from .constants import (
    CALLBACK_MODE_TO_NAME,
    EVENT_MODE_TO_NAME,
    IDENTITY_TO_NAME,
    NAME_TO_CALLBACK_MODE,
    NAME_TO_EVENT_MODE,
    ROBOT_CARD_MODE_TO_NAME,
    SAFE_SETTING_LIST_FIELDS,
)
from .safety import compute_list_mutation, normalize_visible_range, sanitize_url_credentials, validate_id

MANIFEST_SCHEMA_VERSION = 1

_CARD_MODES = {name: code for code, name in ROBOT_CARD_MODE_TO_NAME.items()}
_FIELDS = {
    "base": {"name": str, "desc": str, "primary_lang": str},
    "robot": {"enabled": bool, "card_callback_mode": str, "card_request_url": str},
    "web": {"enabled": bool, "pc_url": str, "mobile_url": str, "is_open_in_lark": int},
    "scopes": {"app": list, "user": list},
    "event": {"mode": str, "events": list, "verification_url": str},
    "callback": {"mode": str, "callbacks": list, "verification_url": str},
    "security": {"allowRefreshToken": bool, **dict.fromkeys(SAFE_SETTING_LIST_FIELDS, list)},
    "contact_range": {"equalToVisible": bool, "detail": dict},
}
_MODES = {
    ("robot", "card_callback_mode"): _CARD_MODES,
    ("event", "mode"): NAME_TO_EVENT_MODE,
    ("callback", "mode"): NAME_TO_CALLBACK_MODE,
}


def _strings(values: list) -> list[str]:
    if not isinstance(values, list) or any(not isinstance(x, str) or not x.strip() for x in values):
        raise ValueError("配置项必须是非空字符串组成的列表")
    return sorted({x.strip() for x in values})


def _visible(raw: dict | None) -> dict:
    result = normalize_visible_range(raw)
    for key in ("members", "departments", "groups"):
        result[key] = sorted(set(result[key]))
    return result


def active_scopes(items: list[dict]) -> list[dict]:
    """Exclude disabled scopes and pending removals from the intended configuration."""
    return [s for s in items if s.get("status") not in (0, 2, 4)]


def resolve_scopes(client: DeveloperClient, app_id: str, app: list[str], user: list[str]) -> dict:
    """Resolve each identity independently, even for a name supported by both."""
    return {
        "app_scope_ids": client.resolve_scope_ids(app_id, app, identity="app")["appScopeIDs"] if app else [],
        "user_scope_ids": client.resolve_scope_ids(app_id, user, identity="user")["userScopeIDs"] if user else [],
    }


def export_app_config(client: DeveloperClient, app_id: str) -> dict:
    """Project only known portable fields. Never copy entire console responses."""
    validate_id(app_id, "app_id")
    app = client.get_app(app_id)
    robot = client.get_robot(app_id)
    web = client.get_web(app_id)
    scopes = active_scopes(client.get_applied_scopes(app_id))
    event = client.get_event(app_id)
    callback = client.get_callback(app_id)
    security = client.get_safe_setting(app_id)
    contact = client.get_contact_range(app_id)
    visible = client.get_online_visible(app_id)
    lang = app.get("primaryLang") or "zh_cn"
    localized = (app.get("i18n") or {}).get(lang) or {}
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "source_app_id": app_id,
        "base": {
            "name": app.get("name") or localized.get("name") or "",
            "desc": app.get("desc") or localized.get("description") or "",
            "primary_lang": lang,
        },
        "robot": {
            "enabled": bool(robot.get("enable")),
            "card_callback_mode": ROBOT_CARD_MODE_TO_NAME.get(robot.get("cardCallbackMode"), "unset"),
            "card_request_url": sanitize_url_credentials(robot.get("cardRequestUrl") or ""),
        },
        "web": {
            "enabled": bool(web.get("status")),
            "pc_url": sanitize_url_credentials(web.get("pcURL") or ""),
            "mobile_url": sanitize_url_credentials(web.get("mobileURL") or ""),
            "is_open_in_lark": int(web.get("is_open_in_lark") or 0),
        },
        "scopes": {
            identity: _strings([s["name"] for s in scopes if s.get("name") and s.get("scopeIdentityType") == code])
            for code, identity in IDENTITY_TO_NAME.items()
        },
        "event": {
            "mode": EVENT_MODE_TO_NAME.get(event.get("eventMode"), "websocket"),
            "events": _strings(event.get("events") or []),
            "verification_url": sanitize_url_credentials(event.get("verificationUrl") or ""),
        },
        "callback": {
            "mode": CALLBACK_MODE_TO_NAME.get(callback.get("callbackMode"), "websocket"),
            "callbacks": _strings(callback.get("callbacks") or []),
            "verification_url": sanitize_url_credentials(callback.get("verificationUrl") or ""),
        },
        "security": {
            "allowRefreshToken": bool(security.get("allowRefreshToken")),
            **{
                key: _strings(
                    [sanitize_url_credentials(u) for u in (security.get(key) or [])]
                    if key in ("redirectURL", "safeWebURL", "schemaURL")
                    else (security.get(key) or [])
                )
                for key in SAFE_SETTING_LIST_FIELDS
            },
        },
        "contact_range": {
            "equalToVisible": bool(contact.get("equalToVisible")),
            "detail": _visible(
                contact.get("contactRangeDetail")
                or contact.get("detail")
                or contact.get("contactRange")
                or contact
            ),
        },
        "visibility": {
            "whiteList": _visible(visible.get("whiteList") or visible),
            "blackList": _visible(visible.get("blackList")),
        },
    }


def _merge_contact_detail(current: dict, desired: dict) -> dict:
    detail = current.copy()
    for field, value in desired.items():
        if field == "isAll" and value in (0, 1):
            detail[field] = int(value)
        elif field in ("members", "departments", "groups"):
            detail[field] = _strings(value)
        else:
            raise ValueError(f"contact_range.detail.{field} 配置值无效")
    return detail


def diff_app_config(current: dict, desired: dict, *, sections: set[str] | None = None) -> dict:
    """Compare only explicitly supplied fields. An omitted list never requests removal."""
    if not isinstance(desired, dict):
        raise ValueError("应用配置必须是对象")
    version = desired.get("schema_version", MANIFEST_SCHEMA_VERSION)
    if type(version) is not int or version != MANIFEST_SCHEMA_VERSION:
        raise ValueError("应用配置 schema_version 无效")
    changes = {}
    for section, fields in _FIELDS.items():
        if section not in desired or (sections is not None and section not in sections):
            continue
        before, after = current.get(section, {}), desired[section]
        if not isinstance(after, dict):
            raise ValueError(f"{section} 必须是对象")
        delta = {}
        for key, kind in fields.items():
            if key not in after:
                continue
            old, new = before.get(key), after[key]
            modes = _MODES.get((section, key))
            if type(new) is not kind or (modes and new not in modes):
                raise ValueError(f"{section}.{key} 配置值无效")
            if kind is list:
                target, edits = compute_list_mutation(_strings(old or []), replace=_strings(new))
                if edits["added"] or edits["removed"]:
                    if section == "security":
                        edits["next"] = target
                    delta[key] = edits
            else:
                if kind is dict:
                    old = _visible(old)
                    new = _merge_contact_detail(old, new)
                if old != new:
                    delta[key] = {"from": old, "to": new}
        if delta:
            changes[section] = delta
    return {"has_changes": bool(changes), "changes": changes}


def apply_app_config(
    client: DeveloperClient,
    app_id: str,
    desired: dict,
    *,
    dry_run: bool = False,
    prune: bool = False,
    sections: set[str] | None = None,
    current: dict | None = None,
) -> dict:
    """Apply the diff in dependency order, retaining extra list entries unless pruning."""
    if type(prune) is not bool:
        raise ValueError("prune 必须是布尔值")
    current = current if current is not None else export_app_config(client, app_id)
    diff = diff_app_config(current, desired, sections=sections)
    changes = diff["changes"]
    actions = []
    skipped = {}

    def write(section: str, method: str, **kwargs):
        result = getattr(client, method)(app_id, dry_run=dry_run, **kwargs)
        actions.append({"section": section, "action": method, "result": result})

    for section, delta in changes.items():
        for key, edit in delta.items():
            if not prune and edit.get("removed"):
                skipped.setdefault(section, {})[key] = edit["removed"]

    # Resolve all permission names before making any changes to the target.
    scope_ops = {}
    operations = [("add", "added")]
    if prune:
        operations.append(("del", "removed"))
    for op, key in operations:
        scopes = changes.get("scopes", {})
        app = scopes.get("app", {}).get(key, [])
        user = scopes.get("user", {}).get(key, [])
        if app or user:
            scope_ops[op] = resolve_scopes(client, app_id, app, user)

    if "base" in changes:
        fields = {k: change["to"] for k, change in changes["base"].items()}
        if "primary_lang" in fields:
            fields["lang"] = fields.pop("primary_lang")
        write("base", "update_app_base", **fields)

    robot = changes.get("robot", {})
    if "enabled" in robot:
        write("robot", "switch_robot", enable=robot["enabled"]["to"])
    if "card_callback_mode" in robot:
        write("robot", "switch_robot_card_mode", callback_mode=_CARD_MODES[robot["card_callback_mode"]["to"]])
    if "card_request_url" in robot:
        write("robot", "check_robot_card_url", card_request_url=robot["card_request_url"]["to"])

    if "web" in changes:
        web = {**current["web"], **{k: v["to"] for k, v in changes["web"].items()}}
        write("web", "update_web", status=web.pop("enabled"), **web)

    if "add" in scope_ops:
        write("scopes", "update_scopes", operation="add", **scope_ops["add"])

    for section in ("event", "callback"):
        if section not in changes:
            continue
        delta = changes[section]
        mode = desired[section].get("mode", current[section]["mode"])
        mode_arg = {f"{section}_mode": _MODES[section, "mode"][mode]}
        if "mode" in delta:
            write(section, f"switch_{section}_mode", **mode_arg)
        if "verification_url" in delta:
            url = delta["verification_url"]["to"]
            if section == "event":
                # URL verification requires the target's credentials, never the source's.
                event = client.get_event(app_id)
                write(
                    section, "check_event_url", verification_url=url,
                    verification_token=event.get("verificationToken") or "",
                    encrypt_key=event.get("encryptKey") or None,
                )
            else:
                write(section, "update_callback_url", verification_url=url)
        plural = section + "s"
        for op, key in operations:
            items = delta.get(plural, {}).get(key)
            if items:
                write(section, f"update_{plural}", operation=op, **{plural: items}, **mode_arg)

    # Remove permissions only after their dependent subscriptions have been removed.
    if "del" in scope_ops:
        write("scopes", "update_scopes", operation="del", **scope_ops["del"])

    updates = {}
    for key, edit in changes.get("security", {}).items():
        if key == "allowRefreshToken":
            updates[key] = edit["to"]
        elif prune:
            updates[key] = edit["next"]
        elif edit["added"]:
            updates[key] = sorted(current["security"][key] + edit["added"])
    if updates:
        write("security", "update_safe_setting", updates=updates)

    if "contact_range" in changes:
        contact_delta = changes["contact_range"]
        contact_equal = (
            contact_delta["equalToVisible"]["to"]
            if "equalToVisible" in contact_delta
            else current["contact_range"]["equalToVisible"]
        )
        cur_detail = _visible(current["contact_range"]["detail"])
        next_detail = cur_detail.copy()
        detail_changed = "equalToVisible" in contact_delta
        if "detail" in contact_delta:
            desired_detail = contact_delta["detail"]["to"]
            if desired_detail["isAll"] != cur_detail["isAll"]:
                next_detail["isAll"] = desired_detail["isAll"]
                detail_changed = True
            for field in ("members", "departments", "groups"):
                target_list, edits = compute_list_mutation(cur_detail[field], replace=desired_detail[field])
                if not prune and edits["removed"]:
                    skipped.setdefault("contact_range", {})[f"detail.{field}"] = edits["removed"]
                if prune:
                    if edits["added"] or edits["removed"]:
                        next_detail[field] = target_list
                        detail_changed = True
                elif edits["added"]:
                    next_detail[field] = sorted(set(cur_detail[field]) | set(edits["added"]))
                    detail_changed = True
        if detail_changed:
            write(
                "contact_range",
                "update_contact_range",
                contact_range_suggest=next_detail,
                equal_to_visible=contact_equal,
            )

    return {
        "app_id": app_id,
        "dry_run": dry_run,
        "prune": prune,
        "diff": diff,
        "actions": actions,
        "skipped_removals": skipped,
    }

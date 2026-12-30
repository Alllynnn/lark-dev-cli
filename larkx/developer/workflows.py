"""Multi-step developer workflows with explicit draft and submit boundaries."""

from __future__ import annotations

from copy import deepcopy

from .client import DeveloperClient, DeveloperError
from .constants import (
    IDENTITY_APP,
    IDENTITY_USER,
    NAME_TO_CALLBACK_MODE,
    NAME_TO_EVENT_MODE,
    VERSION_STATUS_TO_NAME,
)
from .manifest import active_scopes, resolve_scopes
from .safety import normalize_visible_range, redact_data, suggest_next_version, validate_id, validate_semver


def _preset(description: str, *, robot: bool, cards: bool = False, web: bool = False) -> dict:
    return {
        "description": description,
        "robot": robot,
        "web": web,
        "scopes_app": [
            "im:message:send_as_bot",
            "im:message.p2p_msg:readonly",
            "im:message.group_at_msg:readonly",
        ] if robot else [],
        "scopes_user": ["contact:user.base:readonly"] if web else [],
        "event_mode": "websocket" if robot else None,
        "events": ["im.message.receive_v1"] if robot else [],
        "callback_mode": "websocket" if cards else None,
        "callbacks": ["card.action.trigger"] if cards else [],
    }


PRESETS = {
    "im-bot": _preset("接收私聊和群聊提及，并以机器人身份回复", robot=True),
    "card-agent": _preset("消息机器人与交互卡片回调", robot=True, cards=True),
    "web-sso": _preset("网页应用与用户基本信息授权", robot=False, web=True),
    "full-agent": _preset("消息机器人、交互卡片与网页应用", robot=True, cards=True, web=True),
}


def list_presets() -> list[dict]:
    return [{"name": name, **deepcopy(config)} for name, config in PRESETS.items()]


def add_events_with_scopes(
    client: DeveloperClient, app_id: str, events: list[str], *, mode: str | None = None, dry_run: bool = False
) -> dict:
    """Resolve required identities before requesting permissions or subscribing."""
    catalog = {item["id"]: item for item in client.get_all_events(app_id)}
    if not events or any(event not in catalog for event in events):
        raise ValueError("请指定有效的事件 ID")
    if mode is not None and mode not in NAME_TO_EVENT_MODE:
        raise ValueError(f"无效的事件订阅模式：{mode}")
    event_mode = NAME_TO_EVENT_MODE[mode] if mode else int(client.get_event(app_id).get("eventMode") or 4)

    applied = active_scopes(client.get_applied_scopes(app_id))
    missing = {IDENTITY_APP: [], IDENTITY_USER: [], None: []}
    for event in events:
        for scope in catalog[event].get("relyScopes") or []:
            name = scope.get("name") or str(scope.get("id") or "")
            if not name:
                raise ValueError(f"事件 {event} 的依赖权限缺少名称和 ID")
            supported = scope.get("scopeType") or []
            if isinstance(supported, int):
                supported = [supported]
            if any(
                (item.get("name") == name or (scope.get("id") and str(item.get("id")) == str(scope["id"])))
                and (not supported or item.get("scopeIdentityType") in (None, *supported))
                for item in applied
            ):
                continue
            identity = next((i for i in (IDENTITY_APP, IDENTITY_USER) if i in supported), None)
            if name not in missing[identity]:
                missing[identity].append(name)

    app, user = missing[IDENTITY_APP], missing[IDENTITY_USER]
    auto = [name for name in missing[None] if name not in app and name not in user]
    scope_result = None
    if app or user or auto:
        ids = resolve_scopes(client, app_id, app, user)
        if auto:
            # Some event catalogs omit scopeType. Let the full scope catalog choose the identity.
            resolved = client.resolve_scope_ids(app_id, auto, identity="auto")
            ids["app_scope_ids"].extend(resolved["appScopeIDs"])
            ids["user_scope_ids"].extend(resolved["userScopeIDs"])
        scope_result = client.update_scopes(app_id, operation="add", dry_run=dry_run, **ids)
    event_result = client.update_events(
        app_id, operation="add", events=events, event_mode=event_mode, dry_run=dry_run
    )
    return {
        "app_id": app_id,
        "events": events,
        "missing_scopes": app + user + auto,
        "scope_result": scope_result,
        "event_result": event_result,
        "dry_run": dry_run,
    }


def _preview_id(result: dict, placeholder: str) -> dict:
    """Restore display brackets after the client's path validation of a dry-run ID."""
    for key in ("url", "path"):
        if key in result:
            result[key] = result[key].rsplit("/", 1)[0] + "/" + placeholder
    return result


def bootstrap_bot(
    client: DeveloperClient,
    *,
    name: str,
    desc: str,
    preset: str = "im-bot",
    lang: str = "zh_cn",
    version: str = "1.0.0",
    changelog: str = "Initial release",
    dry_run: bool = False,
) -> dict:
    """Create an app and a draft. A preview needs neither an app ID nor a live scope catalog."""
    if preset not in PRESETS:
        raise ValueError(f"无效的应用预设：{preset}")
    version = validate_semver(version)
    config = PRESETS[preset]
    created = client.create_app(name=name, desc=desc, lang=lang, dry_run=dry_run)
    if dry_run:
        app_id = "<new_app_id>"
    else:
        app_id = created.get("ClientID") or created.get("appID") or created.get("clientID")
        if not app_id:
            raise DeveloperError("已创建应用但响应缺少应用 ID，请先检查应用列表")
        validate_id(app_id, "app_id")
    steps = [{"step": "create_app", "result": redact_data(created)}]

    def step(method: str, **kwargs):
        result = getattr(client, method)(app_id.strip("<>"), dry_run=dry_run, **kwargs)
        steps.append({"step": method, "result": _preview_id(result, app_id) if dry_run else result})

    if config["robot"]:
        step("switch_robot", enable=True)
    if config["web"]:
        step("update_web", status=True, pc_url="", mobile_url="", is_open_in_lark=0)

    app, user = config["scopes_app"], config["scopes_user"]
    if app or user:
        if dry_run:
            ids = {
                "app_scope_ids": [f"<app_scope_id:{s}>" for s in app],
                "user_scope_ids": [f"<user_scope_id:{s}>" for s in user],
            }
        else:
            ids = resolve_scopes(client, app_id, app, user)
        step("update_scopes", operation="add", **ids)

    if config["event_mode"]:
        event_mode = NAME_TO_EVENT_MODE[config["event_mode"]]
        step("switch_event_mode", event_mode=event_mode)
    if config["callback_mode"]:
        callback_mode = NAME_TO_CALLBACK_MODE[config["callback_mode"]]
        step("switch_callback_mode", callback_mode=callback_mode)
    if config["events"]:
        step("update_events", operation="add", events=config["events"], event_mode=event_mode)
    if config["callbacks"]:
        step("update_callbacks", operation="add", callbacks=config["callbacks"], callback_mode=callback_mode)
    step("create_version", app_version=version, change_log=changelog, auto_publish=False)
    return {"app_id": app_id, "preset": preset, "version": version, "steps": steps, "dry_run": dry_run}


def ship_version(
    client: DeveloperClient,
    app_id: str,
    *,
    version: str = "auto",
    changelog: str,
    remark: str = "",
    commit: bool = False,
    check_status: bool = True,
    visible_override: dict | None = None,
    dry_run: bool = False,
) -> dict:
    """Create a draft and optionally submit it. Only a detail read confirms publication."""
    if type(commit) is not bool:
        raise ValueError("commit 必须是布尔值")
    diff = client.get_version_diff(app_id)
    if version == "auto":
        version = suggest_next_version(client.list_versions(app_id).get("versions") or [])
    else:
        version = validate_semver(version)
    visible = client.get_online_visible(app_id) if visible_override is None else visible_override
    app = client.get_app(app_id)
    abilities = app.get("ability") or []
    default = "bot" if "bot" in abilities else next(iter(abilities), None)
    created = client.create_version(
        app_id,
        app_version=version,
        change_log=changelog,
        remark=remark,
        visible_suggest=normalize_visible_range(visible.get("whiteList", visible)),
        black_visible_suggest=normalize_visible_range(visible.get("blackList")),
        pc_default_ability=app.get("pcDefaultAbility") or default,
        mobile_default_ability=app.get("mobileDefaultAbility") or default,
        auto_publish=False,
        dry_run=dry_run,
    )
    version_id = "<new_version_id>" if dry_run else str(created.get("versionId") or created.get("versionID") or "")
    result = {
        "app_id": app_id,
        "version": version,
        "version_id": version_id,
        "dry_run": dry_run,
        "diff": redact_data(diff),
        "create_result": created,
        "commit_result": None,
        "status": None,
    }
    if commit:
        if not version_id:
            raise DeveloperError("版本草稿已创建但未返回版本 ID，未提交，请检查版本列表")
        if dry_run:
            preview = client.commit_version(app_id, version_id.strip("<>"), dry_run=True)
            result["commit_result"] = _preview_id(preview, version_id)
        else:
            result["commit_result"] = client.commit_version(app_id, version_id, dry_run=False)
            if check_status:
                detail = client.get_version(app_id, version_id)
                code = detail.get("versionStatus")
                if code is None and isinstance(detail.get("version"), dict):
                    code = detail["version"].get("versionStatus")
                result["status_code"] = code
                result["status"] = VERSION_STATUS_TO_NAME.get(code, "unknown")
    return result

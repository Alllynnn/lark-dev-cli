"""HTTP client for Feishu / Lark Developer Console backend (/developers/v1|v2|v5).

Reuses LarkAgentX's `LarkAuth` session cookies (or explicit cookie string / file / env)
and automatically bootstraps `window.csrfToken` from `{open_origin}/app`.
"""

from __future__ import annotations

import os
import re
import secrets
import string
from pathlib import Path
from typing import Any

import requests

from ..auth import LarkAuth
from ..region import Region, get_region
from .constants import DEFAULT_USER_AGENT, DEVELOPERS_PREFIX
from .safety import redact_data, validate_id

CSRF_RE = re.compile(r'window\.csrfToken\s*=\s*["\']([^"\']+)["\']')


class DeveloperError(Exception):
    """Error raised by Developer Console API or auth flow."""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        http_status: int | None = None,
        path: str = "",
        log_id: str = "",
    ):
        self.code = code
        self.http_status = http_status
        self.path = path
        self.log_id = log_id
        super().__init__(message)


def parse_cookie_string(raw: str) -> dict[str, str]:
    """Parse HTTP Cookie header text into a dict."""
    cookies: dict[str, str] = {}
    cleaned = raw.strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    for part in cleaned.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            cookies[k] = v
    return cookies


class DeveloperClient:
    """Pure-HTTP client for open.feishu.cn / open.larksuite.com Developer Console."""

    def __init__(
        self,
        cookies: dict[str, str] | None = None,
        *,
        region: Region | str | None = None,
        auth: LarkAuth | None = None,
        timeout: int = 25,
        http_session: requests.Session | None = None,
    ) -> None:
        self.auth_source = "cookies"
        self.auth_path: str | None = None

        if cookies is None:
            env_cookie = os.environ.get("LARKX_DEV_COOKIE", "").strip()
            if env_cookie:
                cookies = parse_cookie_string(env_cookie)
                self.auth_source = "env"
                if isinstance(region, str):
                    self.region = get_region(region)
                elif isinstance(region, Region):
                    self.region = region
                else:
                    self.region = get_region(os.environ.get("LARKX_REGION", "feishu"))
            else:
                loaded = auth or LarkAuth()
                if not loaded.cookies:
                    loaded.load()
                cookies = dict(loaded.cookies)
                self.auth_source = "larkx"
                self.auth_path = str(loaded.path)
                if isinstance(region, str):
                    self.region = get_region(region)
                elif isinstance(region, Region):
                    self.region = region
                else:
                    self.region = loaded.region
        else:
            if isinstance(region, str):
                self.region = get_region(region)
            elif isinstance(region, Region):
                self.region = region
            else:
                self.region = get_region("feishu")

        if not cookies or "session" not in cookies:
            raise DeveloperError(
                "缺少有效登录凭证（Cookie 中未包含 session）。"
                "请先执行 `lark auth qr` 扫码登录，或通过 `--cookie-file` / `LARKX_DEV_COOKIE` 提供 Cookie。"
            )

        self.cookies = dict(cookies)
        self.origin = self.region.open_origin
        self.timeout = timeout
        self.csrf_token = ""
        self.session = http_session or requests.Session()
        self.session.headers.update(
            {
                "User-Agent": DEFAULT_USER_AGENT,
                "Origin": self.origin,
                "Referer": f"{self.origin}/app",
            }
        )
        for k, v in self.cookies.items():
            self.session.cookies.set(k, v, domain=f".{self.region.domain}")

    @classmethod
    def from_cookie_file(
        cls,
        path: str | Path,
        *,
        region: Region | str | None = None,
        timeout: int = 25,
    ) -> "DeveloperClient":
        raw = Path(path).expanduser().read_text(encoding="utf-8").strip()
        parsed = parse_cookie_string(raw)
        if "session" not in parsed:
            raise DeveloperError(f"Cookie 文件缺少 session 字段：{path}")
        client = cls(parsed, region=region, timeout=timeout)
        client.auth_source = "cookie_file"
        client.auth_path = str(Path(path).expanduser())
        return client

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> "DeveloperClient":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def _ensure_csrf(self, *, force: bool = False) -> str:
        if self.csrf_token and not force:
            return self.csrf_token
        try:
            resp = self.session.get(
                f"{self.origin}/app",
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise DeveloperError("访问开发者后台主页失败，请检查网络连接") from exc
        if resp.status_code != 200:
            raise DeveloperError(
                f"无法读取开发者后台主页 (HTTP {resp.status_code})，请检查登录状态是否已失效（`lark auth check`）",
                http_status=resp.status_code,
            )
        m = CSRF_RE.search(resp.text)
        if not m:
            raise DeveloperError(
                "开发者后台页面未包含 window.csrfToken，登录态可能已失效或协议变更；请执行 `lark auth qr` 重新登录"
            )
        self.csrf_token = m.group(1)
        return self.csrf_token

    def normalize_path(self, path: str) -> str:
        p = path.strip()
        if not p.startswith("/"):
            p = "/" + p
        if not p.startswith(DEVELOPERS_PREFIX + "/"):
            p = DEVELOPERS_PREFIX + p
        return p

    def preview_request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        reveal: bool = False,
    ) -> dict[str, Any]:
        norm_path = self.normalize_path(path)
        out: dict[str, Any] = {
            "dry_run": True,
            "method": method.upper(),
            "url": f"{self.origin}{norm_path}",
            "path": norm_path,
        }
        if body is not None:
            out["body"] = redact_data(body, reveal=reveal)
        return out

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        write: bool = False,
        dry_run: bool = False,
        _retry_csrf: bool = True,
    ) -> dict[str, Any]:
        if type(dry_run) is not bool:
            raise ValueError("dry_run 必须是布尔值")
        norm_path = self.normalize_path(path)
        if write and dry_run:
            return self.preview_request(method, norm_path, body=body)

        self._ensure_csrf()
        headers = {
            "x-csrf-token": self.csrf_token,
            "X-Timezone-Offset": "-480",
            "Content-Type": "application/json",
        }
        if norm_path.startswith(("/developers/v1/scope/update/", "/developers/v1/publish/commit/")):
            headers["X-AppPlatform-RequestFrom"] = "develop_panel"

        url = f"{self.origin}{norm_path}"
        try:
            resp = self.session.request(
                method.upper(),
                url,
                headers=headers,
                json=body if body is not None else ({} if method.upper() == "POST" else None),
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            suffix = "；写操作执行结果未知，请先查询权限/版本状态后再决定是否重试" if write else ""
            raise DeveloperError(f"开发者后台请求失败{suffix}", path=norm_path) from exc

        log_id = resp.headers.get("x-tt-logid", "")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise DeveloperError(
                f"开发者后台返回非 JSON 响应 (HTTP {resp.status_code})"
                + ("；写操作结果未知，请勿盲目重试" if write else ""),
                http_status=resp.status_code,
                path=norm_path,
                log_id=log_id,
            ) from exc

        if not isinstance(payload, dict) or type(payload.get("code")) is not int:
            raise DeveloperError(
                "开发者后台响应格式异常，无法确认结果",
                http_status=resp.status_code,
                path=norm_path,
                log_id=log_id,
            )

        code = payload["code"]
        # Auto-refresh CSRF once on code=9499 (safe because 9499 rejects before executing business logic)
        if code == 9499 and _retry_csrf:
            self._ensure_csrf(force=True)
            return self.request(
                method,
                norm_path,
                body=body,
                write=write,
                dry_run=False,
                _retry_csrf=False,
            )

        if resp.status_code != 200 or code != 0:
            msg = str(payload.get("msg") or "")
            if resp.status_code == 401 or code in (401, 10001):
                hint = "登录态无效或已过期，请重新执行 `lark auth qr`"
            elif resp.status_code == 403 or code == 10003:
                hint = msg or "无权限访问"
                if "/app/stop/" in norm_path or "/app/delete/" in norm_path:
                    hint += "（已发布应用的停用/删除通常需要企业管理员权限）"
            else:
                hint = msg
            raise DeveloperError(
                f"开发者后台错误 [{method.upper()} {norm_path}] HTTP={resp.status_code} code={code}"
                + (f" ({hint})" if hint else "")
                + (f" [log_id={log_id}]" if log_id else ""),
                code=code,
                http_status=resp.status_code,
                path=norm_path,
                log_id=log_id,
            )

        if "data" not in payload:
            raise DeveloperError("开发者后台响应缺少 data 字段", path=norm_path, log_id=log_id)
        return payload["data"] or {}

    # ── Apps ───────────────────────────────────────────────────────────────

    def list_apps(self) -> list[dict[str, Any]]:
        data = self.request("GET", "/v1/app/list")
        return list(data.get("apps") or [])

    def get_app(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("GET", f"/v1/app/{aid}")

    def create_app(
        self,
        *,
        name: str,
        desc: str,
        lang: str = "zh_cn",
        avatar: str = "",
        app_scene_type: int = 0,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        body = {
            "appSceneType": app_scene_type,
            "name": name,
            "desc": desc,
            "avatar": avatar,
            "i18n": {lang: {"name": name, "description": desc}},
            "primaryLang": lang,
        }
        return self.request("POST", "/v1/app/create", body=body, write=True, dry_run=dry_run)

    def update_app_base(
        self,
        app_id: str,
        *,
        name: str | None = None,
        desc: str | None = None,
        lang: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        current = self.get_app(aid)
        primary = lang or current.get("primaryLang") or "zh_cn"
        i18n = dict(current.get("i18n") or {})
        cur_lang = dict(i18n.get(primary) or {})
        new_name = name if name is not None else cur_lang.get("name") or current.get("name") or ""
        new_desc = desc if desc is not None else cur_lang.get("description") or current.get("desc") or ""
        cur_lang["name"] = new_name
        cur_lang["description"] = new_desc
        i18n[primary] = cur_lang
        body = {
            "name": new_name,
            "desc": new_desc,
            "languages": list(i18n.keys()) or [primary],
            "i18n": i18n,
        }
        return self.request("POST", f"/v1/base_info/{aid}", body=body, write=True, dry_run=dry_run)

    def stop_app(self, app_id: str, *, dry_run: bool = False) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("POST", f"/v1/app/stop/{aid}", body={}, write=True, dry_run=dry_run)

    def delete_app(self, app_id: str, *, dry_run: bool = False) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        if dry_run:
            return self.preview_request("POST", f"/v1/app/delete/{aid}", body={"challenge": "<csrf_token>"})
        self._ensure_csrf()
        return self.request(
            "POST",
            f"/v1/app/delete/{aid}",
            body={"challenge": self.csrf_token or "challenge"},
            write=True,
            dry_run=False,
        )

    # ── Credentials ────────────────────────────────────────────────────────

    def get_secret(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("GET", f"/v1/secret/{aid}")

    def reset_secret(self, app_id: str, *, dry_run: bool = False) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST", f"/v1/secret/reset/{aid}", body={"type": "secret"}, write=True, dry_run=dry_run
        )

    # ── Robot ──────────────────────────────────────────────────────────────

    def get_robot(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("GET", f"/v1/robot/{aid}")

    def switch_robot(self, app_id: str, *, enable: bool, dry_run: bool = False) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST", f"/v1/robot/switch/{aid}", body={"enable": bool(enable)}, write=True, dry_run=dry_run
        )

    def switch_robot_card_mode(
        self, app_id: str, *, callback_mode: int, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST",
            f"/v2/robot/push_mode/switch/{aid}",
            body={"callbackMode": callback_mode},
            write=True,
            dry_run=dry_run,
        )

    def check_robot_card_url(
        self, app_id: str, *, card_request_url: str, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST",
            f"/v1/robot/check_url/{aid}",
            body={"cardRequestUrl": card_request_url.strip()},
            write=True,
            dry_run=dry_run,
        )

    # ── Scopes ─────────────────────────────────────────────────────────────

    def get_applied_scopes(self, app_id: str) -> list[dict[str, Any]]:
        aid = validate_id(app_id, "app_id")
        data = self.request("POST", f"/v1/scope/applied/{aid}", body={})
        return list(data.get("scopes") or [])

    def get_all_scopes(self, app_id: str) -> list[dict[str, Any]]:
        aid = validate_id(app_id, "app_id")
        data = self.request("POST", f"/v1/scope/all/{aid}", body={})
        return list(data.get("scopes") or [])

    def resolve_scope_ids(
        self, app_id: str, scope_names: list[str], *, identity: str = "auto"
    ) -> dict[str, Any]:
        all_scopes = self.get_all_scopes(app_id)
        by_name = {str(s.get("name")): s for s in all_scopes if s.get("name")}
        by_id = {str(s.get("id")): s for s in all_scopes if s.get("id")}

        app_ids: list[str] = []
        user_ids: list[str] = []
        resolved: list[dict[str, Any]] = []
        missing: list[str] = []

        for raw in scope_names:
            key = raw.strip()
            if not key:
                continue
            item = by_name.get(key) or by_id.get(key)
            if not item:
                missing.append(key)
                continue
            sid = str(item["id"])
            supported = set(item.get("scopeType") or [])
            assigned: list[str] = []
            if identity == "app":
                if 2 not in supported:
                    raise ValueError(f"权限 {item['name']} 不支持应用身份 (app)，仅支持 user 身份")
                app_ids.append(sid)
                assigned.append("app")
            elif identity == "user":
                if 1 not in supported:
                    raise ValueError(f"权限 {item['name']} 不支持用户身份 (user)，仅支持 app 身份")
                user_ids.append(sid)
                assigned.append("user")
            elif identity == "both":
                if 2 in supported:
                    app_ids.append(sid)
                    assigned.append("app")
                if 1 in supported:
                    user_ids.append(sid)
                    assigned.append("user")
            else:  # auto
                if 2 in supported:
                    app_ids.append(sid)
                    assigned.append("app")
                elif 1 in supported:
                    user_ids.append(sid)
                    assigned.append("user")
            resolved.append(
                {
                    "id": sid,
                    "name": item.get("name"),
                    "desc": item.get("desc", ""),
                    "identities": assigned,
                }
            )

        if missing:
            raise ValueError(f"未找到以下权限名称/ID：{', '.join(missing)}")

        return {
            "appScopeIDs": list(dict.fromkeys(app_ids)),
            "userScopeIDs": list(dict.fromkeys(user_ids)),
            "resolved": resolved,
        }

    def update_scopes(
        self,
        app_id: str,
        *,
        app_scope_ids: list[str],
        user_scope_ids: list[str],
        operation: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        if operation not in ("add", "del"):
            raise ValueError(f"无效的权限操作：{operation!r}")
        if not app_scope_ids and not user_scope_ids:
            raise ValueError("至少需要指定一个应用权限或用户权限 ID")
        body = {
            "appScopeIDs": list(dict.fromkeys(app_scope_ids)),
            "userScopeIDs": list(dict.fromkeys(user_scope_ids)),
            "scopeIds": [],
            "operation": operation,
            "isDeveloperPanel": True,
        }
        return self.request("POST", f"/v1/scope/update/{aid}", body=body, write=True, dry_run=dry_run)

    # ── Events ─────────────────────────────────────────────────────────────

    def get_event(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("GET", f"/v1/event/{aid}")

    def get_all_events(self, app_id: str) -> list[dict[str, Any]]:
        aid = validate_id(app_id, "app_id")
        data = self.request("POST", f"/v1/event/all/{aid}", body={})
        items: list[dict[str, Any]] = []
        for group in data.get("events") or []:
            biz = group.get("bizName") or group.get("bizId") or ""
            for ev in group.get("items") or []:
                ev_copy = dict(ev)
                ev_copy.setdefault("bizName", biz)
                items.append(ev_copy)
        return items

    def switch_event_mode(
        self, app_id: str, *, event_mode: int, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST", f"/v1/event/switch/{aid}", body={"eventMode": event_mode}, write=True, dry_run=dry_run
        )

    def check_event_url(
        self,
        app_id: str,
        *,
        verification_url: str,
        verification_token: str = "",
        encrypt_key: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        body: dict[str, Any] = {
            "verificationUrl": verification_url.strip(),
            "verificationToken": verification_token.strip(),
        }
        if encrypt_key:
            body["encryptKey"] = encrypt_key.strip()
        return self.request("POST", f"/v1/event/check_url/{aid}", body=body, write=True, dry_run=dry_run)

    def update_events(
        self,
        app_id: str,
        *,
        operation: str,
        events: list[str],
        event_mode: int,
        app_events: list[str] | None = None,
        user_events: list[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        body = {
            "operation": operation,
            "events": events,
            "appEvents": app_events or [],
            "userEvents": user_events or [],
            "eventMode": event_mode,
        }
        return self.request("POST", f"/v1/event/update/{aid}", body=body, write=True, dry_run=dry_run)

    def reset_event_token(
        self,
        app_id: str,
        *,
        token_type: str,
        value: str = "",
        clear: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        if clear:
            final_val = ""
        elif value:
            final_val = value
        else:
            alphabet = string.ascii_letters + string.digits
            final_val = "".join(secrets.choice(alphabet) for _ in range(32))
        return self.request(
            "POST",
            f"/v1/event/reset_token/{aid}",
            body={"type": token_type, "value": final_val},
            write=True,
            dry_run=dry_run,
        )

    # ── Callbacks ──────────────────────────────────────────────────────────

    def get_callback(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("POST", f"/v1/callback/{aid}", body={})

    def get_all_callbacks(self, app_id: str) -> list[dict[str, Any]]:
        aid = validate_id(app_id, "app_id")
        data = self.request("POST", f"/v1/callback/all/{aid}", body={})
        items: list[dict[str, Any]] = []
        for group in data.get("callbacks") or []:
            biz = group.get("bizName") or group.get("bizId") or ""
            for cb in group.get("items") or []:
                cb_copy = dict(cb)
                cb_copy.setdefault("bizName", biz)
                items.append(cb_copy)
        return items

    def switch_callback_mode(
        self, app_id: str, *, callback_mode: int, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST",
            f"/v1/callback/switch/{aid}",
            body={"callbackMode": callback_mode},
            write=True,
            dry_run=dry_run,
        )

    def update_callback_url(
        self, app_id: str, *, verification_url: str, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST",
            f"/v1/callback/update_url/{aid}",
            body={"verificationUrl": verification_url.strip()},
            write=True,
            dry_run=dry_run,
        )

    def update_callbacks(
        self,
        app_id: str,
        *,
        operation: str,
        callbacks: list[str],
        callback_mode: int,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        body = {
            "operation": operation,
            "callbacks": callbacks,
            "callbackMode": callback_mode,
        }
        return self.request("POST", f"/v1/callback/update/{aid}", body=body, write=True, dry_run=dry_run)

    # ── Security / Safe Settings ───────────────────────────────────────────

    def get_safe_setting(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("GET", f"/v1/safe_setting/{aid}")

    def update_safe_setting(
        self, app_id: str, *, updates: dict[str, Any], dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST", f"/v1/safe_setting/update/{aid}", body=updates, write=True, dry_run=dry_run
        )

    # ── Versions & Publishing ──────────────────────────────────────────────

    def list_versions(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("GET", f"/v1/app_version/list/{aid}")

    def get_version(self, app_id: str, version_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        vid = validate_id(version_id, "version_id")
        return self.request("GET", f"/v1/app_version/detail/{aid}/{vid}")

    def get_version_diff(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("GET", f"/v1/app_version/change/{aid}")

    def get_online_visible(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("GET", f"/v1/visible/online/{aid}")

    def get_audit_rule(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("POST", f"/v1/config/audit_rule/{aid}", body={})

    def create_version(
        self,
        app_id: str,
        *,
        app_version: str,
        change_log: str,
        remark: str = "",
        visible_suggest: dict[str, Any] | None = None,
        black_visible_suggest: dict[str, Any] | None = None,
        mobile_default_ability: str | None = None,
        pc_default_ability: str | None = None,
        b2c_share_suggest: bool = False,
        auto_publish: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        if auto_publish is not False:
            raise ValueError("创建版本草稿时 auto_publish 必须为 False，请使用独立 commit 命令提交发布")
        body: dict[str, Any] = {
            "appVersion": app_version,
            "changeLog": change_log,
            "remark": remark,
            "autoPublish": False,
            "b2cShareSuggest": bool(b2c_share_suggest),
        }
        if visible_suggest is not None:
            body["visibleSuggest"] = visible_suggest
        if black_visible_suggest is not None:
            body["blackVisibleSuggest"] = black_visible_suggest
        if mobile_default_ability:
            body["mobileDefaultAbility"] = mobile_default_ability
        if pc_default_ability:
            body["pcDefaultAbility"] = pc_default_ability
        return self.request(
            "POST", f"/v1/app_version/create/{aid}", body=body, write=True, dry_run=dry_run
        )

    def commit_version(
        self,
        app_id: str,
        version_id: str,
        *,
        is_full_release: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        vid = validate_id(version_id, "version_id")
        return self.request(
            "POST",
            f"/v1/publish/commit/{aid}/{vid}",
            body={"is_full_release": is_full_release},
            write=True,
            dry_run=dry_run,
        )

    def cancel_commit(
        self, app_id: str, version_id: str, *, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        vid = validate_id(version_id, "version_id")
        return self.request(
            "POST", f"/v1/publish/cancel_commit/{aid}/{vid}", body={}, write=True, dry_run=dry_run
        )

    def release_version(
        self, app_id: str, version_id: str, *, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        vid = validate_id(version_id, "version_id")
        return self.request(
            "POST", f"/v1/publish/release/{aid}/{vid}", body={}, write=True, dry_run=dry_run
        )

    def delete_version(
        self, app_id: str, version_id: str, *, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        vid = validate_id(version_id, "version_id")
        return self.request(
            "POST", f"/v1/app_version/delete/{aid}/{vid}", body={}, write=True, dry_run=dry_run
        )

    # ── Web App ────────────────────────────────────────────────────────────

    def get_web(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("GET", f"/v1/web/{aid}")

    def update_web(
        self,
        app_id: str,
        *,
        status: bool,
        pc_url: str | None = None,
        mobile_url: str | None = None,
        is_open_in_lark: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        body: dict[str, Any] = {"status": bool(status)}
        if status:
            if pc_url is None or mobile_url is None or is_open_in_lark is None:
                cur = self.get_web(aid)
                body["pcURL"] = pc_url if pc_url is not None else str(cur.get("pcURL") or "")
                body["mobileURL"] = (
                    mobile_url if mobile_url is not None else str(cur.get("mobileURL") or "")
                )
                body["is_open_in_lark"] = (
                    int(is_open_in_lark)
                    if is_open_in_lark is not None
                    else int(cur.get("is_open_in_lark") or 0)
                )
            else:
                body["pcURL"] = pc_url
                body["mobileURL"] = mobile_url
                body["is_open_in_lark"] = int(is_open_in_lark)
        return self.request("POST", f"/v1/web/update/{aid}", body=body, write=True, dry_run=dry_run)

    # ── Contact Data Range ─────────────────────────────────────────────────

    def get_contact_range(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("GET", f"/v1/contact_range/{aid}")

    def update_contact_range(
        self,
        app_id: str,
        *,
        contact_range_suggest: dict[str, Any] | None = None,
        equal_to_visible: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        suggest = (
            contact_range_suggest
            if contact_range_suggest is not None
            else {"departments": [], "members": [], "groups": [], "isAll": 0}
        )
        body: dict[str, Any] = {
            "contactRangeSuggest": suggest,
            "equalToVisible": bool(equal_to_visible),
        }
        return self.request(
            "POST", f"/v1/contact_range/update/{aid}", body=body, write=True, dry_run=dry_run
        )

    # ── Collaborator Roles & Admins ────────────────────────────────────────

    def list_roles(self, app_id: str) -> list[dict[str, Any]]:
        aid = validate_id(app_id, "app_id")
        data = self.request("POST", f"/v1/app_role/list/{aid}", body={})
        return list(data.get("roleList") or [])

    def add_roles(
        self, app_id: str, *, user_ids: list[str], role_type: int, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        cleaned = [validate_id(u, "user_id") for u in user_ids]
        if not cleaned:
            raise ValueError("至少需要指定一个协作者 user_id")
        body = {"userIds": cleaned, "roleType": int(role_type)}
        return self.request(
            "POST", f"/v1/app_role/add/{aid}", body=body, write=True, dry_run=dry_run
        )

    def update_role(
        self, app_id: str, *, user_id: str, role_type: int, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        uid = validate_id(user_id, "user_id")
        body = {"userID": uid, "roleType": int(role_type)}
        return self.request(
            "POST", f"/v1/app_role/update/{aid}", body=body, write=True, dry_run=dry_run
        )

    def delete_role(self, app_id: str, *, user_id: str, dry_run: bool = False) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        uid = validate_id(user_id, "user_id")
        body = {"userID": uid}
        return self.request(
            "POST", f"/v1/app_role/delete/{aid}", body=body, write=True, dry_run=dry_run
        )

    def list_admins(self, app_id: str) -> list[dict[str, Any]]:
        aid = validate_id(app_id, "app_id")
        data = self.request("GET", f"/v1/admins/{aid}")
        return list(data.get("admins") or [])

    # ── Visibility Search ──────────────────────────────────────────────────

    def search_visible(
        self,
        query: str,
        *,
        search_type: int = 1,
        offset: int = 0,
        count: int = 20,
    ) -> dict[str, Any]:
        body = {
            "query": query.strip(),
            "searchType": int(search_type),
            "offset": int(offset),
            "count": int(count),
        }
        return self.request("POST", "/v1/visible/search", body=body)

    # ── Avatar Upload ──────────────────────────────────────────────────────

    def upload_image(
        self,
        file_path: str | Path,
        *,
        upload_type: int = 4,
        is_isv: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        p = Path(file_path).expanduser()
        if not p.is_file():
            raise ValueError(f"图片文件不存在：{p}")
        norm_path = self.normalize_path("/v1/app/upload/image")
        if dry_run:
            return self.preview_request(
                "POST",
                norm_path,
                body={
                    "file": p.name,
                    "size_bytes": p.stat().st_size,
                    "uploadType": str(upload_type),
                    "isIsv": str(bool(is_isv)).lower(),
                },
            )
        self._ensure_csrf()
        headers = {
            "x-csrf-token": self.csrf_token,
            "X-Timezone-Offset": "-480",
        }
        with p.open("rb") as fh:
            files = {"file": (p.name, fh, "application/octet-stream")}
            form = {
                "uploadType": str(upload_type),
                "isIsv": str(bool(is_isv)).lower(),
            }
            try:
                resp = self.session.post(
                    f"{self.origin}{norm_path}",
                    headers=headers,
                    files=files,
                    data=form,
                    timeout=self.timeout,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                raise DeveloperError("上传图片请求失败", path=norm_path) from exc
        try:
            payload = resp.json()
        except ValueError as exc:
            raise DeveloperError(f"上传图片返回非 JSON (HTTP {resp.status_code})", path=norm_path) from exc
        if resp.status_code != 200 or payload.get("code") != 0:
            raise DeveloperError(
                f"上传图片失败 HTTP={resp.status_code} code={payload.get('code')} msg={payload.get('msg', '')}",
                code=payload.get("code"),
                http_status=resp.status_code,
                path=norm_path,
            )
        return payload.get("data") or {}

    def set_app_avatar(
        self, app_id: str, file_path: str | Path, *, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        if dry_run:
            return {
                "dry_run": True,
                "steps": [
                    self.upload_image(file_path, dry_run=True),
                    self.preview_request(
                        "POST",
                        f"/v1/base_info/{aid}",
                        body={"avatar": "<uploaded_avatar_url>"},
                    ),
                ],
            }
        uploaded = self.upload_image(file_path, dry_run=False)
        avatar_url = str(uploaded.get("url") or uploaded.get("imageKey") or uploaded.get("avatar") or "")
        if not avatar_url:
            raise DeveloperError(f"上传成功但未返回头像地址：{uploaded}")
        current = self.get_app(aid)
        primary = current.get("primaryLang") or "zh_cn"
        i18n = dict(current.get("i18n") or {})
        body = {
            "name": current.get("name") or "",
            "desc": current.get("desc") or "",
            "avatar": avatar_url,
            "languages": list(i18n.keys()) or [primary],
            "i18n": i18n,
        }
        updated = self.request("POST", f"/v1/base_info/{aid}", body=body, write=True, dry_run=False)
        return {"avatar": avatar_url, "upload": uploaded, "update": updated}

    # ── Robot Config / Menu, Msg Action, Shortcuts, URL Preview ────────────

    def update_robot_config(
        self, app_id: str, *, config: dict[str, Any], dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST", f"/v1/robot/update_changed/{aid}", body=config, write=True, dry_run=dry_run
        )

    def get_msg_action(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("GET", f"/v1/msg_action/{aid}")

    def update_msg_action(
        self, app_id: str, *, payload: dict[str, Any], dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST", f"/v1/msg_action/update/{aid}", body=payload, write=True, dry_run=dry_run
        )

    def get_shortcuts(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("GET", f"/v1/short_cut/{aid}")

    def update_shortcuts(
        self, app_id: str, *, payload: dict[str, Any], dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST", f"/v1/short_cut/update/{aid}", body=payload, write=True, dry_run=dry_run
        )

    def list_url_preview_routes(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("POST", f"/v2/url_preview/route_config/list/{aid}", body={})

    def create_url_preview_route(
        self, app_id: str, *, url_match_rule: str, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST",
            f"/v2/url_preview/route_config/create/{aid}",
            body={"URLMatchRule": url_match_rule.strip()},
            write=True,
            dry_run=dry_run,
        )

    def delete_url_preview_route(
        self, app_id: str, *, route_id: str, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        rid = validate_id(route_id, "route_id")
        return self.request(
            "POST",
            f"/v2/url_preview/route_config/delete/{aid}",
            body={"RouteID": rid},
            write=True,
            dry_run=dry_run,
        )

    def verify_url_preview_route(self, app_id: str, *, url_match_rule: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST",
            f"/v2/url_preview/route_config/verify/{aid}",
            body={"URLMatchRule": url_match_rule.strip()},
        )

    # ── Usage Analytics, Alarms & Test Tenants ─────────────────────────────

    def get_usage_overview(self, app_id: str, *, date: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("POST", f"/v1/app_usage/{aid}/overview", body={"date": date})

    def get_usage_trend(
        self, app_id: str, *, from_date: str, to_date: str
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request(
            "POST",
            f"/v1/app_usage/{aid}/trend",
            body={"fromDate": from_date, "toDate": to_date},
        )

    def list_alarms(self, app_id: str) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        return self.request("POST", f"/v1/alarm/list/{aid}", body={})

    def update_alarms(
        self,
        app_id: str,
        *,
        add_user_ids: list[str] | None = None,
        del_user_ids: list[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        body: dict[str, Any] = {}
        if add_user_ids:
            body["addUserIds"] = [validate_id(u, "user_id") for u in add_user_ids]
        if del_user_ids:
            body["delUserIds"] = [validate_id(u, "user_id") for u in del_user_ids]
        if not body:
            raise ValueError("请提供 add_user_ids 或 del_user_ids")
        return self.request(
            "POST", f"/v1/alarm/update/{aid}", body=body, write=True, dry_run=dry_run
        )

    def bind_test_app(
        self, app_id: str, *, test_tenant_id: str, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        tid = validate_id(test_tenant_id, "test_tenant_id")
        return self.request(
            "POST",
            f"/v1/test_app/bind/{aid}",
            body={"testTenantId": tid},
            write=True,
            dry_run=dry_run,
        )

    def cancel_test_app(
        self, app_id: str, *, test_tenant_id: str, dry_run: bool = False
    ) -> dict[str, Any]:
        aid = validate_id(app_id, "app_id")
        tid = validate_id(test_tenant_id, "test_tenant_id")
        return self.request(
            "POST",
            f"/v1/test_app/cancel/{aid}",
            body={"testTenantId": tid},
            write=True,
            dry_run=dry_run,
        )

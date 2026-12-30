"""Argparse CLI for Feishu / Lark Developer Console (`lark dev` / `lark-dev`).

Zero extra third-party dependencies beyond LarkAgentX's existing requirements.
"""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from ..region import REGIONS
from .client import DeveloperClient, DeveloperError
from .constants import (
    APP_LIST_STATUS_TO_NAME,
    APP_STATUS_TO_NAME,
    CALLBACK_MODE_TO_NAME,
    EVENT_MODE_TO_NAME,
    IDENTITY_TO_NAME,
    NAME_TO_CALLBACK_MODE,
    NAME_TO_EVENT_MODE,
    NAME_TO_ROBOT_CARD_MODE,
    NAME_TO_ROLE_TYPE,
    ROBOT_CARD_MODE_TO_NAME,
    ROLE_TYPE_TO_NAME,
    SAFE_SETTING_LIST_FIELDS,
    SCOPE_STATUS_TO_NAME,
    VERSION_STATUS_TO_NAME,
    VISIBLE_SEARCH_TYPE,
)
from .context import clear_default_app_id, load_context, resolve_app_id, set_default_app_id
from .manifest import apply_app_config, diff_app_config, export_app_config
from .safety import (
    HighRiskBlockedError,
    compute_list_mutation,
    mask_secret,
    normalize_visible_range,
    redact_data,
    require_high_risk_confirmation,
    suggest_next_version,
    validate_semver,
)
from .workflows import PRESETS, add_events_with_scopes, bootstrap_bot, list_presets, ship_version


# ── Formatting helpers (pure stdlib, CJK width aware) ────────────────────────


def _disp_width(text: str) -> int:
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _disp_width(text))


def _truncate(text: str, max_width: int) -> str:
    if _disp_width(text) <= max_width:
        return text
    out = []
    cur = 0
    for ch in text:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if cur + w > max_width - 1:
            break
        out.append(ch)
        cur += w
    return "".join(out) + "…"


def fmt_ts(ts: Any) -> str:
    try:
        val = int(ts)
        if val <= 0:
            return "-"
        return datetime.fromtimestamp(val).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "-"


def render_table(title: str, headers: Sequence[str], rows: Sequence[Sequence[Any]], max_col: int = 44) -> None:
    str_rows = [[_truncate(str(c).replace("\n", " "), max_col) for c in row] for row in rows]
    widths = [_disp_width(h) for h in headers]
    for row in str_rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], _disp_width(cell))
    print(f"\n{title}")
    sep = "  "
    print(sep.join(_pad(h, widths[i]) for i, h in enumerate(headers)))
    print(sep.join("-" * widths[i] for i in range(len(headers))))
    for row in str_rows:
        print(sep.join(_pad(row[i], widths[i]) for i in range(len(headers))))
    if not str_rows:
        print("(空)")


def render_kv(title: str, pairs: Sequence[tuple[str, Any]]) -> None:
    print(f"\n{title}")
    if not pairs:
        print("(空)")
        return
    key_w = max(_disp_width(k) for k, _ in pairs)
    for k, v in pairs:
        lines = str(v).splitlines() or ["-"]
        print(f"{_pad(k, key_w)} : {lines[0]}")
        for extra in lines[1:]:
            print(f"{' ' * key_w}   {extra}")


def emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def emit_ok(
    data: Any,
    *,
    json_mode: bool,
    meta: dict[str, Any] | None = None,
    render_fn=None,
) -> None:
    if json_mode:
        out: dict[str, Any] = {"ok": True, "data": data}
        if meta:
            out["meta"] = meta
        emit_json(out)
        return
    if render_fn is not None:
        render_fn(data)
    else:
        emit_json(data)


def emit_error(message: str, *, json_mode: bool, error_type: str = "error", code: int | None = None) -> None:
    if json_mode:
        err: dict[str, Any] = {"type": error_type, "message": message}
        if code is not None:
            err["code"] = code
        emit_json({"ok": False, "error": err})
        return
    print(f"错误: {message}", file=sys.stderr)


def _render_dry_run(data: Any) -> None:
    print("[DRY-RUN] 预览请求（未发送真实写操作）：")
    emit_json(data)


def _load_lines(path: str) -> list[str]:
    out: list[str] = []
    for raw in Path(path).expanduser().read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def _make_client(args: argparse.Namespace) -> DeveloperClient:
    region = getattr(args, "region", None)
    cookie_file = getattr(args, "cookie_file", None)
    if cookie_file:
        return DeveloperClient.from_cookie_file(cookie_file, region=region)
    return DeveloperClient(region=region)


# ── Command Handlers ─────────────────────────────────────────────────────────


def _cmd_doctor(client: DeveloperClient, args: argparse.Namespace) -> None:
    client._ensure_csrf()
    apps = client.list_apps()
    report = {
        "region": client.region.name,
        "origin": client.origin,
        "auth_source": client.auth_source,
        "auth_path": client.auth_path,
        "csrf_ready": bool(client.csrf_token),
        "csrf_len": len(client.csrf_token),
        "accessible_apps": len(apps),
    }
    emit_ok(
        report,
        json_mode=args.json,
        render_fn=lambda d: render_kv(
            "LarkAgentX 开发者后台自检通过",
            [
                ("站点区域", f"{d['region']} ({d['origin']})"),
                ("登录态来源", d["auth_source"]),
                ("凭证路径", d["auth_path"] or "(env/memory)"),
                ("CSRF Token", f"已就绪 (len={d['csrf_len']})"),
                ("可管理应用数", d["accessible_apps"]),
            ],
        ),
    )


def _cmd_app(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "list":
        apps = client.list_apps()
        q = (args.query or "").strip().lower()
        rows = []
        for a in apps:
            aid = str(a.get("appID") or a.get("clientID") or "")
            name = str(a.get("name") or "")
            desc = str(a.get("desc") or "")
            if q and q not in aid.lower() and q not in name.lower() and q not in desc.lower():
                continue
            rows.append(
                {
                    "app_id": aid,
                    "name": name,
                    "desc": desc,
                    "abilities": a.get("ability") or [],
                    "status": APP_LIST_STATUS_TO_NAME.get(
                        a.get("appListStatus"), str(a.get("appListStatus"))
                    ),
                    "created_at": fmt_ts(a.get("createTime")),
                }
            )
        emit_ok(
            rows,
            json_mode=args.json,
            meta={"total": len(rows)},
            render_fn=lambda d: render_table(
                f"飞书/Lark 应用列表（共 {len(d)} 个）",
                ["App ID", "名称", "能力", "状态", "创建时间", "简介"],
                [[r["app_id"], r["name"], ",".join(r["abilities"]), r["status"], r["created_at"], r["desc"]] for r in d],
            ),
        )
    elif act == "get":
        data = client.get_app(args.app_id)
        out = {
            "app_id": data.get("clientID") or args.app_id,
            "name": data.get("name") or (data.get("i18n") or {}).get("zh_cn", {}).get("name", ""),
            "desc": data.get("desc") or "",
            "abilities": data.get("ability") or [],
            "status": APP_STATUS_TO_NAME.get(data.get("appStatus"), str(data.get("appStatus"))),
            "audit_status": data.get("auditStatus"),
            "online_version_id": data.get("onlineVersionId") or data.get("auditVersionId") or "",
            "primary_lang": data.get("primaryLang") or "zh_cn",
            "raw": redact_data(data),
        }
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=lambda d: render_kv(
                f"应用详情 · {d['name']} ({d['app_id']})",
                [
                    ("App ID", d["app_id"]),
                    ("名称", d["name"]),
                    ("简介", d["desc"] or "-"),
                    ("已开能力", ", ".join(d["abilities"]) or "-"),
                    ("状态", d["status"]),
                    ("最新审核版本 ID", d["online_version_id"] or "-"),
                    ("主语言", d["primary_lang"]),
                ],
            ),
        )
    elif act == "create":
        res = client.create_app(
            name=args.name, desc=args.desc, lang=args.lang, avatar=args.avatar, dry_run=args.dry_run
        )
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)
    elif act == "update-base":
        if args.name is None and args.desc is None:
            raise ValueError("至少需要提供 --name 或 --desc 其中之一")
        res = client.update_app_base(
            args.app_id, name=args.name, desc=args.desc, lang=args.lang, dry_run=args.dry_run
        )
        emit_ok(
            res,
            json_mode=args.json,
            render_fn=_render_dry_run if args.dry_run else lambda _: print(f"已更新应用 {args.app_id} 基础信息"),
        )
    elif act == "stop":
        require_high_risk_confirmation(
            action="停用应用 (app stop)",
            target=args.app_id,
            yes=args.yes,
            dry_run=args.dry_run,
            json_mode=args.json,
            detail="停用后企业成员将无法使用该应用。",
        )
        res = client.stop_app(args.app_id, dry_run=args.dry_run)
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)
    elif act == "delete":
        require_high_risk_confirmation(
            action="永久删除应用 (app delete)",
            target=args.app_id,
            yes=args.yes,
            dry_run=args.dry_run,
            json_mode=args.json,
            detail="此操作不可逆，将永久销毁应用及其全部配置！",
        )
        res = client.delete_app(args.app_id, dry_run=args.dry_run)
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)
    elif act == "set-avatar":
        res = client.set_app_avatar(args.app_id, args.file, dry_run=args.dry_run)
        emit_ok(
            res,
            json_mode=args.json,
            render_fn=_render_dry_run if args.dry_run else lambda d: print(f"已更新 {args.app_id} 应用头像: {d.get('avatar', '')}"),
        )


def _cmd_cred(client: DeveloperClient, args: argparse.Namespace) -> None:
    if args.subaction == "get":
        data = client.get_secret(args.app_id)
        raw_secret = str(data.get("secret") or "")
        if args.reveal:
            print("安全提示：已开启 --reveal，请妥善保管明文 App Secret，切勿粘贴到公开日志。", file=sys.stderr)
        out = {
            "app_id": args.app_id,
            "app_secret": raw_secret if args.reveal else mask_secret(raw_secret),
            "masked": not args.reveal,
            "multi_mode": bool(data.get("showMultiMode")),
        }
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=lambda d: render_kv(
                f"应用凭证 · {args.app_id}",
                [
                    ("App ID", d["app_id"]),
                    ("App Secret", d["app_secret"]),
                    ("脱敏状态", "明文 (--reveal)" if not d["masked"] else "已脱敏（传 --reveal 查看明文）"),
                ],
            ),
        )
    elif args.subaction == "reset":
        require_high_risk_confirmation(
            action="重置 App Secret (cred reset)",
            target=args.app_id,
            yes=args.yes,
            dry_run=args.dry_run,
            json_mode=args.json,
            detail="重置后依赖旧 App Secret 的服务会鉴权失败！",
        )
        res = client.reset_secret(args.app_id, dry_run=args.dry_run)
        if not args.dry_run and isinstance(res, dict) and isinstance(res.get("value"), str) and not getattr(args, "reveal", False):
            res = {**res, "value": mask_secret(res["value"]), "masked": True}
        emit_ok(redact_data(res, reveal=getattr(args, "reveal", False)), json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)


def _cmd_robot(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "get":
        data = client.get_robot(args.app_id)
        out = {
            "app_id": args.app_id,
            "enabled": bool(data.get("enable")),
            "bot_menu_enable": bool(data.get("botMenuEnable")),
            "card_callback_mode": ROBOT_CARD_MODE_TO_NAME.get(
                data.get("cardCallbackMode"),
                "unset" if data.get("cardCallbackMode") is None else str(data.get("cardCallbackMode")),
            ),
            "card_request_url": data.get("cardRequestUrl") or "",
            "allow_invite_by_other_app": bool(data.get("allowInviteByOtherAppSwitchOpen")),
        }
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=lambda d: render_kv(
                f"机器人能力 · {args.app_id}",
                [
                    ("启用状态", "已开启" if d["enabled"] else "未开启"),
                    ("自定义菜单", "已开启" if d["bot_menu_enable"] else "未开启"),
                    ("卡片回调模式", d["card_callback_mode"]),
                    ("卡片请求地址", d["card_request_url"] or "-"),
                    ("允许被其他应用拉群", "是" if d["allow_invite_by_other_app"] else "否"),
                ],
            ),
        )
    elif act == "enable":
        res = client.switch_robot(args.app_id, enable=True, dry_run=args.dry_run)
        emit_ok(
            res,
            json_mode=args.json,
            render_fn=_render_dry_run if args.dry_run else lambda _: print(f"已开启 {args.app_id} 机器人能力"),
        )
    elif act == "disable":
        require_high_risk_confirmation(
            action="关闭机器人能力 (robot disable)",
            target=args.app_id,
            yes=args.yes,
            dry_run=args.dry_run,
            json_mode=args.json,
        )
        res = client.switch_robot(args.app_id, enable=False, dry_run=args.dry_run)
        emit_ok(
            res,
            json_mode=args.json,
            render_fn=_render_dry_run if args.dry_run else lambda _: print(f"已关闭 {args.app_id} 机器人能力"),
        )
    elif act == "card-mode":
        mode_code = NAME_TO_ROBOT_CARD_MODE[args.mode.lower()]
        steps = [client.switch_robot_card_mode(args.app_id, callback_mode=mode_code, dry_run=args.dry_run)]
        if args.url:
            steps.append(client.check_robot_card_url(args.app_id, card_request_url=args.url, dry_run=args.dry_run))
        out = steps[0] if len(steps) == 1 else {"steps": steps}
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=_render_dry_run if args.dry_run else lambda _: print(f"已切换 {args.app_id} 卡片回调模式为 {args.mode}"),
        )
    elif act == "update-config":
        cfg = json.loads(Path(args.file).expanduser().read_text(encoding="utf-8"))
        res = client.update_robot_config(args.app_id, config=cfg, dry_run=args.dry_run)
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)


def _cmd_scope(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "list":
        items = client.get_applied_scopes(args.app_id)
        q = (args.query or "").strip().lower()
        rows = []
        for s in items:
            ident = IDENTITY_TO_NAME.get(s.get("scopeIdentityType"), str(s.get("scopeIdentityType")))
            if args.identity != "all" and ident != args.identity:
                continue
            name = str(s.get("name") or "")
            desc = str(s.get("desc") or "")
            if q and q not in name.lower() and q not in desc.lower():
                continue
            rows.append(
                {
                    "id": str(s.get("id") or ""),
                    "name": name,
                    "identity": ident,
                    "status": SCOPE_STATUS_TO_NAME.get(s.get("status"), str(s.get("status"))),
                    "biz": s.get("bizId") or "",
                    "desc": desc,
                }
            )
        emit_ok(
            rows,
            json_mode=args.json,
            meta={"total": len(rows)},
            render_fn=lambda d: render_table(
                f"已申请权限 · {args.app_id}（共 {len(d)} 项）",
                ["权限标识", "身份", "状态", "ID", "说明"],
                [[r["name"], r["identity"], r["status"], r["id"], r["desc"]] for r in d],
            ),
        )
    elif act == "search":
        all_scopes = client.get_all_scopes(args.app_id)
        q = args.keyword.strip().lower()
        matches = []
        for s in all_scopes:
            name = str(s.get("name") or "")
            desc = str(s.get("desc") or "")
            if q in name.lower() or q in desc.lower():
                idents = [IDENTITY_TO_NAME.get(t, str(t)) for t in (s.get("scopeType") or [])]
                matches.append(
                    {
                        "id": str(s.get("id") or ""),
                        "name": name,
                        "identities": idents,
                        "status": SCOPE_STATUS_TO_NAME.get(s.get("status"), str(s.get("status"))),
                        "biz": s.get("bizId") or "",
                        "desc": desc,
                    }
                )
        shown = matches[: args.limit]
        emit_ok(
            shown,
            json_mode=args.json,
            meta={"matched": len(matches), "returned": len(shown)},
            render_fn=lambda d: render_table(
                f"权限搜索结果：{args.keyword}（匹配 {len(matches)}，展示 {len(d)}）",
                ["权限标识", "支持身份", "当前状态", "ID", "说明"],
                [[r["name"], ",".join(r["identities"]), r["status"], r["id"], r["desc"]] for r in d],
            ),
        )
    elif act in ("add", "remove"):
        targets = list(args.scopes or [])
        if args.from_file:
            targets.extend(_load_lines(args.from_file))
        if not targets:
            raise ValueError("请至少指定一个权限名称/ID，或使用 --from-file")
        if act == "remove":
            require_high_risk_confirmation(
                action=f"移除 {len(targets)} 项权限 (scope remove)",
                target=args.app_id,
                yes=args.yes,
                dry_run=args.dry_run,
                json_mode=args.json,
                detail=f"待移除权限：{', '.join(targets[:8])}",
            )
        mapping = client.resolve_scope_ids(args.app_id, targets, identity=args.identity)
        res = client.update_scopes(
            args.app_id,
            app_scope_ids=mapping["appScopeIDs"],
            user_scope_ids=mapping["userScopeIDs"],
            operation="add" if act == "add" else "del",
            dry_run=args.dry_run,
        )
        out = {"resolved": mapping["resolved"], "result": res}
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=_render_dry_run
            if args.dry_run
            else lambda d: print(
                f"已为 {args.app_id} {'添加' if act == 'add' else '移除'} {len(d['resolved'])} 项权限（需创建并发布版本后生效）。"
            ),
        )


def _cmd_event(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "get":
        data = client.get_event(args.app_id)
        vtok = str(data.get("verificationToken") or "")
        ekey = str(data.get("encryptKey") or "")
        out = {
            "app_id": args.app_id,
            "event_mode": EVENT_MODE_TO_NAME.get(data.get("eventMode"), str(data.get("eventMode"))),
            "event_mode_code": data.get("eventMode"),
            "verification_url": data.get("verificationUrl") or "",
            "verification_token": vtok if args.reveal else mask_secret(vtok),
            "encrypt_key": ekey if args.reveal else mask_secret(ekey),
            "events": data.get("events") or [],
        }
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=lambda d: render_kv(
                f"事件订阅配置 · {args.app_id}",
                [
                    ("订阅模式", f"{d['event_mode']} (code={d['event_mode_code']})"),
                    ("请求地址", d["verification_url"] or "-"),
                    ("Verification Token", d["verification_token"] or "-"),
                    ("Encrypt Key", d["encrypt_key"] or "(未启用)"),
                    ("已订阅事件数", len(d["events"])),
                    ("事件列表", "\n".join(d["events"]) or "-"),
                ],
            ),
        )
    elif act == "search":
        items = client.get_all_events(args.app_id)
        q = (args.keyword or "").strip().lower()
        matched = []
        for ev in items:
            eid = str(ev.get("id") or "")
            name = str(ev.get("name") or "")
            desc = str(ev.get("description") or "")
            if q and q not in eid.lower() and q not in name.lower() and q not in desc.lower():
                continue
            rely = [str(s.get("name") or "") for s in (ev.get("relyScopes") or []) if s.get("name")]
            matched.append({"id": eid, "name": name, "biz": ev.get("bizName") or "", "rely_scopes": rely, "description": desc})
        shown = matched[: args.limit]
        emit_ok(
            shown,
            json_mode=args.json,
            meta={"matched": len(matched), "returned": len(shown)},
            render_fn=lambda d: render_table(
                f"事件目录搜索：{args.keyword or '*'}（匹配 {len(matched)}，展示 {len(d)}）",
                ["事件 Key", "名称", "业务域", "依赖权限"],
                [[r["id"], r["name"], r["biz"], ", ".join(r["rely_scopes"]) or "-"] for r in d],
            ),
        )
    elif act == "mode":
        mode_code = NAME_TO_EVENT_MODE[args.mode.lower()]
        steps = [client.switch_event_mode(args.app_id, event_mode=mode_code, dry_run=args.dry_run)]
        if args.url:
            cur = client.get_event(args.app_id)
            steps.append(
                client.check_event_url(
                    args.app_id,
                    verification_url=args.url,
                    verification_token=str(cur.get("verificationToken") or ""),
                    encrypt_key=str(cur.get("encryptKey") or "") or None,
                    dry_run=args.dry_run,
                )
            )
        out = steps[0] if len(steps) == 1 else {"steps": steps}
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=_render_dry_run if args.dry_run else lambda _: print(f"已切换 {args.app_id} 事件订阅模式为 {args.mode}"),
        )
    elif act in ("add", "remove"):
        if act == "add" and getattr(args, "with_scopes", False):
            res = add_events_with_scopes(
                client, args.app_id, list(args.events), mode=getattr(args, "mode", None), dry_run=args.dry_run
            )
            emit_ok(
                res,
                json_mode=args.json,
                render_fn=_render_dry_run
                if args.dry_run
                else lambda d: print(
                    f"已添加事件订阅：{', '.join(d['events'])}"
                    + (f"（并自动补齐依赖权限：{', '.join(d['missing_scopes'])}）" if d["missing_scopes"] else "")
                ),
            )
            return
        if act == "remove":
            require_high_risk_confirmation(
                action="取消事件订阅 (event remove)",
                target=f"{args.app_id}: {', '.join(args.events)}",
                yes=args.yes,
                dry_run=args.dry_run,
                json_mode=args.json,
            )
        cur = client.get_event(args.app_id)
        mode_code = (
            NAME_TO_EVENT_MODE[args.mode]
            if getattr(args, "mode", None)
            else int(cur.get("eventMode") or 4)
        )
        res = client.update_events(
            args.app_id,
            operation="add" if act == "add" else "del",
            events=list(args.events),
            event_mode=mode_code,
            dry_run=args.dry_run,
        )
        emit_ok(
            res,
            json_mode=args.json,
            render_fn=_render_dry_run
            if args.dry_run
            else lambda _: print(f"已{'添加' if act == 'add' else '取消'}事件订阅：{', '.join(args.events)}"),
        )
    elif act == "reset-token":
        require_high_risk_confirmation(
            action=f"{'清空' if args.clear else '重置'}事件 {args.type}",
            target=args.app_id,
            yes=args.yes,
            dry_run=args.dry_run,
            json_mode=args.json,
            detail="变更后 Webhook 解密或验签配置需同步更新。",
        )
        res = client.reset_event_token(
            args.app_id, token_type=args.type, value=args.value, clear=args.clear, dry_run=args.dry_run
        )
        if (
            not args.dry_run
            and isinstance(res, dict)
            and isinstance(res.get("value"), str)
            and res["value"]
            and not args.reveal
        ):
            res = {**res, "value": mask_secret(res["value"]), "masked": True}
        emit_ok(
            redact_data(res, reveal=args.reveal),
            json_mode=args.json,
            render_fn=_render_dry_run if args.dry_run else None,
        )


def _cmd_callback(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "get":
        data = client.get_callback(args.app_id)
        out = {
            "app_id": args.app_id,
            "callback_mode": CALLBACK_MODE_TO_NAME.get(data.get("callbackMode"), str(data.get("callbackMode"))),
            "callback_mode_code": data.get("callbackMode"),
            "verification_url": data.get("verificationUrl") or "",
            "callbacks": data.get("callbacks") or [],
        }
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=lambda d: render_kv(
                f"回调订阅配置 · {args.app_id}",
                [
                    ("回调模式", f"{d['callback_mode']} (code={d['callback_mode_code']})"),
                    ("回调地址", d["verification_url"] or "-"),
                    ("已订阅回调", "\n".join(d["callbacks"]) or "-"),
                ],
            ),
        )
    elif act == "search":
        items = client.get_all_callbacks(args.app_id)
        q = (args.keyword or "").strip().lower()
        matched = [
            {"id": str(c.get("id") or ""), "name": str(c.get("name") or ""), "biz": c.get("bizName") or "", "description": str(c.get("description") or "")}
            for c in items
            if not q or q in str(c.get("id") or "").lower() or q in str(c.get("name") or "").lower() or q in str(c.get("description") or "").lower()
        ]
        emit_ok(
            matched,
            json_mode=args.json,
            render_fn=lambda d: render_table(
                f"可用回调列表（共 {len(d)} 项）",
                ["回调 Key", "名称", "业务域", "说明"],
                [[r["id"], r["name"], r["biz"], r["description"]] for r in d],
            ),
        )
    elif act == "mode":
        mode_code = NAME_TO_CALLBACK_MODE[args.mode.lower()]
        steps = [client.switch_callback_mode(args.app_id, callback_mode=mode_code, dry_run=args.dry_run)]
        if args.url:
            steps.append(client.update_callback_url(args.app_id, verification_url=args.url, dry_run=args.dry_run))
        out = steps[0] if len(steps) == 1 else {"steps": steps}
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=_render_dry_run if args.dry_run else lambda _: print(f"已切换 {args.app_id} 回调模式为 {args.mode}"),
        )
    elif act in ("add", "remove"):
        if act == "remove":
            require_high_risk_confirmation(
                action="移除回调订阅 (callback remove)",
                target=f"{args.app_id}: {', '.join(args.callbacks)}",
                yes=args.yes,
                dry_run=args.dry_run,
                json_mode=args.json,
            )
        cur = client.get_callback(args.app_id)
        mode_code = (
            NAME_TO_CALLBACK_MODE[args.mode]
            if getattr(args, "mode", None)
            else int(cur.get("callbackMode") or 4)
        )
        res = client.update_callbacks(
            args.app_id,
            operation="add" if act == "add" else "del",
            callbacks=list(args.callbacks),
            callback_mode=mode_code,
            dry_run=args.dry_run,
        )
        emit_ok(
            res,
            json_mode=args.json,
            render_fn=_render_dry_run
            if args.dry_run
            else lambda _: print(f"已{'添加' if act == 'add' else '移除'}回调：{', '.join(args.callbacks)}"),
        )


def _cmd_security(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "get":
        data = client.get_safe_setting(args.app_id)
        out = {
            "app_id": args.app_id,
            "allowRefreshToken": bool(data.get("allowRefreshToken")),
            "redirectURL": data.get("redirectURL") or [],
            "ipWhiteList": data.get("ipWhiteList") or [],
            "safeWebURL": data.get("safeWebURL") or [],
            "safeServerDomain": data.get("safeServerDomain") or [],
            "gadgetSafeURL": data.get("gadgetSafeURL") or [],
            "schemaURL": data.get("schemaURL") or [],
        }
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=lambda d: render_kv(
                f"安全设置 · {args.app_id}",
                [
                    ("允许 refresh_token", "是" if d["allowRefreshToken"] else "否"),
                    ("重定向 URL (redirectURL)", "\n".join(d["redirectURL"]) or "-"),
                    ("IP 白名单 (ipWhiteList)", "\n".join(d["ipWhiteList"]) or "-"),
                    ("H5 可信域名 (safeWebURL)", "\n".join(d["safeWebURL"]) or "-"),
                    ("服务端安全域名 (safeServerDomain)", "\n".join(d["safeServerDomain"]) or "-"),
                    ("自定义 Schema (schemaURL)", "\n".join(d["schemaURL"]) or "-"),
                ],
            ),
        )
    elif act == "refresh-token":
        enabled = args.state == "enable"
        res = client.update_safe_setting(
            args.app_id, updates={"allowRefreshToken": enabled}, dry_run=args.dry_run
        )
        emit_ok(
            res,
            json_mode=args.json,
            render_fn=_render_dry_run if args.dry_run else lambda _: print(f"已设置 allowRefreshToken={enabled}"),
        )
    else:
        field_map = {"redirect-url": "redirectURL", "ip-whitelist": "ipWhiteList"}
        field = field_map.get(act) or args.field
        add_list = args.add or []
        rem_list = args.remove or []
        set_list = args.replace
        if not add_list and not rem_list and set_list is None:
            raise ValueError("请至少提供 --add、--remove 或 --set 参数之一")
        if set_list is not None and (add_list or rem_list):
            raise ValueError("--set 与 --add/--remove 不能同时使用")
        cur = client.get_safe_setting(args.app_id)
        nxt, diff = compute_list_mutation(
            list(cur.get(field) or []),
            add=add_list,
            remove=rem_list,
            replace=set_list,
        )
        res = client.update_safe_setting(args.app_id, updates={field: nxt}, dry_run=args.dry_run)
        out = {"field": field, "diff": diff, "next": nxt, "result": res}
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=_render_dry_run
            if args.dry_run
            else lambda d: print(
                f"已更新 {args.app_id} 的 {field}（+{len(d['diff']['added'])} / -{len(d['diff']['removed'])}，当前共 {len(d['next'])} 项）"
            ),
        )


def _cmd_version(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "list":
        data = client.list_versions(args.app_id)
        users = data.get("users") or {}
        versions = data.get("versions") or []
        rows = []
        for v in versions[: args.limit]:
            creator = (users.get(str(v.get("createUser") or "")) or {}).get("name") or str(v.get("createUser") or "")
            rows.append(
                {
                    "version": v.get("appVersion") or "",
                    "version_id": str(v.get("versionId") or ""),
                    "status": VERSION_STATUS_TO_NAME.get(v.get("versionStatus"), str(v.get("versionStatus"))),
                    "status_code": v.get("versionStatus"),
                    "creator": creator,
                    "publish_time": fmt_ts(v.get("publishTime")),
                    "remark": v.get("updateRemark") or "",
                }
            )
        nxt = suggest_next_version(versions)
        emit_ok(
            rows,
            json_mode=args.json,
            meta={"suggested_next": nxt},
            render_fn=lambda d: render_table(
                f"版本历史 · {args.app_id}（建议下一版本：{nxt}）",
                ["版本号", "Version ID", "状态", "创建人", "发布时间", "更新说明"],
                [[r["version"], r["version_id"], r["status"], r["creator"], r["publish_time"], r["remark"]] for r in d],
            ),
        )
    elif act == "get":
        emit_ok(redact_data(client.get_version(args.app_id, args.version_id)), json_mode=args.json)
    elif act == "diff":
        data = client.get_version_diff(args.app_id)
        cs = data.get("ChangeScope") or {}
        arc = data.get("applyReasonConfig") or {}
        scope_names = cs.get("scopeNames") or {}

        def _fmt_scopes(ids: list[Any]) -> list[str]:
            return [str(scope_names.get(str(x)) or x) for x in (ids or [])]

        out = {
            "app_id": args.app_id,
            "add_tenant_scopes": _fmt_scopes(cs.get("addTenantTypeScopes") or []),
            "add_user_scopes": _fmt_scopes(cs.get("addUserTypeScopes") or []),
            "remove_tenant_scopes": _fmt_scopes(cs.get("removeTenantTypeScopes") or []),
            "remove_user_scopes": _fmt_scopes(cs.get("removeUserTypeScopes") or []),
            "scope_names": scope_names,
            "is_auto_audit": bool(arc.get("isAutoAudit")),
            "raw": data,
        }
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=lambda d: render_kv(
                f"未发布变更 Diff · {args.app_id}",
                [
                    ("新增应用权限", ", ".join(d["add_tenant_scopes"]) or "无"),
                    ("新增用户权限", ", ".join(d["add_user_scopes"]) or "无"),
                    ("移除应用权限", ", ".join(d["remove_tenant_scopes"]) or "无"),
                    ("移除用户权限", ", ".join(d["remove_user_scopes"]) or "无"),
                    ("是否可免审自动通过", "是" if d["is_auto_audit"] else "否（需管理员审批）"),
                ],
            ),
        )
    elif act == "visibility":
        emit_ok(client.get_online_visible(args.app_id), json_mode=args.json)
    elif act == "audit-rule":
        emit_ok(client.get_audit_rule(args.app_id), json_mode=args.json)
    elif act == "create":
        if args.ver.lower() == "auto":
            target_ver = suggest_next_version(client.list_versions(args.app_id).get("versions") or [])
        else:
            target_ver = validate_semver(args.ver)

        online_vis = client.get_online_visible(args.app_id)
        vis_suggest = normalize_visible_range(online_vis.get("whiteList") or online_vis)
        black_suggest = normalize_visible_range(online_vis.get("blackList"))
        app_info = client.get_app(args.app_id)
        abilities = app_info.get("ability") or []
        default_ab = "bot" if "bot" in abilities else (abilities[0] if abilities else "")
        pc_ab = args.pc_ability or app_info.get("pcDefaultAbility") or default_ab
        mob_ab = args.mobile_ability or app_info.get("mobileDefaultAbility") or default_ab

        res = client.create_version(
            args.app_id,
            app_version=target_ver,
            change_log=args.changelog,
            remark=args.remark,
            visible_suggest=vis_suggest,
            black_visible_suggest=black_suggest,
            mobile_default_ability=mob_ab or None,
            pc_default_ability=pc_ab or None,
            auto_publish=False,
            dry_run=args.dry_run,
        )
        emit_ok(
            {"app_version": target_ver, "result": res},
            json_mode=args.json,
            render_fn=_render_dry_run
            if args.dry_run
            else lambda d: print(f"已创建版本 {d['app_version']} (versionId={d['result'].get('versionId', '-')})"),
        )
    elif act == "ship":
        if args.commit:
            require_high_risk_confirmation(
                action="创建并提交版本发布 (version ship --commit)",
                target=f"{args.app_id} ({args.ver})",
                yes=args.yes,
                dry_run=args.dry_run,
                json_mode=args.json,
                detail="若企业开启免审规则，提交后将直接发布上线生效！",
            )
        res = ship_version(
            client,
            args.app_id,
            version=args.ver,
            changelog=args.changelog,
            remark=args.remark,
            commit=args.commit,
            dry_run=args.dry_run,
        )
        emit_ok(
            res,
            json_mode=args.json,
            render_fn=_render_dry_run
            if args.dry_run
            else lambda d: render_kv(
                f"版本发布流 · {d['app_id']} ({d['version']})",
                [
                    ("Version ID", d["version_id"]),
                    ("是否已提交", "是" if args.commit else "否（仅创建草稿）"),
                    ("回查状态", d.get("status") or "-"),
                ],
            ),
        )
    elif act in ("commit", "cancel", "release", "delete"):
        labels = {
            "commit": ("提交版本发布/审核 (version commit)", "若企业开启免审规则，提交后将直接发布上线生效！"),
            "cancel": ("撤回版本审核 (version cancel)", ""),
            "release": ("正式全量发布版本 (version release)", ""),
            "delete": ("删除应用版本 (version delete)", ""),
        }
        title, detail = labels[act]
        require_high_risk_confirmation(
            action=title,
            target=f"{args.app_id} / version={args.version_id}",
            yes=args.yes,
            dry_run=args.dry_run,
            json_mode=args.json,
            detail=detail,
        )
        method_map = {
            "commit": client.commit_version,
            "cancel": client.cancel_commit,
            "release": client.release_version,
            "delete": client.delete_version,
        }
        res = method_map[act](args.app_id, args.version_id, dry_run=args.dry_run)

        def _render_commit_result(d: dict[str, Any]) -> None:
            if act == "commit" and d.get("isOk") is False:
                reasons = []
                if d.get("avatar") is False:
                    reasons.append("仍在使用默认头像（请先执行 `lark-dev app set-avatar <app_id> <png>` 上传自定义头像）")
                if d.get("urlConflict"):
                    reasons.append("链接预览或回调 URL 存在冲突")
                if d.get("description") is False:
                    reasons.append("应用简介未通过校验")
                msg = "；".join(reasons) or "前置校验未通过，请查看返回详情"
                print(f"提交未生效（isOk=false）：{msg}")
            emit_json(d)

        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else _render_commit_result)


def _cmd_use(_client: DeveloperClient | None, args: argparse.Namespace) -> None:
    if args.clear:
        removed = clear_default_app_id()
        emit_ok(
            {"cleared": removed},
            json_mode=args.json,
            render_fn=lambda d: print("已清除默认应用上下文。" if d["cleared"] else "当前未设置默认应用。"),
        )
        return
    if args.app_id:
        saved = set_default_app_id(args.app_id, label=args.label or "")
        emit_ok(
            saved,
            json_mode=args.json,
            render_fn=lambda d: print(
                f"已设置默认应用：{d['app_id']}" + (f" ({d['label']})" if d.get("label") else "")
            ),
        )
        return
    cur = load_context()
    try:
        effective = resolve_app_id(None)
    except ValueError:
        effective = None
    out = {"app_id": effective, "saved": cur}
    emit_ok(
        out,
        json_mode=args.json,
        render_fn=lambda d: print(
            f"当前默认应用：{d['app_id']}" if d["app_id"] else "当前未设置默认应用（可执行 `lark-dev use <app_id>`）"
        ),
    )


def _cmd_config(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "export":
        cfg = export_app_config(client, args.app_id)
        if args.out:
            out_path = Path(args.out).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            emit_ok(
                {"app_id": args.app_id, "output": str(out_path), "sections": sorted(cfg.keys())},
                json_mode=args.json,
                render_fn=lambda d: print(f"已导出 {d['app_id']} 配置快照至 {d['output']}"),
            )
            return
        emit_ok(cfg, json_mode=args.json)
    elif act == "diff":
        desired = json.loads(Path(args.file).expanduser().read_text(encoding="utf-8"))
        sections = set(args.section) if args.section else None
        current = export_app_config(client, args.app_id)
        diff = diff_app_config(current, desired, sections=sections)
        emit_ok(
            diff,
            json_mode=args.json,
            render_fn=lambda d: print("无配置差异。") if not d["has_changes"] else emit_json(d),
        )
    elif act == "apply":
        desired = json.loads(Path(args.file).expanduser().read_text(encoding="utf-8"))
        sections = set(args.section) if args.section else None
        current_cfg = None
        if args.prune:
            require_high_risk_confirmation(
                action="声明式配置高危变更 (config apply --prune)",
                target=args.app_id,
                yes=args.yes,
                dry_run=args.dry_run,
                json_mode=args.json,
                detail="启用 --prune 将移除线上多余的权限、事件、回调、通讯录成员或安全白名单条目！",
            )
        elif not args.dry_run and not args.yes:
            wants_disable = (
                ((sections is None or "robot" in sections) and isinstance(desired.get("robot"), dict) and desired["robot"].get("enabled") is False)
                or ((sections is None or "web" in sections) and isinstance(desired.get("web"), dict) and desired["web"].get("enabled") is False)
            )
            if wants_disable:
                current_cfg = export_app_config(client, args.app_id)
                preview_diff = diff_app_config(current_cfg, desired, sections=sections)
                changes = preview_diff["changes"]
                disables = []
                if changes.get("robot", {}).get("enabled", {}).get("to") is False:
                    disables.append("robot.enabled=false")
                if changes.get("web", {}).get("enabled", {}).get("to") is False:
                    disables.append("web.enabled=false")
                if disables:
                    require_high_risk_confirmation(
                        action="声明式配置高危变更 (config apply)",
                        target=args.app_id,
                        yes=args.yes,
                        dry_run=args.dry_run,
                        json_mode=args.json,
                        detail=f"配置将关闭线上已启用的核心能力：{', '.join(disables)}！",
                    )
        res = apply_app_config(
            client,
            args.app_id,
            desired,
            dry_run=args.dry_run,
            prune=args.prune,
            sections=sections,
            current=current_cfg,
        )
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)


def _cmd_bootstrap(client: DeveloperClient | None, args: argparse.Namespace) -> None:
    if args.list_presets:
        presets = list_presets()
        emit_ok(
            presets,
            json_mode=args.json,
            render_fn=lambda d: render_table(
                "内置机器人初始化预设",
                ["预设名", "说明", "应用权限数", "事件", "回调"],
                [
                    [
                        p["name"],
                        p["description"],
                        len(p["scopes_app"]),
                        ",".join(p["events"]) or "-",
                        ",".join(p["callbacks"]) or "-",
                    ]
                    for p in d
                ],
            ),
        )
        return
    if not args.name or not args.desc:
        raise ValueError("创建应用必须提供 --name 与 --desc（或传 --list-presets 查看预设）")
    assert client is not None
    res = bootstrap_bot(
        client,
        name=args.name,
        desc=args.desc,
        preset=args.preset,
        lang=args.lang,
        version=args.ver,
        changelog=args.changelog,
        dry_run=args.dry_run,
    )
    emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)


def _cmd_web(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "get":
        data = client.get_web(args.app_id)
        out = {
            "app_id": args.app_id,
            "enabled": bool(data.get("status")),
            "pc_url": data.get("pcURL") or "",
            "mobile_url": data.get("mobileURL") or "",
            "is_open_in_lark": int(data.get("is_open_in_lark") or 0),
        }
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=lambda d: render_kv(
                f"网页应用配置 · {d['app_id']}",
                [
                    ("启用状态", "已开启" if d["enabled"] else "未开启"),
                    ("桌面端主页 (pcURL)", d["pc_url"] or "-"),
                    ("移动端主页 (mobileURL)", d["mobile_url"] or "-"),
                    ("飞书内打开方式", d["is_open_in_lark"]),
                ],
            ),
        )
    elif act == "set":
        res = client.update_web(
            args.app_id,
            status=True,
            pc_url=args.pc_url,
            mobile_url=args.mobile_url,
            is_open_in_lark=args.open_in_lark,
            dry_run=args.dry_run,
        )
        emit_ok(
            res,
            json_mode=args.json,
            render_fn=_render_dry_run if args.dry_run else lambda _: print(f"已更新 {args.app_id} 网页应用配置"),
        )
    elif act == "disable":
        require_high_risk_confirmation(
            action="关闭网页应用能力 (web disable)",
            target=args.app_id,
            yes=args.yes,
            dry_run=args.dry_run,
            json_mode=args.json,
        )
        res = client.update_web(args.app_id, status=False, dry_run=args.dry_run)
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)


def _cmd_contact_range(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "get":
        data = client.get_contact_range(args.app_id)
        detail = data.get("contactRangeDetail") or {}
        out = {
            "app_id": args.app_id,
            "equal_to_visible": bool(data.get("equalToVisible")),
            "detail": normalize_visible_range(detail),
            "privilege_status": detail.get("privilegeStatus"),
        }
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=lambda d: render_kv(
                f"通讯录数据权限范围 · {d['app_id']}",
                [
                    ("与可用范围一致", "是" if d["equal_to_visible"] else "否"),
                    ("全部成员 (isAll)", d["detail"]["isAll"]),
                    ("指定成员数", len(d["detail"]["members"])),
                    ("指定部门数", len(d["detail"]["departments"])),
                    ("指定用户组数", len(d["detail"]["groups"])),
                ],
            ),
        )
    elif act == "set":
        if not args.equal_to_visible and not args.all_staff and not args.member and not args.department and not args.group:
            raise ValueError("请指定 --equal-to-visible、--all，或至少一个 --member / --department / --group")
        suggest = {
            "isAll": 1 if args.all_staff else 0,
            "members": list(args.member or []),
            "departments": list(args.department or []),
            "groups": list(args.group or []),
        }
        res = client.update_contact_range(
            args.app_id,
            contact_range_suggest=None if args.equal_to_visible else suggest,
            equal_to_visible=args.equal_to_visible,
            dry_run=args.dry_run,
        )
        emit_ok(
            res,
            json_mode=args.json,
            render_fn=_render_dry_run if args.dry_run else lambda _: print(f"已更新 {args.app_id} 通讯录数据范围"),
        )


def _cmd_role(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "list":
        items = client.list_roles(args.app_id)
        rows = []
        for item in items:
            disp = (item.get("displayName") or {}).get("value") or item.get("name") or ""
            rows.append(
                {
                    "user_id": str(item.get("id") or ""),
                    "name": disp,
                    "role": ROLE_TYPE_TO_NAME.get(item.get("roleType"), str(item.get("roleType"))),
                    "role_type": item.get("roleType"),
                }
            )
        emit_ok(
            rows,
            json_mode=args.json,
            render_fn=lambda d: render_table(
                f"应用协作者列表 · {args.app_id}（共 {len(d)} 人）",
                ["User ID", "姓名", "角色"],
                [[r["user_id"], r["name"], r["role"]] for r in d],
            ),
        )
    elif act == "add":
        rtype = NAME_TO_ROLE_TYPE[args.role.lower()]
        res = client.add_roles(args.app_id, user_ids=list(args.user_id), role_type=rtype, dry_run=args.dry_run)
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)
    elif act == "update":
        rtype = NAME_TO_ROLE_TYPE[args.role.lower()]
        res = client.update_role(args.app_id, user_id=args.user_id, role_type=rtype, dry_run=args.dry_run)
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)
    elif act == "remove":
        require_high_risk_confirmation(
            action="移除应用协作者 (role remove)",
            target=f"{args.app_id} / user={args.user_id}",
            yes=args.yes,
            dry_run=args.dry_run,
            json_mode=args.json,
        )
        res = client.delete_role(args.app_id, user_id=args.user_id, dry_run=args.dry_run)
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)


def _cmd_admins(client: DeveloperClient, args: argparse.Namespace) -> None:
    admins = client.list_admins(args.app_id)
    rows = [
        {"user_id": str(a.get("userID") or ""), "name": a.get("name") or "", "en_name": a.get("enName") or ""}
        for a in admins
    ]
    emit_ok(
        rows,
        json_mode=args.json,
        render_fn=lambda d: render_table(
            f"企业应用审核管理员 · {args.app_id}（共 {len(d)} 人）",
            ["User ID", "姓名", "英文名"],
            [[r["user_id"], r["name"], r["en_name"]] for r in d],
        ),
    )


def _cmd_visible(client: DeveloperClient, args: argparse.Namespace) -> None:
    stype = VISIBLE_SEARCH_TYPE[args.type.lower()]
    data = client.search_visible(args.query, search_type=stype, count=args.limit)
    if stype == 1:
        items = (data.get("userList") or {}).get("users") or []
    elif stype == 2:
        items = (data.get("ouList") or {}).get("ous") or []
    else:
        items = (data.get("groupList") or {}).get("groups") or []
    rows = []
    for it in items:
        rows.append(
            {
                "id": str(it.get("id") or it.get("userID") or ""),
                "name": it.get("name") or (it.get("displayName") or {}).get("value") or "",
                "desc": it.get("departmentName") or it.get("description") or "",
            }
        )
    emit_ok(
        rows,
        json_mode=args.json,
        render_fn=lambda d: render_table(
            f"组织架构搜索 ({args.type}: {args.query})，共 {len(d)} 项",
            ["ID", "名称", "部门/说明"],
            [[r["id"], r["name"], r["desc"]] for r in d],
        ),
    )


def _cmd_url_preview(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "list":
        emit_ok(client.list_url_preview_routes(args.app_id), json_mode=args.json)
    elif act == "add":
        res = client.create_url_preview_route(args.app_id, url_match_rule=args.rule, dry_run=args.dry_run)
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)
    elif act == "remove":
        require_high_risk_confirmation(
            action="删除链接预览路由 (url-preview remove)",
            target=f"{args.app_id} / route={args.route_id}",
            yes=args.yes,
            dry_run=args.dry_run,
            json_mode=args.json,
        )
        res = client.delete_url_preview_route(args.app_id, route_id=args.route_id, dry_run=args.dry_run)
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)
    elif act == "verify":
        emit_ok(client.verify_url_preview_route(args.app_id, url_match_rule=args.rule), json_mode=args.json)


def _cmd_usage(client: DeveloperClient, args: argparse.Namespace) -> None:
    if args.subaction == "overview":
        data = client.get_usage_overview(args.app_id, date=args.date)
        emit_ok(
            data,
            json_mode=args.json,
            render_fn=lambda d: render_kv(
                f"应用使用概览 · {args.app_id} ({args.date})",
                [
                    ("活跃用户 (activeUser)", (d.get("activeUser") or {}).get("value", "-")),
                    ("新增活跃 (newActiveUser)", (d.get("newActiveUser") or {}).get("value", "-")),
                    ("累计活跃 (cumulativeActiveUser)", (d.get("cumulativeActiveUser") or {}).get("value", "-")),
                ],
            ),
        )
    elif args.subaction == "trend":
        data = client.get_usage_trend(args.app_id, from_date=args.from_date, to_date=args.to_date)
        emit_ok(data, json_mode=args.json)


def _cmd_alarm(client: DeveloperClient, args: argparse.Namespace) -> None:
    if args.subaction == "list":
        emit_ok(client.list_alarms(args.app_id), json_mode=args.json)
    elif args.subaction == "update":
        if args.del_user:
            require_high_risk_confirmation(
                action="移除告警通知人 (alarm update --del-user)",
                target=f"{args.app_id}: {', '.join(args.del_user)}",
                yes=args.yes,
                dry_run=args.dry_run,
                json_mode=args.json,
            )
        res = client.update_alarms(
            args.app_id,
            add_user_ids=args.add_user or None,
            del_user_ids=args.del_user or None,
            dry_run=args.dry_run,
        )
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)


def _cmd_test_app(client: DeveloperClient, args: argparse.Namespace) -> None:
    if args.subaction == "bind":
        res = client.bind_test_app(args.app_id, test_tenant_id=args.tenant_id, dry_run=args.dry_run)
    else:
        require_high_risk_confirmation(
            action="解绑测试企业 (test-app cancel)",
            target=f"{args.app_id} / tenant={args.tenant_id}",
            yes=args.yes,
            dry_run=args.dry_run,
            json_mode=args.json,
        )
        res = client.cancel_test_app(args.app_id, test_tenant_id=args.tenant_id, dry_run=args.dry_run)
    emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)


def _cmd_msg_action(client: DeveloperClient, args: argparse.Namespace) -> None:
    if args.subaction == "get":
        emit_ok(client.get_msg_action(args.app_id), json_mode=args.json)
    else:
        payload = json.loads(Path(args.file).expanduser().read_text(encoding="utf-8"))
        res = client.update_msg_action(args.app_id, payload=payload, dry_run=args.dry_run)
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)


def _cmd_shortcut(client: DeveloperClient, args: argparse.Namespace) -> None:
    if args.subaction == "get":
        emit_ok(client.get_shortcuts(args.app_id), json_mode=args.json)
    else:
        payload = json.loads(Path(args.file).expanduser().read_text(encoding="utf-8"))
        res = client.update_shortcuts(args.app_id, payload=payload, dry_run=args.dry_run)
        emit_ok(res, json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)


def _cmd_raw(client: DeveloperClient, args: argparse.Namespace) -> None:
    method = args.method.upper()
    body = json.loads(args.data) if args.data else None
    is_write = method != "GET"
    if is_write:
        require_high_risk_confirmation(
            action=f"Raw {method} {args.path}",
            target=args.path,
            yes=args.yes,
            dry_run=args.dry_run,
            json_mode=args.json,
            detail="原始写请求可能直接修改开发者后台配置。",
        )
    res = client.request(method, args.path, body=body, write=is_write, dry_run=args.dry_run)
    emit_ok(
        redact_data(res, reveal=args.reveal),
        json_mode=args.json,
        render_fn=_render_dry_run if args.dry_run else None,
    )


# ── Parser Construction ──────────────────────────────────────────────────────


def _add_common_flags(p: argparse.ArgumentParser, *, write: bool = False, high_risk: bool = False) -> None:
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="以 JSON 格式输出结果")
    if write:
        p.add_argument("--dry-run", action="store_true", default=False, help="仅预览请求，不真正发送写操作")
    if high_risk:
        p.add_argument("--yes", action="store_true", default=False, help="显式确认高危操作")


def configure_dev_parser(parser: argparse.ArgumentParser) -> None:
    """Attach all developer console subcommands to an ArgumentParser."""
    parser.add_argument("--json", action="store_true", default=False, help="以 JSON 格式输出结果")
    parser.add_argument("--cookie-file", help="可选：后台 Cookie 文件路径（默认复用 lark auth 登录态）")
    parser.add_argument("--region", choices=list(REGIONS), help="站点区域：feishu(国内) / lark(国际)")

    domains = parser.add_subparsers(dest="domain", required=True)

    # doctor
    p_doc = domains.add_parser("doctor", help="检查登录态、CSRF Token 与开发者后台连通性")
    _add_common_flags(p_doc)
    p_doc.set_defaults(dev_handler=_cmd_doctor)

    # use (offline default app context)
    p_use = domains.add_parser("use", help="查看、设置或清除默认应用上下文 (app_id)")
    p_use.add_argument("app_id", nargs="?", default=None, help="设为默认的应用 App ID")
    p_use.add_argument("--label", default="", help="可选备注名称")
    p_use.add_argument("--clear", action="store_true", default=False, help="清除默认应用上下文")
    _add_common_flags(p_use)
    p_use.set_defaults(dev_handler=_cmd_use, no_client=True, skip_app_resolve=True)

    # config (declarative IaC: export / diff / apply)
    p_cfg = domains.add_parser("config", help="声明式配置同步（export/diff/apply）")
    s_cfg = p_cfg.add_subparsers(dest="subaction", required=True)
    p = s_cfg.add_parser("export", help="导出应用无敏感信息配置快照")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("-o", "--out", default="", help="输出 JSON 文件路径（省略则打印到标准输出）")
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_config)

    p = s_cfg.add_parser("diff", help="对比线上应用与本地配置快照差异")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("-f", "--file", required=True, help="目标配置 JSON 文件")
    p.add_argument("--section", action="append", default=[], help="仅对比指定分段，可重复")
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_config)

    p = s_cfg.add_parser("apply", help="将配置快照同步到目标应用（默认增量只增不删）")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("-f", "--file", required=True, help="目标配置 JSON 文件")
    p.add_argument("--section", action="append", default=[], help="仅同步指定分段，可重复")
    p.add_argument("--prune", action="store_true", default=False, help="[高危] 同步移除线上多余条目（须配合 --yes）")
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_config)

    # bootstrap-bot
    p_boot = domains.add_parser("bootstrap-bot", help="一键从 0 创建并初始化机器人应用")
    p_boot.add_argument("--list-presets", action="store_true", default=False, help="列出所有内置预设模板")
    p_boot.add_argument("--name", default="", help="应用名称")
    p_boot.add_argument("--desc", default="", help="应用简介")
    p_boot.add_argument("--preset", choices=sorted(PRESETS.keys()), default="im-bot", help="预设模板")
    p_boot.add_argument("--lang", default="zh_cn")
    p_boot.add_argument("--version", dest="ver", default="1.0.0")
    p_boot.add_argument("--changelog", default="Initial release")
    _add_common_flags(p_boot, write=True)
    p_boot.set_defaults(dev_handler=_cmd_bootstrap)

    # app
    p_app = domains.add_parser("app", help="应用管理（list/get/create/update-base/stop/delete）")
    s_app = p_app.add_subparsers(dest="subaction", required=True)
    p = s_app.add_parser("list", help="列出可管理的应用")
    p.add_argument("-q", "--query", default="", help="按名称或 App ID 过滤")
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_app)

    p = s_app.add_parser("get", help="查看应用详情")
    p.add_argument("app_id", nargs="?", default=None)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_app)

    p = s_app.add_parser("create", help="创建企业自建应用")
    p.add_argument("--name", required=True)
    p.add_argument("--desc", required=True)
    p.add_argument("--lang", default="zh_cn")
    p.add_argument("--avatar", default="")
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_app)

    p = s_app.add_parser("update-base", help="修改应用名称或简介")
    p.add_argument("app_id")
    p.add_argument("--name", default=None)
    p.add_argument("--desc", default=None)
    p.add_argument("--lang", default=None)
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_app)

    for act, desc in (("stop", "[高危] 停用应用"), ("delete", "[高危] 永久删除应用")):
        p = s_app.add_parser(act, help=desc)
        p.add_argument("app_id")
        _add_common_flags(p, write=True, high_risk=True)
        p.set_defaults(dev_handler=_cmd_app)

    p = s_app.add_parser("set-avatar", help="上传并更新应用头像")
    p.add_argument("app_id")
    p.add_argument("file", help="本地图片路径（PNG/JPG）")
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_app)

    # cred
    p_cred = domains.add_parser("cred", help="应用凭证（get/reset）")
    s_cred = p_cred.add_subparsers(dest="subaction", required=True)
    p = s_cred.add_parser("get", help="查看 App ID / App Secret（默认脱敏）")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--reveal", action="store_true", default=False, help="显示明文 App Secret")
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_cred)

    p = s_cred.add_parser("reset", help="[高危] 重置 App Secret")
    p.add_argument("app_id")
    p.add_argument("--reveal", action="store_true", default=False, help="显示重置后的明文 App Secret")
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_cred)

    # robot
    p_rob = domains.add_parser("robot", help="机器人能力（get/enable/disable/card-mode）")
    s_rob = p_rob.add_subparsers(dest="subaction", required=True)
    p = s_rob.add_parser("get", help="查看机器人配置")
    p.add_argument("app_id", nargs="?", default=None)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_robot)

    p = s_rob.add_parser("enable", help="开启机器人能力")
    p.add_argument("app_id")
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_robot)

    p = s_rob.add_parser("disable", help="[高危] 关闭机器人能力")
    p.add_argument("app_id")
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_robot)

    p = s_rob.add_parser("card-mode", help="切换旧版机器人卡片回调模式（长连接回调请用 `callback mode --mode websocket`）")
    p.add_argument("app_id")
    p.add_argument("--mode", choices=["webhook", "cloud_function"], required=True)
    p.add_argument("--url", default="")
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_robot)

    p = s_rob.add_parser("update-config", help="通过 JSON 文件更新机器人高级配置/菜单")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--file", required=True, help="机器人配置 JSON 文件")
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_robot)

    # scope
    p_sc = domains.add_parser("scope", help="权限范围（list/search/add/remove）")
    s_sc = p_sc.add_subparsers(dest="subaction", required=True)
    p = s_sc.add_parser("list", help="列出已申请/已开通权限")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--identity", choices=["all", "app", "user"], default="all")
    p.add_argument("-q", "--query", default="")
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_scope)

    p = s_sc.add_parser("search", help="搜索全量可开通权限")
    p.add_argument("app_id")
    p.add_argument("keyword")
    p.add_argument("--limit", type=int, default=30)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_scope)

    p = s_sc.add_parser("add", help="批量勾选/申请权限（支持权限名或 ID）")
    p.add_argument("app_id")
    p.add_argument("scopes", nargs="*")
    p.add_argument("--identity", choices=["auto", "app", "user", "both"], default="auto")
    p.add_argument("--from-file", default=None)
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_scope)

    p = s_sc.add_parser("remove", help="[高危] 批量移除权限")
    p.add_argument("app_id")
    p.add_argument("scopes", nargs="*")
    p.add_argument("--identity", choices=["auto", "app", "user", "both"], default="auto")
    p.add_argument("--from-file", default=None)
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_scope)

    # event
    p_ev = domains.add_parser("event", help="事件订阅（get/search/mode/add/remove/reset-token）")
    s_ev = p_ev.add_subparsers(dest="subaction", required=True)
    p = s_ev.add_parser("get", help="查看事件订阅配置")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--reveal", action="store_true", default=False)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_event)

    p = s_ev.add_parser("search", help="搜索可订阅事件")
    p.add_argument("app_id")
    p.add_argument("keyword", nargs="?", default="")
    p.add_argument("--limit", type=int, default=30)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_event)

    p = s_ev.add_parser("mode", help="切换事件订阅模式（websocket/webhook）")
    p.add_argument("app_id")
    p.add_argument("--mode", choices=["websocket", "webhook"], required=True)
    p.add_argument("--url", default="")
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_event)

    p = s_ev.add_parser("add", help="添加事件订阅（--with-scopes 自动补齐缺失依赖权限）")
    p.add_argument("app_id")
    p.add_argument("events", nargs="+")
    p.add_argument("--mode", choices=["websocket", "webhook"], default=None)
    p.add_argument("--with-scopes", action="store_true", default=False, help="自动检查并补齐事件依赖的 API 权限")
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_event)

    p = s_ev.add_parser("remove", help="[高危] 取消事件订阅")
    p.add_argument("app_id")
    p.add_argument("events", nargs="+")
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_event)

    p = s_ev.add_parser("reset-token", help="[高危] 重置或清空 Encrypt Key / Verification Token（不传 --value 自动生成 32 位随机串）")
    p.add_argument("app_id")
    p.add_argument("--type", choices=["encrypt_key", "verification_token"], required=True)
    p.add_argument("--value", default="", help="自定义新值（留空则自动生成 32 位随机串）")
    p.add_argument("--clear", action="store_true", default=False, help="清空而非重置（适用于关闭 Encrypt Key 加密）")
    p.add_argument("--reveal", action="store_true", default=False, help="显示重置后的明文 Token")
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_event)

    # callback
    p_cb = domains.add_parser("callback", help="回调订阅（get/search/mode/add/remove）")
    s_cb = p_cb.add_subparsers(dest="subaction", required=True)
    p = s_cb.add_parser("get", help="查看回调订阅配置")
    p.add_argument("app_id", nargs="?", default=None)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_callback)

    p = s_cb.add_parser("search", help="搜索可订阅回调")
    p.add_argument("app_id")
    p.add_argument("keyword", nargs="?", default="")
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_callback)

    p = s_cb.add_parser("mode", help="切换回调订阅模式（websocket/webhook）")
    p.add_argument("app_id")
    p.add_argument("--mode", choices=["websocket", "webhook"], required=True)
    p.add_argument("--url", default="")
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_callback)

    p = s_cb.add_parser("add", help="添加回调订阅")
    p.add_argument("app_id")
    p.add_argument("callbacks", nargs="+")
    p.add_argument("--mode", choices=["websocket", "webhook"], default=None)
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_callback)

    p = s_cb.add_parser("remove", help="[高危] 移除回调订阅")
    p.add_argument("app_id")
    p.add_argument("callbacks", nargs="+")
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_callback)

    # security
    p_sec = domains.add_parser("security", help="安全设置（get/redirect-url/ip-whitelist/safe-domain/refresh-token）")
    s_sec = p_sec.add_subparsers(dest="subaction", required=True)
    p = s_sec.add_parser("get", help="查看安全设置")
    p.add_argument("app_id", nargs="?", default=None)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_security)

    for act, help_txt in (
        ("redirect-url", "管理 OAuth 重定向 URL"),
        ("ip-whitelist", "管理 IP 白名单"),
        ("safe-domain", "管理其他安全域名白名单"),
    ):
        p = s_sec.add_parser(act, help=help_txt)
        p.add_argument("app_id")
        if act == "safe-domain":
            p.add_argument("--field", choices=list(SAFE_SETTING_LIST_FIELDS), required=True)
        p.add_argument("--add", action="append", default=[])
        p.add_argument("--remove", action="append", default=[])
        p.add_argument("--set", dest="replace", action="append", default=None)
        _add_common_flags(p, write=True)
        p.set_defaults(dev_handler=_cmd_security)

    p = s_sec.add_parser("refresh-token", help="开启或关闭 allowRefreshToken")
    p.add_argument("app_id")
    p.add_argument("state", choices=["enable", "disable"])
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_security)

    # version
    p_ver = domains.add_parser(
        "version",
        help="版本管理与发布（list/get/diff/visibility/audit-rule/create/commit/cancel/release/delete）",
    )
    s_ver = p_ver.add_subparsers(dest="subaction", required=True)
    p = s_ver.add_parser("list", help="列出历史版本")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--limit", type=int, default=20)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_version)

    p = s_ver.add_parser("get", help="查看版本详情")
    p.add_argument("app_id")
    p.add_argument("version_id")
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_version)

    for act, help_txt in (
        ("diff", "查看待发布权限/配置变更"),
        ("visibility", "查看线上可用范围"),
        ("audit-rule", "查看审批规则"),
    ):
        p = s_ver.add_parser(act, help=help_txt)
        p.add_argument("app_id", nargs="?", default=None)
        _add_common_flags(p)
        p.set_defaults(dev_handler=_cmd_version)

    p = s_ver.add_parser("create", help="创建新版本草稿（--version auto 自动递增）")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--version", dest="ver", default="auto")
    p.add_argument("--changelog", required=True)
    p.add_argument("--remark", default="")
    p.add_argument("--pc-ability", default="")
    p.add_argument("--mobile-ability", default="")
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_version)

    p = s_ver.add_parser("ship", help="一键版本发布流：查看 diff -> 创建草稿 -> 可选 --commit --yes 提交并回查状态")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--version", dest="ver", default="auto")
    p.add_argument("--changelog", required=True)
    p.add_argument("--remark", default="")
    p.add_argument("--commit", action="store_true", default=False, help="[高危] 创建后直接提交审核/发布（须配合 --yes）")
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_version)

    for act, help_txt in (
        ("commit", "[高危] 提交审核/免审发布"),
        ("cancel", "[高危] 撤回审核"),
        ("release", "[高危] 正式全量发布"),
        ("delete", "[高危] 删除草稿版本"),
    ):
        p = s_ver.add_parser(act, help=help_txt)
        p.add_argument("app_id")
        p.add_argument("version_id")
        _add_common_flags(p, write=True, high_risk=True)
        p.set_defaults(dev_handler=_cmd_version)

    # web app
    p_web = domains.add_parser("web", help="网页应用能力（get/set/disable）")
    s_web = p_web.add_subparsers(dest="subaction", required=True)
    p = s_web.add_parser("get", help="查看网页应用配置")
    p.add_argument("app_id", nargs="?", default=None)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_web)

    p = s_web.add_parser("set", help="启用并设置网页应用主页 URL")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--pc-url", default=None)
    p.add_argument("--mobile-url", default=None)
    p.add_argument("--open-in-lark", type=int, default=None, choices=[0, 1])
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_web)

    p = s_web.add_parser("disable", help="[高危] 关闭网页应用能力")
    p.add_argument("app_id", nargs="?", default=None)
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_web)

    # contact-range
    p_cr = domains.add_parser("contact-range", help="通讯录数据权限范围（get/set）")
    s_cr = p_cr.add_subparsers(dest="subaction", required=True)
    p = s_cr.add_parser("get", help="查看通讯录数据权限范围")
    p.add_argument("app_id", nargs="?", default=None)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_contact_range)

    p = s_cr.add_parser("set", help="设置通讯录数据权限范围")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--equal-to-visible", action="store_true", default=False, help="与可用范围保持一致")
    p.add_argument("--all", dest="all_staff", action="store_true", default=False, help="全部员工")
    p.add_argument("--member", action="append", default=[])
    p.add_argument("--department", action="append", default=[])
    p.add_argument("--group", action="append", default=[])
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_contact_range)

    # role
    p_role = domains.add_parser("role", help="应用协作者角色管理（list/add/update/remove）")
    s_role = p_role.add_subparsers(dest="subaction", required=True)
    p = s_role.add_parser("list", help="列出应用协作者")
    p.add_argument("app_id", nargs="?", default=None)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_role)

    p = s_role.add_parser("add", help="添加应用协作者")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--user-id", action="append", required=True)
    p.add_argument("--role", choices=["admin", "developer", "operation"], default="developer")
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_role)

    p = s_role.add_parser("update", help="修改协作者角色")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--user-id", required=True)
    p.add_argument("--role", choices=["admin", "developer", "operation"], required=True)
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_role)

    p = s_role.add_parser("remove", help="[高危] 移除应用协作者")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--user-id", required=True)
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_role)

    # admins
    p_adm = domains.add_parser("admins", help="查看企业应用审核管理员列表")
    p_adm.add_argument("app_id", nargs="?", default=None)
    _add_common_flags(p_adm)
    p_adm.set_defaults(dev_handler=_cmd_admins)

    # visible
    p_vis = domains.add_parser("visible", help="搜索组织架构成员/部门/用户组 ID")
    s_vis = p_vis.add_subparsers(dest="subaction", required=True)
    p = s_vis.add_parser("search", help="按名称搜索用户、部门或用户组")
    p.add_argument("query")
    p.add_argument("--type", choices=["user", "department", "group"], default="user")
    p.add_argument("--limit", type=int, default=20)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_visible)

    # url-preview
    p_up = domains.add_parser("url-preview", help="链接预览路由配置（list/add/remove/verify）")
    s_up = p_up.add_subparsers(dest="subaction", required=True)
    p = s_up.add_parser("list", help="列出链接预览规则")
    p.add_argument("app_id", nargs="?", default=None)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_url_preview)

    p = s_up.add_parser("add", help="新增链接预览匹配规则")
    p.add_argument("app_id")
    p.add_argument("rule")
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_url_preview)

    p = s_up.add_parser("remove", help="[高危] 删除链接预览匹配规则")
    p.add_argument("app_id")
    p.add_argument("route_id")
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_url_preview)

    p = s_up.add_parser("verify", help="校验链接预览 URL 规则")
    p.add_argument("app_id")
    p.add_argument("rule")
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_url_preview)

    # usage
    p_usg = domains.add_parser("usage", help="应用运营使用统计（overview/trend）")
    s_usg = p_usg.add_subparsers(dest="subaction", required=True)
    p = s_usg.add_parser("overview", help="查看指定日期使用概览")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--date", required=True, help="YYYY-MM-DD")
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_usage)

    p = s_usg.add_parser("trend", help="查看日期区间活跃趋势")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--from", dest="from_date", required=True, help="开始日期 YYYY-MM-DD")
    p.add_argument("--to", dest="to_date", required=True, help="结束日期 YYYY-MM-DD")
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_usage)

    # alarm
    p_al = domains.add_parser("alarm", help="应用监控告警通知人（list/update）")
    s_al = p_al.add_subparsers(dest="subaction", required=True)
    p = s_al.add_parser("list", help="列出告警通知人")
    p.add_argument("app_id", nargs="?", default=None)
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_alarm)

    p = s_al.add_parser("update", help="增删告警通知人")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--add-user", action="append", default=[])
    p.add_argument("--del-user", action="append", default=[])
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_alarm)

    # test-app
    p_ta = domains.add_parser("test-app", help="测试企业绑定管理（bind/cancel）")
    s_ta = p_ta.add_subparsers(dest="subaction", required=True)
    p = s_ta.add_parser("bind", help="绑定测试企业")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--tenant-id", required=True)
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_test_app)

    p = s_ta.add_parser("cancel", help="[高危] 解绑测试企业")
    p.add_argument("app_id", nargs="?", default=None)
    p.add_argument("--tenant-id", required=True)
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_test_app)

    # msg-action & shortcut
    for dom, handler, title in (
        ("msg-action", _cmd_msg_action, "消息快捷操作配置（get/update）"),
        ("shortcut", _cmd_shortcut, "消息快捷方式配置（get/update）"),
    ):
        p_d = domains.add_parser(dom, help=title)
        s_d = p_d.add_subparsers(dest="subaction", required=True)
        p = s_d.add_parser("get", help="查看当前配置")
        p.add_argument("app_id", nargs="?", default=None)
        _add_common_flags(p)
        p.set_defaults(dev_handler=handler)
        p = s_d.add_parser("update", help="通过 JSON 文件更新配置")
        p.add_argument("app_id", nargs="?", default=None)
        p.add_argument("--file", required=True)
        _add_common_flags(p, write=True)
        p.set_defaults(dev_handler=handler)

    # raw
    p_raw = domains.add_parser("raw", help="通用逃生通道：直接调用任意 /developers/* 端点")
    p_raw.add_argument("method", choices=["GET", "POST", "PUT", "PATCH", "DELETE"])
    p_raw.add_argument("path", help="例如 /v1/contact_range/cli_xxx")
    p_raw.add_argument("--data", default="", help="JSON 请求体")
    p_raw.add_argument("--reveal", action="store_true", default=False)
    _add_common_flags(p_raw, write=True, high_risk=True)
    p_raw.set_defaults(dev_handler=_cmd_raw)


def run_dev(args: argparse.Namespace) -> int:
    json_mode = bool(getattr(args, "json", False))
    try:
        # Resolve default app_id from `lark-dev use` context when omitted on single-app commands
        if not getattr(args, "skip_app_resolve", False) and hasattr(args, "app_id") and args.app_id is None:
            args.app_id = resolve_app_id(None)

        if getattr(args, "no_client", False) or (
            getattr(args, "domain", None) == "bootstrap-bot" and getattr(args, "list_presets", False)
        ):
            args.dev_handler(None, args)
            return 0

        with _make_client(args) as client:
            args.dev_handler(client, args)
        return 0
    except BrokenPipeError:
        return 0
    except HighRiskBlockedError as exc:
        emit_error(str(exc), json_mode=json_mode, error_type="high_risk_blocked")
        return 2
    except DeveloperError as exc:
        emit_error(str(exc), json_mode=json_mode, error_type="developer_error", code=exc.code)
        return 2 if (exc.http_status == 401 or exc.code in (401, 10001)) else 1
    except (ValueError, json.JSONDecodeError, OSError) as exc:
        emit_error(str(exc), json_mode=json_mode, error_type="validation_error")
        return 1


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    """Register `lark dev` (alias `lark developer`) on LarkAgentX main CLI."""
    p = subparsers.add_parser(
        "dev",
        aliases=["developer"],
        help="飞书 / Lark 开发者后台配置 CLI（应用、凭证、机器人、权限、事件、回调、安全设置、版本发布）",
    )
    configure_dev_parser(p)
    p.set_defaults(fn=run_dev)


def build_standalone_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lark-dev",
        description="飞书 / Lark 开发者后台自动化配置 CLI（基于 LarkAgentX）",
    )
    configure_dev_parser(parser)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = build_standalone_parser()
    args = parser.parse_args(argv)
    rc = run_dev(args)
    if argv is None:
        sys.exit(rc)
    return rc


if __name__ == "__main__":
    main()

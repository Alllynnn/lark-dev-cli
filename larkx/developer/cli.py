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
    ROBOT_CARD_MODE_TO_NAME,
    SAFE_SETTING_LIST_FIELDS,
    SCOPE_STATUS_TO_NAME,
    VERSION_STATUS_TO_NAME,
)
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
        emit_ok(redact_data(res), json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)


def _cmd_robot(client: DeveloperClient, args: argparse.Namespace) -> None:
    act = args.subaction
    if act == "get":
        data = client.get_robot(args.app_id)
        out = {
            "app_id": args.app_id,
            "enabled": bool(data.get("enable")),
            "bot_menu_enable": bool(data.get("botMenuEnable")),
            "card_callback_mode": ROBOT_CARD_MODE_TO_NAME.get(
                data.get("cardCallbackMode"), str(data.get("cardCallbackMode"))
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
        mode_code = NAME_TO_CALLBACK_MODE[args.mode.lower()]
        steps = [client.switch_robot_card_mode(args.app_id, callback_mode=mode_code, dry_run=args.dry_run)]
        if args.url:
            steps.append(client.check_robot_card_url(args.app_id, card_request_url=args.url, dry_run=args.dry_run))
        out = steps[0] if len(steps) == 1 else {"steps": steps}
        emit_ok(
            out,
            json_mode=args.json,
            render_fn=_render_dry_run if args.dry_run else lambda _: print(f"已切换 {args.app_id} 卡片回调模式为 {args.mode}"),
        )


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
            action=f"重置事件 {args.type}",
            target=args.app_id,
            yes=args.yes,
            dry_run=args.dry_run,
            json_mode=args.json,
            detail="重置后 Webhook 解密或验签配置需同步更新。",
        )
        res = client.reset_event_token(args.app_id, token_type=args.type, value=args.value, dry_run=args.dry_run)
        emit_ok(redact_data(res), json_mode=args.json, render_fn=_render_dry_run if args.dry_run else None)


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
        out = {
            "app_id": args.app_id,
            "add_tenant_scopes": cs.get("addTenantTypeScopes") or [],
            "add_user_scopes": cs.get("addUserTypeScopes") or [],
            "remove_tenant_scopes": cs.get("removeTenantTypeScopes") or [],
            "remove_user_scopes": cs.get("removeUserTypeScopes") or [],
            "scope_names": cs.get("scopeNames") or {},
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

    # app
    p_app = domains.add_parser("app", help="应用管理（list/get/create/update-base/stop/delete）")
    s_app = p_app.add_subparsers(dest="subaction", required=True)
    p = s_app.add_parser("list", help="列出可管理的应用")
    p.add_argument("-q", "--query", default="", help="按名称或 App ID 过滤")
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_app)

    p = s_app.add_parser("get", help="查看应用详情")
    p.add_argument("app_id")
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

    # cred
    p_cred = domains.add_parser("cred", help="应用凭证（get/reset）")
    s_cred = p_cred.add_subparsers(dest="subaction", required=True)
    p = s_cred.add_parser("get", help="查看 App ID / App Secret（默认脱敏）")
    p.add_argument("app_id")
    p.add_argument("--reveal", action="store_true", default=False, help="显示明文 App Secret")
    _add_common_flags(p)
    p.set_defaults(dev_handler=_cmd_cred)

    p = s_cred.add_parser("reset", help="[高危] 重置 App Secret")
    p.add_argument("app_id")
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_cred)

    # robot
    p_rob = domains.add_parser("robot", help="机器人能力（get/enable/disable/card-mode）")
    s_rob = p_rob.add_subparsers(dest="subaction", required=True)
    p = s_rob.add_parser("get", help="查看机器人配置")
    p.add_argument("app_id")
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

    p = s_rob.add_parser("card-mode", help="切换机器人卡片回调模式")
    p.add_argument("app_id")
    p.add_argument("--mode", choices=["websocket", "webhook"], required=True)
    p.add_argument("--url", default="")
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_robot)

    # scope
    p_sc = domains.add_parser("scope", help="权限范围（list/search/add/remove）")
    s_sc = p_sc.add_subparsers(dest="subaction", required=True)
    p = s_sc.add_parser("list", help="列出已申请/已开通权限")
    p.add_argument("app_id")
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
    p.add_argument("app_id")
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

    p = s_ev.add_parser("add", help="添加事件订阅")
    p.add_argument("app_id")
    p.add_argument("events", nargs="+")
    p.add_argument("--mode", choices=["websocket", "webhook"], default=None)
    _add_common_flags(p, write=True)
    p.set_defaults(dev_handler=_cmd_event)

    p = s_ev.add_parser("remove", help="[高危] 取消事件订阅")
    p.add_argument("app_id")
    p.add_argument("events", nargs="+")
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_event)

    p = s_ev.add_parser("reset-token", help="[高危] 重置 Encrypt Key 或 Verification Token")
    p.add_argument("app_id")
    p.add_argument("--type", choices=["encrypt_key", "verification_token"], required=True)
    p.add_argument("--value", default="")
    _add_common_flags(p, write=True, high_risk=True)
    p.set_defaults(dev_handler=_cmd_event)

    # callback
    p_cb = domains.add_parser("callback", help="回调订阅（get/search/mode/add/remove）")
    s_cb = p_cb.add_subparsers(dest="subaction", required=True)
    p = s_cb.add_parser("get", help="查看回调订阅配置")
    p.add_argument("app_id")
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
    p.add_argument("app_id")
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
    p.add_argument("app_id")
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
        p.add_argument("app_id")
        _add_common_flags(p)
        p.set_defaults(dev_handler=_cmd_version)

    p = s_ver.add_parser("create", help="创建新版本草稿（--version auto 自动递增）")
    p.add_argument("app_id")
    p.add_argument("--version", dest="ver", default="auto")
    p.add_argument("--changelog", required=True)
    p.add_argument("--remark", default="")
    p.add_argument("--pc-ability", default="")
    p.add_argument("--mobile-ability", default="")
    _add_common_flags(p, write=True)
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
        with _make_client(args) as client:
            args.dev_handler(client, args)
        return 0
    except HighRiskBlockedError as exc:
        emit_error(str(exc), json_mode=json_mode, error_type="high_risk_blocked")
        return 2
    except DeveloperError as exc:
        emit_error(str(exc), json_mode=json_mode, error_type="developer_error", code=exc.code)
        return 2 if exc.code in (401, 10001, 10003) else 1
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

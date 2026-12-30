"""CLI subcommands for Feishu / Lark Cloud Docs, Drive, and Wiki."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys
from typing import Any, Callable, Optional

from ..auth import AuthExpired, LarkAuth
from ..developer.safety import HighRiskBlockedError, require_high_risk_confirmation


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _fmt_ts(ts: Any) -> str:
    try:
        v = int(ts or 0)
        if v > 10_000_000_000:
            v //= 1000
        if v <= 0:
            return ''
        return datetime.fromtimestamp(v).strftime('%Y-%m-%d %H:%M')
    except Exception:
        return ''


def _make_client(args: argparse.Namespace):
    from .client import LarkDocsClient

    auth = LarkAuth()
    return LarkDocsClient(auth, tenant_origin=getattr(args, 'origin', None))


def _run_safe(fn: Callable[[argparse.Namespace], int], args: argparse.Namespace) -> int:
    try:
        return fn(args)
    except (ValueError, FileNotFoundError, AuthExpired, RuntimeError) as exc:
        if getattr(args, 'json', False):
            _print_json({'ok': False, 'error': str(exc)})
        else:
            print(f'错误: {exc}', file=sys.stderr)
        return 1


def _confirm_high_risk(
    action_desc: str,
    *,
    yes: bool,
    json_mode: bool,
    dry_run: bool,
    plan_payload: dict,
) -> Optional[int]:
    if dry_run:
        out = {'dry_run': True, **plan_payload}
        if json_mode:
            _print_json(out)
        else:
            print(f'[DRY-RUN] {action_desc}')
            for k, v in plan_payload.items():
                print(f'  {k}: {v}')
        return 0
    try:
        require_high_risk_confirmation(
            action=plan_payload.get('action', 'docs_write'),
            target=action_desc,
            yes=yes,
            dry_run=False,
            json_mode=json_mode,
        )
    except HighRiskBlockedError as exc:
        if json_mode:
            _print_json({'ok': False, 'blocked': True, 'error': str(exc)})
        else:
            print(str(exc), file=sys.stderr)
        return 2
    return None


def _print_drive_items(items: list) -> None:
    if not items:
        print('暂无文档/文件')
        return
    for item in items:
        ts = _fmt_ts(item.get('edit_time') or item.get('create_time'))
        tok = item.get('obj_token') or item.get('token') or ''
        kind = item.get('type_name') or str(item.get('type') or '')
        print(f"{tok}\t{kind:<8}\t{ts:<16}\t{item.get('name') or '(未命名)'}")


# ---------------------------------------------------------------------------
# `lark doc ...`
# ---------------------------------------------------------------------------


def cmd_doc(args: argparse.Namespace) -> int:
    action = args.doc_action

    if action == 'ls':
        client = _make_client(args)
        if args.folder:
            from .client import parse_doc_target
            folder_token = parse_doc_target(args.folder)['token']
            res = client.list_folder(folder_token)
        else:
            res = client.list_my_space(limit=args.limit)
        if args.json:
            _print_json(res)
            return 0
        _print_drive_items(res.get('items') or [])
        return 0

    if action == 'star':
        client = _make_client(args)
        res = client.list_starred(limit=args.limit)
        if args.json:
            _print_json(res)
            return 0
        _print_drive_items(res.get('items') or [])
        return 0

    if action == 'trash':
        client = _make_client(args)
        res = client.list_trash(limit=args.limit)
        if args.json:
            _print_json(res)
            return 0
        _print_drive_items(res.get('items') or [])
        return 0

    if action == 'search':
        client = _make_client(args)
        query = ' '.join(args.query)
        res = client.search_docs(query, offset=args.offset, count=args.count)
        if args.json:
            _print_json(res)
            return 0
        items = res.get('items') or []
        if not items:
            print(f'未搜到包含 "{query}" 的云文档')
            return 0
        for item in items:
            ts = _fmt_ts(item.get('edit_time'))
            kind = item.get('type_name') or str(item.get('type') or '')
            title = (item.get('title') or '').replace('<em>', '').replace('</em>', '')
            print(f"{item.get('token')}\t{kind:<8}\t{ts:<16}\t{title}")
        return 0

    if action == 'read':
        client = _make_client(args)
        res = client.read_docx(args.target)
        if args.out:
            out_path = Path(args.out).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(res.get('markdown') or '', encoding='utf-8')
            if args.json:
                _print_json({**res, 'saved_to': str(out_path)})
            else:
                print(f"已导出 Markdown 到 {out_path}（{res.get('block_count', 0)} 个块）")
            return 0
        if args.json:
            _print_json(res)
            return 0
        print(res.get('markdown') or '')
        return 0

    if action == 'export':
        if args.dry_run:
            out = {
                'dry_run': True,
                'action': 'export_doc',
                'target': args.target,
                'format': args.format,
                'doc_type': args.type or 'auto',
                'out': args.out or '',
            }
            _print_json(out) if args.json else print(f"[DRY-RUN] 导出文档 {args.target} 为 {args.format} -> {args.out or '(仅生成任务)'}")
            return 0
        client = _make_client(args)
        res = client.export_doc(
            args.target,
            file_extension=args.format,
            doc_type=args.type,
            out_path=args.out,
        )
        if args.json:
            _print_json(res)
        else:
            if res.get('saved_to'):
                print(f"已导出: {res['saved_to']} ({res.get('size', 0)} 字节)")
            else:
                print(f"导出任务完成: file_token={res.get('file_token')} name={res.get('file_name')}")
        return 0

    if action == 'download':
        client = _make_client(args)
        from .client import parse_doc_target
        tok = parse_doc_target(args.file_token)['token']
        res = client.download_file(tok, args.out)
        if args.json:
            _print_json(res)
        else:
            print(f"已下载: {res['saved_to']} ({res.get('size', 0)} 字节)")
        return 0

    if action == 'create':
        if args.dry_run:
            out = {
                'dry_run': True,
                'action': 'create_object',
                'name': args.name,
                'doc_type': args.type,
                'parent_token': args.parent or '(root)',
            }
            _print_json(out) if args.json else print(f"[DRY-RUN] 创建 {args.type}: {args.name}")
            return 0
        client = _make_client(args)
        res = client.create_object(args.name, doc_type=args.type, parent_token=args.parent or '')
        if args.json:
            _print_json(res)
        else:
            print(f"已创建 {args.type}: {args.name} token={res.get('token') or res.get('obj_token') or '-'} {res.get('url') or ''}")
        return 0

    if action == 'mkdir':
        if args.dry_run:
            out = {
                'dry_run': True,
                'action': 'create_folder',
                'name': args.name,
                'parent_token': args.parent or '(root)',
            }
            _print_json(out) if args.json else print(f"[DRY-RUN] 创建文件夹: {args.name}")
            return 0
        client = _make_client(args)
        res = client.create_folder(args.name, parent_token=args.parent or '')
        if args.json:
            _print_json(res)
        else:
            print(f"已创建文件夹: {args.name} token={res.get('token') or '-'}")
        return 0

    if action == 'rename':
        if args.dry_run:
            out = {'dry_run': True, 'action': 'rename', 'token': args.token, 'name': args.name}
            _print_json(out) if args.json else print(f"[DRY-RUN] 重命名 {args.token} -> {args.name}")
            return 0
        client = _make_client(args)
        res = client.rename(args.token, args.name)
        if args.json:
            _print_json(res)
        else:
            print(f'已重命名 {args.token} -> {args.name}')
        return 0

    if action == 'rm':
        rc = _confirm_high_risk(
            f'将云文档节点 {args.token} 移入回收站',
            yes=bool(args.yes),
            json_mode=bool(args.json),
            dry_run=bool(args.dry_run),
            plan_payload={'action': 'remove_doc', 'token': args.token},
        )
        if rc is not None:
            return rc
        client = _make_client(args)
        res = client.remove(args.token)
        if args.json:
            _print_json(res)
        else:
            print(f'已将 {args.token} 移入回收站')
        return 0

    return 1


# ---------------------------------------------------------------------------
# `lark wiki ...`
# ---------------------------------------------------------------------------


def cmd_wiki(args: argparse.Namespace) -> int:
    action = args.wiki_action
    client = _make_client(args)

    if action == 'spaces':
        res = client.list_wiki_spaces(size=args.size)
        if args.json:
            _print_json(res)
            return 0
        spaces = res.get('spaces') or []
        if not spaces:
            print('暂无知识库空间')
            return 0
        for sp in spaces:
            desc = (sp.get('description') or '').replace('\n', ' ')[:60]
            print(f"{sp.get('space_id')}\t{sp.get('space_name')}\t{desc}")
        return 0

    if action == 'tree':
        res = client.get_wiki_tree(args.space_id)
        if args.json:
            _print_json(res)
            return 0
        items = res.get('items') or []
        if not items:
            print(f'知识库 {args.space_id} 暂无节点')
            return 0
        for item in items:
            indent = '  ' * int(item.get('depth', 0))
            kind = item.get('obj_type_name') or str(item.get('obj_type') or '')
            print(f"{indent}- {item.get('title') or '(未命名)'} [{kind}] wiki={item.get('wiki_token')} obj={item.get('obj_token')}")
        return 0

    if action == 'node':
        from .client import parse_doc_target
        tok = parse_doc_target(args.wiki_token)['token']
        res = client.get_wiki_node(tok)
        if args.json:
            _print_json(res)
            return 0
        print(
            f"title={res.get('title')}  wiki_token={res.get('wiki_token')}  "
            f"obj_token={res.get('obj_token')}  obj_type={res.get('obj_type_name') or res.get('obj_type')}  "
            f"space_id={res.get('space_id')}"
        )
        return 0

    return 1


# ---------------------------------------------------------------------------
# Parser registration
# ---------------------------------------------------------------------------


def add_docs_parsers(subparsers) -> None:
    """Register `lark doc` and `lark wiki` subcommands."""

    def _wrap(handler):
        return lambda args: _run_safe(handler, args)

    p = subparsers.add_parser('doc', help='飞书云文档 / 云空间 CLI（读取/搜索/浏览/导出/管理）', allow_abbrev=False)
    p.add_argument('--origin', help='可选指定租户域名（如 https://tenant.feishu.cn），默认自动发现')
    ds = p.add_subparsers(dest='doc_action', required=True)

    sp = ds.add_parser('ls', help='列出我的空间或指定文件夹下的文档')
    sp.add_argument('folder', nargs='?', help='文件夹 token 或 URL；省略则列我的空间')
    sp.add_argument('--limit', type=int, default=50)
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_doc))

    sp = ds.add_parser('star', help='列出星标/置顶云文档')
    sp.add_argument('--limit', type=int, default=50)
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_doc))

    sp = ds.add_parser('trash', help='列出回收站文档')
    sp.add_argument('--limit', type=int, default=50)
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_doc))

    sp = ds.add_parser('search', help='全文搜索云文档 / 表格 / 多维表格 / 知识库')
    sp.add_argument('query', nargs='+')
    sp.add_argument('--offset', type=int, default=0)
    sp.add_argument('--count', type=int, default=20)
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_doc))

    sp = ds.add_parser('read', help='读取飞书 Docx / Wiki 文档并转为 Markdown')
    sp.add_argument('target', help='文档 token 或完整飞书文档/知识库 URL')
    sp.add_argument('-o', '--out', help='保存 Markdown 到指定文件路径')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_doc))

    sp = ds.add_parser('export', help='导出云文档为 docx / pdf / xlsx / csv 并下载')
    sp.add_argument('target', help='文档 token 或 URL')
    sp.add_argument('--format', choices=['docx', 'pdf', 'xlsx', 'csv'], default='docx')
    sp.add_argument('--type', choices=['docx', 'doc', 'sheet', 'bitable'], help='显式指定源文档类型（默认自动识别）')
    sp.add_argument('-o', '--out', help='保存文件路径或目录')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_doc))

    sp = ds.add_parser('download', help='直接下载云盘文件到本地')
    sp.add_argument('file_token', help='文件 token 或 /file/... URL')
    sp.add_argument('-o', '--out', required=True, help='本地保存路径')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_doc))

    sp = ds.add_parser('create', help='在云空间新建文档/表格/多维表格/思维笔记/幻灯片')
    sp.add_argument('name', help='文档名称')
    sp.add_argument('--type', choices=['docx', 'sheet', 'bitable', 'mindnote', 'slides'], default='docx')
    sp.add_argument('--parent', help='父文件夹 token（默认我的空间根目录）')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_doc))

    sp = ds.add_parser('mkdir', help='在云空间新建文件夹')
    sp.add_argument('name', help='文件夹名称')
    sp.add_argument('--parent', help='父文件夹 token（默认我的空间根目录）')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_doc))

    sp = ds.add_parser('rename', help='重命名云文档/文件夹节点')
    sp.add_argument('token', help='节点 token')
    sp.add_argument('name', help='新名称')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_doc))

    sp = ds.add_parser('rm', help='将云文档/文件夹移入回收站（高危，需 --yes）', allow_abbrev=False)
    sp.add_argument('token', help='节点 token')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--yes', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_doc))

    # wiki
    wp = subparsers.add_parser('wiki', help='飞书知识库空间与目录树 CLI')
    wp.add_argument('--origin', help='可选指定租户域名（如 https://tenant.feishu.cn），默认自动发现')
    ws = wp.add_subparsers(dest='wiki_action', required=True)

    sp = ws.add_parser('spaces', help='列出有权限访问的知识库空间')
    sp.add_argument('--size', type=int, default=50)
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_wiki))

    sp = ws.add_parser('tree', help='查看知识库完整目录树')
    sp.add_argument('space_id')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_wiki))

    sp = ws.add_parser('node', help='解析知识库节点对应的实际文档 token 与类型')
    sp.add_argument('wiki_token', help='wiki_token 或 /wiki/... URL')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_wiki))

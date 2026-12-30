"""CLI subcommands for Feishu / Lark Web IM capabilities."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import sys
from typing import Any, Callable, Optional

from ..auth import AuthExpired, LarkAuth
from ..client import LarkClient
from ..developer.safety import HighRiskBlockedError, require_high_risk_confirmation
from ..storage import Storage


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


def _make_actions(client: Optional[LarkClient] = None):
    from .actions import LarkIMActions

    cli = client or LarkClient(LarkAuth())
    return cli, LarkIMActions(cli)


def _confirm_high_risk(
    action_desc: str,
    *,
    yes: bool,
    json_mode: bool,
    dry_run: bool,
    plan_payload: dict,
) -> Optional[int]:
    """Return exit code if execution should stop (0 for dry-run, 2 for declined/non-interactive), else None."""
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
            action=plan_payload.get('action', 'im_write'),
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


def _run_safe(fn: Callable[[argparse.Namespace], int], args: argparse.Namespace) -> int:
    try:
        return fn(args)
    except (ValueError, FileNotFoundError, AuthExpired, RuntimeError) as exc:
        if getattr(args, 'json', False):
            _print_json({'ok': False, 'error': str(exc)})
        else:
            print(f'错误: {exc}', file=sys.stderr)
        return 1


def _read_text_input(text_parts: Optional[list], file_path: Optional[str], use_stdin: bool) -> str:
    if use_stdin:
        return sys.stdin.read()
    if file_path:
        with open(file_path, 'r', encoding='utf-8') as fp:
            return fp.read()
    return ' '.join(text_parts or [])


# ---------------------------------------------------------------------------
# Media sending
# ---------------------------------------------------------------------------


def cmd_send_image(args: argparse.Namespace) -> int:
    if args.dry_run:
        out = {
            'dry_run': True,
            'action': 'send_image',
            'chat_id': args.chat_id,
            'source': args.image,
            'root_id': args.root or '',
        }
        if args.json:
            _print_json(out)
        else:
            print(f"[DRY-RUN] 发送图片到 chat_id={args.chat_id}: {args.image}")
        return 0
    client = LarkClient(LarkAuth())
    res = client.send_image(args.chat_id, args.image, root_id=args.root)
    try:
        Storage().save_message(
            {
                'msg_id': res['msg_id'],
                'chat_id': args.chat_id,
                'chat_type': 0,
                'scope': 'topic' if args.root else 'chat',
                'anchor': args.root or '',
                'from_id': client.auth.user_id,
                'msg_type': 2,
                'msg_type_name': 'POST',
                'content': f"[图片] imageKey={res['image_key']}",
                'create_time': int(datetime.now().timestamp()),
            },
            sender_name='我',
            direction='out',
        )
    except Exception:
        pass
    if args.json:
        _print_json(res)
    else:
        print(f"已发送图片 msg_id={res['msg_id']} image_key={res['image_key']}")
    return 0


def cmd_send_file(args: argparse.Namespace) -> int:
    if args.dry_run:
        out = {
            'dry_run': True,
            'action': 'send_file',
            'chat_id': args.chat_id,
            'source': args.file,
            'file_name': args.name or '',
            'root_id': args.root or '',
        }
        if args.json:
            _print_json(out)
        else:
            print(f"[DRY-RUN] 发送文件到 chat_id={args.chat_id}: {args.file}")
        return 0
    client = LarkClient(LarkAuth())
    res = client.send_file(args.chat_id, args.file, file_name=args.name, root_id=args.root)
    try:
        Storage().save_message(
            {
                'msg_id': res['msg_id'],
                'chat_id': args.chat_id,
                'chat_type': 0,
                'scope': 'topic' if args.root else 'chat',
                'anchor': args.root or '',
                'from_id': client.auth.user_id,
                'msg_type': 3,
                'msg_type_name': 'FILE',
                'content': f"[文件] {res['file_name']} ({res['file_mime']}, {res['file_size']}字节, key={res['file_key']})",
                'create_time': int(datetime.now().timestamp()),
            },
            sender_name='我',
            direction='out',
        )
    except Exception:
        pass
    if args.json:
        _print_json(res)
    else:
        print(f"已发送文件 msg_id={res['msg_id']} file_key={res['file_key']} ({res['file_name']})")
    return 0


# ---------------------------------------------------------------------------
# Reactions
# ---------------------------------------------------------------------------


def cmd_react(args: argparse.Namespace) -> int:
    _, actions = _make_actions()
    if getattr(args, 'remove', False):
        res = actions.unreact(args.msg_id, args.emoji)
        verb = '已取消表情回复'
    else:
        res = actions.react(args.msg_id, args.emoji)
        verb = '已添加表情回复'
    if args.json:
        _print_json(res)
    else:
        print(f'{verb}: msg_id={args.msg_id} emoji={args.emoji}')
    return 0


def cmd_unreact(args: argparse.Namespace) -> int:
    _, actions = _make_actions()
    res = actions.unreact(args.msg_id, args.emoji)
    if args.json:
        _print_json(res)
    else:
        print(f'已取消表情回复: msg_id={args.msg_id} emoji={args.emoji}')
    return 0


def cmd_reactions(args: argparse.Namespace) -> int:
    _, actions = _make_actions()
    res = actions.list_reactions(args.msg_id)
    if args.json:
        _print_json(res)
        return 0
    items = res.get('reactions') or []
    if not items:
        print(f'消息 {args.msg_id} 暂无表情回复')
        return 0
    for item in items:
        users = ','.join(item.get('user_ids') or [])
        print(f"{item.get('emoji_type')}\tx{item.get('count', 0)}\t{users}")
    return 0


# ---------------------------------------------------------------------------
# Edit / Recall / Merge-Forward
# ---------------------------------------------------------------------------


def cmd_edit(args: argparse.Namespace) -> int:
    text = _read_text_input(args.text, args.file, args.stdin)
    if not text.strip():
        raise ValueError('编辑内容不能为空')
    if args.dry_run:
        out = {
            'dry_run': True,
            'action': 'edit_message',
            'msg_id': args.msg_id,
            'title': args.title or '',
            'markdown': bool(args.md),
            'text_preview': text[:120],
        }
        if args.json:
            _print_json(out)
        else:
            print(f'[DRY-RUN] 编辑消息 msg_id={args.msg_id}: {text[:80]}')
        return 0
    _, actions = _make_actions()
    res = actions.edit_message(args.msg_id, text, title=args.title, markdown=bool(args.md))
    if args.json:
        _print_json(res)
    else:
        print(f'已编辑消息 msg_id={args.msg_id}')
    return 0


def cmd_recall(args: argparse.Namespace) -> int:
    rc = _confirm_high_risk(
        f'撤回消息 msg_id={args.msg_id}',
        yes=bool(args.yes),
        json_mode=bool(args.json),
        dry_run=bool(args.dry_run),
        plan_payload={'action': 'recall_message', 'msg_id': args.msg_id},
    )
    if rc is not None:
        return rc
    _, actions = _make_actions()
    res = actions.recall_message(args.msg_id)
    if args.json:
        _print_json(res)
    else:
        print(f'已撤回消息 msg_id={args.msg_id}')
    return 0


def cmd_forward(args: argparse.Namespace) -> int:
    rc = _confirm_high_risk(
        f'合并转发 {len(args.msg_ids)} 条消息至会话 {args.to_chat_id}',
        yes=bool(args.yes),
        json_mode=bool(args.json),
        dry_run=bool(args.dry_run),
        plan_payload={
            'action': 'merge_forward',
            'to_chat_ids': [args.to_chat_id],
            'message_ids': list(args.msg_ids),
        },
    )
    if rc is not None:
        return rc
    _, actions = _make_actions()
    res = actions.merge_forward(args.msg_ids, [args.to_chat_id])
    if args.json:
        _print_json(res)
    else:
        print(f'已合并转发 {len(args.msg_ids)} 条消息 -> chat_id={args.to_chat_id}')
    return 0


# ---------------------------------------------------------------------------
# Read-state / Urgent / Pin / Thread / Search-msg
# ---------------------------------------------------------------------------


def cmd_read_state(args: argparse.Namespace) -> int:
    _, actions = _make_actions()
    res = actions.get_read_state(args.chat_id, args.msg_id, need_users=not args.no_users)
    if args.json:
        _print_json(res)
        return 0
    print(f"消息 {args.msg_id} (chat={args.chat_id}): 已读 {res.get('read_count', 0)} / 未读 {res.get('unread_count', 0)}")
    if res.get('read_user_ids'):
        print('  已读用户:', ', '.join(res['read_user_ids']))
    if res.get('unread_user_ids'):
        print('  未读用户:', ', '.join(res['unread_user_ids']))
    return 0


def cmd_urgent(args: argparse.Namespace) -> int:
    select_type = None
    if args.all:
        select_type = 'all'
    elif args.unread:
        select_type = 'unread'
    elif args.users:
        select_type = 'some'
    else:
        select_type = 'unread'

    rc = _confirm_high_risk(
        f"发送加急提醒 (type={args.type}, target={select_type}, chat={args.chat_id}, msg={args.msg_id})",
        yes=bool(args.yes),
        json_mode=bool(args.json),
        dry_run=bool(args.dry_run),
        plan_payload={
            'action': 'send_urgent',
            'chat_id': args.chat_id,
            'msg_id': args.msg_id,
            'urgent_type': args.type,
            'select_type': select_type,
            'chatter_ids': list(args.users or []),
        },
    )
    if rc is not None:
        return rc
    _, actions = _make_actions()
    res = actions.send_urgent(
        args.chat_id,
        args.msg_id,
        chatter_ids=args.users,
        urgent_type=args.type,
        select_type=select_type,
        urgent_message=args.message,
    )
    if args.json:
        _print_json(res)
    else:
        print(f"已发送加急提醒 (type={args.type}) msg_id={args.msg_id}")
    return 0


def cmd_urgent_status(args: argparse.Namespace) -> int:
    _, actions = _make_actions()
    res = actions.get_urgent_status(args.msg_ids)
    _print_json(res)
    return 0


def cmd_pin(args: argparse.Namespace) -> int:
    if args.pin_action == 'list':
        _, actions = _make_actions()
        res = actions.list_pins(args.chat_id, count=args.count, page_token=args.page_token or '')
        if args.json:
            _print_json(res)
            return 0
        pins = res.get('pins') or []
        if not pins:
            print(f'会话 {args.chat_id} 暂无置顶 (Pin)')
            return 0
        for item in pins:
            ts = _fmt_ts(item.get('create_time'))
            top_flag = '[TOP] ' if item.get('is_top') else ''
            ref = item.get('msg_id') or item.get('url') or ''
            print(f"{top_flag}pin_id={item.get('pin_id')}\ttype={item.get('type')}\tref={ref}\t{ts}")
        return 0

    if args.pin_action == 'add':
        if args.replace_oldest:
            rc = _confirm_high_risk(
                f'置顶消息 msg_id={args.msg_id} 到 chat_id={args.chat_id}（并替换最早一条置顶）',
                yes=bool(args.yes),
                json_mode=bool(args.json),
                dry_run=bool(args.dry_run),
                plan_payload={
                    'action': 'pin_message',
                    'chat_id': args.chat_id,
                    'msg_id': args.msg_id,
                    'replace_oldest': True,
                },
            )
            if rc is not None:
                return rc
        elif args.dry_run:
            out = {
                'dry_run': True,
                'action': 'pin_message',
                'chat_id': args.chat_id,
                'msg_id': args.msg_id,
                'replace_oldest': False,
            }
            _print_json(out) if args.json else print(f"[DRY-RUN] 置顶消息 msg_id={args.msg_id} 到 chat_id={args.chat_id}")
            return 0
        _, actions = _make_actions()
        res = actions.pin_message(args.chat_id, args.msg_id, replace_oldest=bool(args.replace_oldest))
        if args.json:
            _print_json(res)
        else:
            print(f"已置顶消息 msg_id={args.msg_id} (pin_id={res.get('pin_id') or '-'})")
        return 0

    if args.pin_action == 'remove':
        rc = _confirm_high_risk(
            f'移除会话 {args.chat_id} 的置顶 pin_id={args.pin_id}',
            yes=bool(args.yes),
            json_mode=bool(args.json),
            dry_run=bool(args.dry_run),
            plan_payload={'action': 'unpin', 'chat_id': args.chat_id, 'pin_id': args.pin_id},
        )
        if rc is not None:
            return rc
        _, actions = _make_actions()
        res = actions.unpin(args.chat_id, args.pin_id)
        if args.json:
            _print_json(res)
        else:
            print(f'已移除置顶 pin_id={args.pin_id}')
        return 0
    return 1


def cmd_thread(args: argparse.Namespace) -> int:
    _, actions = _make_actions()
    res = actions.get_thread(args.root_msg_id, count=args.count, start=args.start)
    if args.json:
        _print_json(res)
        return 0
    root = res.get('root') or {}
    if root:
        print(f"[主贴] [{_fmt_ts(root.get('create_time'))}] {root.get('from_id')}: {root.get('content', '')}")
    for m in res.get('messages') or []:
        ts = _fmt_ts(m.get('create_time'))
        content = (m.get('content') or '').replace('\n', ' ')
        shown = content[:140] + ('…' if len(content) > 140 else '')
        print(f"  {m.get('position', 0):>4} [{ts}] {m.get('from_id')}: {shown}")
    return 0


def cmd_search_msg(args: argparse.Namespace) -> int:
    _, actions = _make_actions()
    query = ' '.join(args.query)
    res = actions.search_messages(
        query,
        chat_id=args.chat,
        creator_id=args.sender,
        limit=args.limit,
        pagination_token=args.page_token or '',
    )
    if args.json:
        _print_json(res)
        return 0
    items = res.get('results') or []
    if not items:
        print(f'未搜到包含 "{query}" 的消息')
        return 0
    for item in items:
        ts = _fmt_ts(item.get('create_time'))
        summary = (item.get('summary') or '').replace('\n', ' ')
        print(f"[{ts}] chat={item.get('chat_id')} msg={item.get('msg_id')} from={item.get('from_id')}: {summary[:140]}")
    if res.get('has_more') and res.get('pagination_token'):
        print(f"还有更多结果，可使用 --page-token {res['pagination_token']}")
    return 0


# ---------------------------------------------------------------------------
# Inbox / Mute / Group / Favorites / Custom Status
# ---------------------------------------------------------------------------


def cmd_inbox(args: argparse.Namespace) -> int:
    _, actions = _make_actions()
    res = actions.list_inbox(count=args.count, unread_only=bool(args.unread_only), feed_type=args.feed_type)
    if args.json:
        _print_json(res)
        return 0
    items = res.get('items') or []
    if not items:
        print('暂无会话卡片' + ('（仅未读）' if args.unread_only else ''))
        return 0
    for item in items:
        unread = item.get('unread_count', 0)
        badge = f'[未读:{unread}]' if unread else '[已读]'
        muted = ' [静音]' if item.get('is_muted') else ''
        ts = _fmt_ts(item.get('update_time'))
        preview = (item.get('last_msg_preview') or '').replace('\n', ' ')[:80]
        print(f"{item.get('chat_id')}\t{badge}{muted}\t{item.get('name') or '(未命名)'}\t{ts}\t{preview}")
    return 0


def cmd_mute(args: argparse.Namespace) -> int:
    _, actions = _make_actions()
    mute = not bool(args.unmute)
    res = actions.set_chat_mute(args.chat_id, mute=mute, mute_at_all=bool(args.mute_at_all))
    if args.json:
        _print_json(res)
    else:
        print(f"{'已静音' if mute else '已取消静音'}会话 chat_id={args.chat_id}")
    return 0


def cmd_group(args: argparse.Namespace) -> int:
    action = args.group_action
    if action == 'create':
        if args.dry_run:
            out = {
                'dry_run': True,
                'action': 'create_group',
                'name': args.name,
                'member_ids': list(args.members or []),
                'desc': args.desc or '',
                'thread_mode': bool(args.thread_mode),
                'public': bool(args.public),
            }
            _print_json(out) if args.json else print(f"[DRY-RUN] 创建群聊 name={args.name!r} members={args.members or []}")
            return 0
        _, actions = _make_actions()
        res = actions.create_group(
            args.name,
            member_ids=args.members,
            desc=args.desc or '',
            thread_mode=bool(args.thread_mode),
            is_public=bool(args.public),
        )
        if args.json:
            _print_json(res)
        else:
            print(f"已创建群聊 chat_id={res.get('chat_id')} name={args.name}")
        return 0

    if action == 'members':
        _, actions = _make_actions()
        res = actions.list_members(args.chat_id, limit=args.limit, cursor=args.cursor)
        if args.json:
            _print_json(res)
            return 0
        for m in res.get('members') or []:
            print(f"{m.get('user_id')}\t{m.get('name') or m.get('en_name') or '-'}\t{m.get('type') or ''}")
        return 0

    if action == 'add-member':
        if args.dry_run:
            out = {'dry_run': True, 'action': 'add_members', 'chat_id': args.chat_id, 'member_ids': list(args.user_ids)}
            _print_json(out) if args.json else print(f"[DRY-RUN] 向群 {args.chat_id} 添加成员: {args.user_ids}")
            return 0
        _, actions = _make_actions()
        res = actions.add_members(args.chat_id, args.user_ids)
        if args.json:
            _print_json(res)
        else:
            print(f"已向群 {args.chat_id} 添加 {len(args.user_ids)} 名成员")
        return 0

    if action == 'remove-member':
        rc = _confirm_high_risk(
            f'从群 {args.chat_id} 移除成员 {args.user_ids}',
            yes=bool(args.yes),
            json_mode=bool(args.json),
            dry_run=bool(args.dry_run),
            plan_payload={'action': 'remove_members', 'chat_id': args.chat_id, 'member_ids': list(args.user_ids)},
        )
        if rc is not None:
            return rc
        _, actions = _make_actions()
        res = actions.remove_members(args.chat_id, args.user_ids)
        if args.json:
            _print_json(res)
        else:
            print(f"已从群 {args.chat_id} 移除 {len(args.user_ids)} 名成员")
        return 0

    if action == 'update':
        if not any(v is not None for v in (args.name, args.desc, args.announcement)):
            raise ValueError('至少需指定 --name / --desc / --announcement 之一')
        if args.dry_run:
            out = {
                'dry_run': True,
                'action': 'update_group',
                'chat_id': args.chat_id,
                'name': args.name,
                'desc': args.desc,
                'announcement': args.announcement,
            }
            _print_json(out) if args.json else print(f"[DRY-RUN] 更新群信息 chat_id={args.chat_id}")
            return 0
        _, actions = _make_actions()
        res = actions.update_group(args.chat_id, name=args.name, desc=args.desc, announcement=args.announcement)
        if args.json:
            _print_json(res)
        else:
            print(f'已更新群 {args.chat_id} 信息')
        return 0

    if action == 'tabs':
        _, actions = _make_actions()
        res = actions.list_tabs(args.chat_id)
        if args.json:
            _print_json(res)
            return 0
        for tab in res.get('tabs') or []:
            print(f"tab_id={tab.get('id')}\ttype={tab.get('type')}\tname={tab.get('name')}\t{tab.get('url') or ''}")
        return 0

    if action == 'add-tab':
        if args.dry_run:
            out = {'dry_run': True, 'action': 'add_url_tab', 'chat_id': args.chat_id, 'name': args.name, 'url': args.url}
            _print_json(out) if args.json else print(f"[DRY-RUN] 为群 {args.chat_id} 添加标签页 {args.name} -> {args.url}")
            return 0
        _, actions = _make_actions()
        res = actions.add_url_tab(args.chat_id, args.name, args.url)
        if args.json:
            _print_json(res)
        else:
            print(f"已添加群标签页: {args.name} ({res.get('tab_id') or '-'})")
        return 0

    if action == 'delete-tab':
        rc = _confirm_high_risk(
            f'删除群 {args.chat_id} 标签页 tab_id={args.tab_id}',
            yes=bool(args.yes),
            json_mode=bool(args.json),
            dry_run=bool(args.dry_run),
            plan_payload={'action': 'delete_tab', 'chat_id': args.chat_id, 'tab_id': args.tab_id},
        )
        if rc is not None:
            return rc
        _, actions = _make_actions()
        res = actions.delete_tab(args.chat_id, args.tab_id)
        if args.json:
            _print_json(res)
        else:
            print(f'已删除群标签页 tab_id={args.tab_id}')
        return 0
    return 1


def cmd_fav(args: argparse.Namespace) -> int:
    action = args.fav_action
    if action == 'list':
        _, actions = _make_actions()
        res = actions.list_favorites(count=args.count, last_id=args.last_id)
        if args.json:
            _print_json(res)
            return 0
        items = res.get('items') or []
        if not items:
            print('暂无收藏记录')
            return 0
        for item in items:
            ts = _fmt_ts(item.get('create_time'))
            print(f"fav_id={item.get('id')}\ttype={item.get('type')}\t{ts}\t{item.get('preview') or ''}")
        return 0

    if action == 'add':
        if args.dry_run:
            out = {'dry_run': True, 'action': 'add_favorite', 'chat_id': args.chat_id, 'msg_id': args.msg_id}
            _print_json(out) if args.json else print(f"[DRY-RUN] 收藏消息 msg_id={args.msg_id} (chat={args.chat_id})")
            return 0
        _, actions = _make_actions()
        res = actions.add_favorite(args.chat_id, args.msg_id)
        if args.json:
            _print_json(res)
        else:
            print(f"已收藏消息 msg_id={args.msg_id}")
        return 0

    if action == 'remove':
        rc = _confirm_high_risk(
            f'删除收藏条目 {args.fav_ids}',
            yes=bool(args.yes),
            json_mode=bool(args.json),
            dry_run=bool(args.dry_run),
            plan_payload={'action': 'remove_favorite', 'fav_ids': list(args.fav_ids)},
        )
        if rc is not None:
            return rc
        _, actions = _make_actions()
        res = actions.remove_favorite(args.fav_ids)
        if args.json:
            _print_json(res)
        else:
            print(f"已删除 {len(args.fav_ids)} 条收藏")
        return 0
    return 1


def cmd_status(args: argparse.Namespace) -> int:
    action = args.status_action
    if action == 'list':
        _, actions = _make_actions()
        res = actions.list_statuses()
        if args.json:
            _print_json(res)
            return 0
        items = res.get('statuses') or []
        if not items:
            print('暂无自定义状态')
            return 0
        for item in items:
            flag = '[生效中] ' if item.get('active') else ''
            dnd = ' [免打扰]' if item.get('is_dnd') else ''
            end = _fmt_ts(item.get('end_time'))
            end_str = f' (至 {end})' if item.get('active') and end else ''
            print(f"{flag}id={item.get('id')}\t{item.get('title')}{dnd}{end_str}\ticon={item.get('icon_key')}")
        return 0

    if action == 'create':
        if args.dry_run:
            out = {'dry_run': True, 'action': 'create_status', 'title': args.title, 'icon_key': args.icon, 'dnd': bool(args.dnd)}
            _print_json(out) if args.json else print(f"[DRY-RUN] 新建状态 {args.title!r} (icon={args.icon}, dnd={args.dnd})")
            return 0
        _, actions = _make_actions()
        res = actions.create_status(args.title, icon_key=args.icon, dnd=bool(args.dnd))
        if args.json:
            _print_json(res)
        else:
            print(f"已创建自定义状态: {args.title} (id={res.get('status_id') or '-'})")
        return 0

    if action == 'set':
        if args.dry_run:
            out = {
                'dry_run': True,
                'action': 'activate_status',
                'status_id': args.status_id,
                'duration_minutes': args.duration,
                'dnd': args.dnd,
            }
            _print_json(out) if args.json else print(f"[DRY-RUN] 开启状态 id={args.status_id} 持续 {args.duration} 分钟")
            return 0
        _, actions = _make_actions()
        res = actions.activate_status(args.status_id, duration_minutes=args.duration, dnd=args.dnd)
        if args.json:
            _print_json(res)
        else:
            print(f"已开启自定义状态 id={args.status_id}（持续 {args.duration} 分钟）")
        return 0

    if action == 'clear':
        if args.dry_run:
            out = {'dry_run': True, 'action': 'clear_status', 'status_id': args.status_id or ''}
            _print_json(out) if args.json else print(f"[DRY-RUN] 清除当前自定义状态 ({args.status_id or '所有生效中'})")
            return 0
        _, actions = _make_actions()
        res = actions.clear_status(status_id=args.status_id)
        if args.json:
            _print_json(res)
        else:
            cleared = res.get('cleared_ids') or []
            print(f"已清除自定义状态: {', '.join(cleared) if cleared else '当前无生效状态'}")
        return 0

    if action == 'delete':
        rc = _confirm_high_risk(
            f'删除自定义状态 id={args.status_id}',
            yes=bool(args.yes),
            json_mode=bool(args.json),
            dry_run=bool(args.dry_run),
            plan_payload={'action': 'delete_status', 'status_id': args.status_id},
        )
        if rc is not None:
            return rc
        _, actions = _make_actions()
        res = actions.delete_status(args.status_id)
        if args.json:
            _print_json(res)
        else:
            print(f'已删除自定义状态 id={args.status_id}')
        return 0
    return 1


# ---------------------------------------------------------------------------
# Parser registration
# ---------------------------------------------------------------------------


def add_im_parsers(subparsers) -> None:
    """Register all enhanced Web IM subcommands onto the root `lark` parser."""

    def _wrap(handler):
        return lambda args: _run_safe(handler, args)

    # send-image
    p = subparsers.add_parser('send-image', help='上传并发送图片消息（支持本地文件或 img_* key）')
    p.add_argument('chat_id')
    p.add_argument('image', help='本地图片路径或已有的 img_* key')
    p.add_argument('--root', help='话题/线程根消息 id')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_send_image))

    # send-file
    p = subparsers.add_parser('send-file', help='上传并发送文件消息（支持本地文件或 file_* key）')
    p.add_argument('chat_id')
    p.add_argument('file', help='本地文件路径或已有的 file_* key')
    p.add_argument('--name', help='覆盖发送展示的文件名')
    p.add_argument('--root', help='话题/线程根消息 id')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_send_file))

    # react / unreact / reactions
    p = subparsers.add_parser('react', help='给消息添加或取消表情回复（如 THUMBSUP, DONE, JIAYI）')
    p.add_argument('msg_id')
    p.add_argument('emoji', help='飞书表情类型名（如 THUMBSUP / OK / DONE / SMILE）')
    p.add_argument('--remove', action='store_true', help='改为取消该表情回复')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_react))

    p = subparsers.add_parser('unreact', help='取消消息的表情回复')
    p.add_argument('msg_id')
    p.add_argument('emoji')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_unreact))

    p = subparsers.add_parser('reactions', help='查看消息的在线表情回复列表')
    p.add_argument('msg_id')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_reactions))

    # edit / recall / forward
    p = subparsers.add_parser('edit', help='编辑已发送的文本/富文本消息')
    p.add_argument('msg_id')
    p.add_argument('text', nargs='*')
    p.add_argument('--title', help='富文本标题')
    p.add_argument('--md', action='store_true', help='按 Markdown 富文本格式渲染')
    p.add_argument('--file', help='从文件读取正文')
    p.add_argument('--stdin', action='store_true', help='从标准输入读取正文')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_edit))

    p = subparsers.add_parser('recall', help='撤回自己发送的消息（高危，需 --yes）', allow_abbrev=False)
    p.add_argument('msg_id')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--yes', action='store_true')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_recall))

    p = subparsers.add_parser('forward', help='合并转发多条消息到指定会话（需 --yes）', allow_abbrev=False)
    p.add_argument('to_chat_id', help='目标会话 chat_id')
    p.add_argument('msg_ids', nargs='+', help='要合并转发的一条或多条 msg_id')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--yes', action='store_true')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_forward))

    # read-state
    p = subparsers.add_parser('read-state', help='查询消息已读/未读统计与人员列表')
    p.add_argument('chat_id')
    p.add_argument('msg_id')
    p.add_argument('--no-users', action='store_true', help='仅查计数，不拉取用户 ID 列表')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_read_state))

    # urgent / urgent-status
    p = subparsers.add_parser('urgent', help='发送消息加急提醒（高危，需 --yes）', allow_abbrev=False)
    p.add_argument('chat_id')
    p.add_argument('msg_id')
    p.add_argument('--type', choices=['app', 'sms', 'phone'], default='app', help='加急渠道，默认 app')
    target_grp = p.add_mutually_exclusive_group()
    target_grp.add_argument('--users', nargs='+', help='指定加急用户 ID 列表')
    target_grp.add_argument('--unread', action='store_true', help='加急所有未读成员（默认）')
    target_grp.add_argument('--all', action='store_true', help='加急群内全部成员')
    p.add_argument('--message', help='附加提醒说明')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--yes', action='store_true')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_urgent))

    p = subparsers.add_parser('urgent-status', help='查询消息加急确认状态')
    p.add_argument('msg_ids', nargs='+')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_urgent_status))

    # pin
    p = subparsers.add_parser('pin', help='管理会话置顶消息 (Pin)', allow_abbrev=False)
    ps = p.add_subparsers(dest='pin_action', required=True)
    sp = ps.add_parser('list', help='列出会话置顶')
    sp.add_argument('chat_id')
    sp.add_argument('--count', type=int, default=50)
    sp.add_argument('--page-token')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_pin))

    sp = ps.add_parser('add', help='置顶一条消息（--replace-oldest 为高危操作，需 --yes）', allow_abbrev=False)
    sp.add_argument('chat_id')
    sp.add_argument('msg_id')
    sp.add_argument('--replace-oldest', action='store_true')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--yes', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_pin))

    sp = ps.add_parser('remove', help='移除置顶（需 --yes）', allow_abbrev=False)
    sp.add_argument('chat_id')
    sp.add_argument('pin_id')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--yes', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_pin))

    # thread
    p = subparsers.add_parser('thread', help='拉取完整话题/线程上下文消息')
    p.add_argument('root_msg_id', help='话题根消息 msg_id')
    p.add_argument('--start', type=int, default=1)
    p.add_argument('--count', type=int, default=50)
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_thread))

    # search-msg
    p = subparsers.add_parser('search-msg', help='云端全文搜索消息记录')
    p.add_argument('query', nargs='+')
    p.add_argument('--chat', help='限定会话 chat_id')
    p.add_argument('--from', dest='sender', help='限定发送人 user_id')
    p.add_argument('--limit', type=int, default=20)
    p.add_argument('--page-token', help='翻页 token')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_search_msg))

    # inbox
    p = subparsers.add_parser('inbox', help='查看在线消息收件箱 / 未读会话列表')
    p.add_argument('--unread-only', action='store_true', help='仅显示未读会话')
    p.add_argument('--count', type=int, default=30)
    p.add_argument('--feed-type', choices=['inbox', 'done'], default='inbox')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_inbox))

    # mute
    p = subparsers.add_parser('mute', help='设置或取消会话免打扰')
    p.add_argument('chat_id')
    p.add_argument('--unmute', action='store_true', help='取消免打扰')
    p.add_argument('--mute-at-all', action='store_true', help='同时静音 @所有人')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=_wrap(cmd_mute))

    # group
    p = subparsers.add_parser('group', help='群聊管理（建群/成员/改名/标签页）')
    gs = p.add_subparsers(dest='group_action', required=True)

    sp = gs.add_parser('create', help='创建新群聊')
    sp.add_argument('name', help='群名称')
    sp.add_argument('--members', nargs='*', help='初始成员 user_id 列表')
    sp.add_argument('--desc', default='', help='群描述')
    sp.add_argument('--thread-mode', action='store_true', help='创建为话题群模式')
    sp.add_argument('--public', action='store_true', help='设为公开群')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_group))

    sp = gs.add_parser('members', help='查看群成员列表')
    sp.add_argument('chat_id')
    sp.add_argument('--limit', type=int, default=50)
    sp.add_argument('--cursor', type=int, default=0)
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_group))

    sp = gs.add_parser('add-member', help='拉人进群')
    sp.add_argument('chat_id')
    sp.add_argument('user_ids', nargs='+')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_group))

    sp = gs.add_parser('remove-member', help='移出群成员（高危，需 --yes）', allow_abbrev=False)
    sp.add_argument('chat_id')
    sp.add_argument('user_ids', nargs='+')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--yes', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_group))

    sp = gs.add_parser('update', help='修改群名称/描述/公告')
    sp.add_argument('chat_id')
    sp.add_argument('--name')
    sp.add_argument('--desc')
    sp.add_argument('--announcement')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_group))

    sp = gs.add_parser('tabs', help='查看群顶栏标签页')
    sp.add_argument('chat_id')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_group))

    sp = gs.add_parser('add-tab', help='新增群 URL 标签页')
    sp.add_argument('chat_id')
    sp.add_argument('name')
    sp.add_argument('url')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_group))

    sp = gs.add_parser('delete-tab', help='删除群标签页（需 --yes）', allow_abbrev=False)
    sp.add_argument('chat_id')
    sp.add_argument('tab_id')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--yes', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_group))

    # fav
    p = subparsers.add_parser('fav', help='个人收藏夹管理', allow_abbrev=False)
    fs = p.add_subparsers(dest='fav_action', required=True)

    sp = fs.add_parser('list', help='查看收藏列表')
    sp.add_argument('--count', type=int, default=30)
    sp.add_argument('--last-id', type=int, default=0)
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_fav))

    sp = fs.add_parser('add', help='收藏一条消息')
    sp.add_argument('chat_id')
    sp.add_argument('msg_id')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_fav))

    sp = fs.add_parser('remove', help='删除收藏条目（需 --yes）', allow_abbrev=False)
    sp.add_argument('fav_ids', nargs='+')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--yes', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_fav))

    # status
    p = subparsers.add_parser('status', help='个人自定义在线状态管理', allow_abbrev=False)
    ss = p.add_subparsers(dest='status_action', required=True)

    sp = ss.add_parser('list', help='查看自定义状态列表与当前生效状态')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_status))

    sp = ss.add_parser('create', help='新建自定义状态')
    sp.add_argument('title', help='状态文案（如 专注编码）')
    sp.add_argument('--icon', default='GeneralInMeetingBusy', help='图标 key，默认 GeneralInMeetingBusy')
    sp.add_argument('--dnd', action='store_true', help='开启勿扰模式')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_status))

    sp = ss.add_parser('set', help='开启指定自定义状态')
    sp.add_argument('status_id')
    sp.add_argument('--duration', type=int, default=60, help='持续分钟数，默认 60')
    dnd_grp = sp.add_mutually_exclusive_group()
    dnd_grp.add_argument('--dnd', dest='dnd', action='store_true', default=None, help='开启勿扰')
    dnd_grp.add_argument('--no-dnd', dest='dnd', action='store_false', help='关闭勿扰')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_status))

    sp = ss.add_parser('clear', help='清除当前生效的自定义状态')
    sp.add_argument('status_id', nargs='?', help='可选指定状态 id；省略则清除全部当前生效状态')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_status))

    sp = ss.add_parser('delete', help='删除自定义状态（需 --yes）', allow_abbrev=False)
    sp.add_argument('status_id')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--yes', action='store_true')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(fn=_wrap(cmd_status))

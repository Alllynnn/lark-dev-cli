import gzip
import re
import zlib
from protobuf_to_dict import protobuf_to_dict
from . import proto_pb2 as P

try:
    from . import lark_all_pb2 as _LARK_ALL_PB2
    _RTE = _LARK_ALL_PB2.entities.RichTextElement
except Exception:
    _LARK_ALL_PB2 = None
    _RTE = None

_UNSUPPORTED_PLACEHOLDER_PATTERNS = (
    re.compile(
        r"^(?:the|your)?\s*current\s+version\s+(?:doesn['’]t|does\s+not)\s+support\s+viewing\s+this\s+message[\s.!。！]*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^please\s+(?:upgrade|update)\b.*\bview\s+this\s+message[\s.!。！]*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:当前版本|该版本|此版本)?(?:暂)?不支持查看(?:此|该|这条)?消息(?:[，,。.\s]*请升级.*)?[\s.!。！]*$",
    ),
)

REACTION_PUSH_CMDS = (27, 137)


def is_unsupported_message_placeholder(text: str) -> bool:
    """Return True when the entire message body is Feishu's client-version downgrade placeholder."""
    raw = str(text or '').strip()
    if not raw:
        return False
    cleaned = re.sub(r'^\s*\[富文本\]\s*', '', raw).strip().strip('"\'“”‘’').strip()
    if not cleaned or len(cleaned) > 160:
        return False
    return any(p.match(cleaned) for p in _UNSUPPORTED_PLACEHOLDER_PATTERNS)


MAX_DECOMPRESSED_BYTES = 16 * 1024 * 1024


def _bounded_decompress(payload: bytes, wbits: int, max_bytes: int) -> bytes:
    decomp = zlib.decompressobj(wbits)
    out = decomp.decompress(payload, max_bytes + 1)
    if len(out) > max_bytes or decomp.unconsumed_tail:
        raise ValueError(f'Decompressed payload exceeds safety limit ({max_bytes} bytes)')
    tail = decomp.flush(max_bytes + 1 - len(out))
    if len(out) + len(tail) > max_bytes:
        raise ValueError(f'Decompressed payload exceeds safety limit ({max_bytes} bytes)')
    return out + tail


def _maybe_decompress_payload(payload: bytes, encoding: str = '', headers=None, max_bytes: int = MAX_DECOMPRESSED_BYTES) -> bytes:
    """Transparently decompress gzip/deflate WS frame or packet payloads with a strict size cap."""
    if not payload:
        return payload
    enc = (encoding or '').strip().lower()
    if not enc and headers:
        for h in headers:
            k = (getattr(h, 'key', '') if not isinstance(h, dict) else h.get('key', '')) or ''
            v = (getattr(h, 'value', '') if not isinstance(h, dict) else h.get('value', '')) or ''
            if k.strip().lower() in ('content-encoding', 'encoding', 'x-content-encoding', 'payload-encoding'):
                enc = v.strip().lower()
                if enc:
                    break
    if enc == 'gzip' or payload[:2] == b'\x1f\x8b':
        try:
            return _bounded_decompress(payload, 16 + zlib.MAX_WBITS, max_bytes)
        except ValueError:
            raise
        except Exception:
            if enc == 'gzip':
                raise
    if enc in ('deflate', 'zlib'):
        try:
            return _bounded_decompress(payload, zlib.MAX_WBITS, max_bytes)
        except ValueError:
            raise
        except Exception:
            return _bounded_decompress(payload, -zlib.MAX_WBITS, max_bytes)
    return payload


MSG_TYPE_NAMES = {
    0: 'UNKNOWN', 2: 'POST', 3: 'FILE', 4: 'TEXT', 5: 'IMAGE', 6: 'SYSTEM',
    7: 'AUDIO', 8: 'EMAIL', 9: 'SHARE_GROUP_CHAT', 10: 'STICKER',
    11: 'MERGE_FORWARD', 12: 'CALENDAR', 13: 'CLOUD_FILE', 14: 'CARD',
    15: 'MEDIA', 16: 'SHARE_CALENDAR_EVENT', 17: 'HONGBAO',
    18: 'GENERAL_CALENDAR', 19: 'VIDEO_CHAT', 20: 'LOCATION',
    22: 'COMMERCIALIZED_HONGBAO', 23: 'SHARE_USER_CARD', 24: 'TODO', 25: 'FOLDER',
}
CHAT_TYPE_NAMES = {0: 'UNKNOWN', 1: 'P2P', 2: 'GROUP', 3: 'TOPIC_GROUP'}
# Chat.ChatMode 的 THREAD / THREAD_V2;新建的话题群是 GROUP + 这两种模式,旧版话题群才是 TOPIC_GROUP
THREAD_CHAT_MODES = (2, 3)


def enum_to_int(value):
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        names = P.entities.Message.Type.keys()
        if value in names:
            return P.entities.Message.Type.Value(value)
        try:
            return int(value)
        except ValueError:
            return 0
    return 0


def is_thread_chat(chat_info: dict) -> bool:
    """话题群里每条根消息自成一个话题。chat_info 为 chats.PullChatsByIdsRequest 返回的单个会话。"""
    return enum_to_int(chat_info.get('chatMode', 0)) in THREAD_CHAT_MODES or enum_to_int(chat_info.get('type', 0)) == 3


def resolve_scope(msg_id: str, msg_type: int, chat_type: int, root_id: str, thread_id: str, thread_chat: bool=False) -> tuple:
    """返回 (scope, anchor):anchor 是回复时的 --root,也是 agent 的会话边界。"""
    if chat_type == 1:
        return ('chat', '')
    if root_id and root_id != '0':
        return ('topic', thread_id or root_id)
    # 话题群的根消息本身就开启一个话题(建群等系统提示除外);普通群每条消息也带 threadId=自身 id,不能据此判断
    if (thread_chat or chat_type == 3) and msg_type != 6:
        return ('topic', msg_id or '')
    return ('chat', '')


def extract_rich_text(rich_text_dict):
    TAG_PLACEHOLDERS = {2: '[图片]', 5: '[@]', 10: '[表情]', 18: '[视频]', 22: '[文档]'}
    BLOCK_TAGS = {3, 23, 24, 25, 28, 29, 44, 45, 46}
    parts = []
    try:
        dictionary = (rich_text_dict.get('elements') or {}).get('dictionary') or {}
        if not dictionary:
            return ''
        element_ids = rich_text_dict.get('elementIds') or []
        visited = set()

        def _render_node(eid):
            if eid in visited or eid not in dictionary:
                return
            visited.add(eid)
            v = dictionary[eid]
            tag = v.get('tag', 1)
            prop = v.get('property')
            child_ids = v.get('childIds') or []

            emitted = False
            if prop:
                if tag in (1, 3, 7, 8, 9):
                    tp = P.TextProperty()
                    try:
                        tp.ParseFromString(prop)
                        if tp.content:
                            parts.append(tp.content)
                            emitted = True
                    except Exception:
                        pass
                elif tag == 5:
                    ap = P.AtProperty()
                    try:
                        ap.ParseFromString(prop)
                        if ap.content:
                            parts.append(ap.content)
                            emitted = True
                    except Exception:
                        pass
                elif tag == 6 and _RTE is not None:
                    anc = _RTE.AnchorProperty()
                    try:
                        anc.ParseFromString(prop)
                        href = (anc.href or anc.pcHref or anc.iosHref or anc.androidHref or '').strip()
                        label = (anc.content or anc.textContent or '').strip()
                        if href and label and label != href and href not in label:
                            parts.append(f'{label} ({href})')
                            emitted = True
                        elif href or label:
                            parts.append(href or label)
                            emitted = True
                    except Exception:
                        pass
                elif tag == 17:
                    if _RTE is not None:
                        lp = _RTE.LinkProperty()
                        try:
                            lp.ParseFromString(prop)
                            url = (lp.url or lp.pcUrl or lp.iosUrl or lp.androidUrl or '').strip()
                            if url:
                                parts.append(url)
                                emitted = True
                        except Exception:
                            pass
                    if not emitted:
                        tp = P.TextProperty()
                        try:
                            tp.ParseFromString(prop)
                            if tp.content:
                                parts.append(tp.content)
                                emitted = True
                        except Exception:
                            pass
                elif tag == 31 and _RTE is not None:
                    cb = _RTE.CodeBlockProperty()
                    try:
                        cb.ParseFromString(prop)
                        if cb.content:
                            parts.append(f'\n```\n{cb.content}\n```\n')
                            emitted = True
                    except Exception:
                        pass
                elif tag == 37 and _RTE is not None:
                    cb2 = _RTE.CodeBlockV2Property()
                    try:
                        cb2.ParseFromString(prop)
                        lines = []
                        for ln in cb2.contents:
                            lines.append(''.join(c.content for c in ln.contents))
                        code = '\n'.join(lines)
                        if code:
                            parts.append(f'\n```\n{code}\n```\n')
                            emitted = True
                    except Exception:
                        pass
                elif tag == 36 and _RTE is not None:
                    mp = _RTE.MentionProperty()
                    try:
                        mp.ParseFromString(prop)
                        if mp.content:
                            parts.append(mp.content)
                            emitted = True
                    except Exception:
                        pass
                elif tag == 49 and _RTE is not None:
                    mdp = _RTE.MarkdownProperty()
                    try:
                        mdp.ParseFromString(prop)
                        if mdp.content:
                            parts.append(mdp.content)
                            emitted = True
                    except Exception:
                        pass

            if child_ids:
                if tag == 27:  # OL (ordered list)
                    idx = 1
                    for cid in child_ids:
                        if cid in dictionary and dictionary[cid].get('tag') == 28:
                            if parts and not parts[-1].endswith('\n'):
                                parts.append('\n')
                            parts.append(f'{idx}. ')
                            idx += 1
                        _render_node(cid)
                elif tag == 26:  # UL (unordered list)
                    for cid in child_ids:
                        if cid in dictionary and dictionary[cid].get('tag') == 28:
                            if parts and not parts[-1].endswith('\n'):
                                parts.append('\n')
                            parts.append('- ')
                        _render_node(cid)
                else:
                    for cid in child_ids:
                        _render_node(cid)
            elif not emitted:
                ph = TAG_PLACEHOLDERS.get(tag, '')
                if ph:
                    parts.append(ph)

            if tag in BLOCK_TAGS and parts and not parts[-1].endswith('\n'):
                parts.append('\n')

        if element_ids:
            for eid in element_ids:
                _render_node(eid)
            for eid in list(dictionary.keys()):
                if eid not in visited:
                    _render_node(eid)
        else:
            try:
                keys = sorted(dictionary.keys(), key=lambda item: int(item))
            except Exception:
                keys = list(dictionary.keys())
            for eid in keys:
                _render_node(eid)
    except Exception:
        pass
    return ''.join(parts)


def decode_message_content(message_type, content_bytes):
    try:
        if message_type == 4:
            tc = P.TextContent()
            tc.ParseFromString(content_bytes)
            d = protobuf_to_dict(tc)
            text = extract_rich_text(d.get('richText', {})) or d.get('text', '')
            return (text, d)
        if message_type == 2:
            pc = P.PostContent()
            pc.ParseFromString(content_bytes)
            d = protobuf_to_dict(pc)
            title = d.get('title', '')
            text = extract_rich_text(d.get('richText', {})) or d.get('text', '')
            return (f'[富文本] {title}\n{text}'.strip(), d)
        if message_type == 5:
            ic = P.ImageContent()
            ic.ParseFromString(content_bytes)
            d = protobuf_to_dict(ic)
            v2 = d.get('imageV2') or {}
            if v2:
                key = v2.get('imageKey', '')
                width = height = '?'
                for variant in v2.get('variants', []):
                    if variant.get('type') == 1:
                        size = variant.get('size') or {}
                        width, height = (size.get('width', '?'), size.get('height', '?'))
                        break
                has_crypto = 'crypto' in v2
                return (f"[图片] imageKey={key} ({width}x{height}){(' 已加密' if has_crypto else '')}", d)
            img = (d.get('image') or {}).get('origin') or {}
            key = img.get('key') or (d.get('image') or {}).get('key') or (d.get('image') or {}).get('imageKey', '')
            return (f"[图片] imageKey={key} ({img.get('width', '?')}x{img.get('height', '?')})", d)
        if message_type == 3:
            fc = P.FileContent()
            fc.ParseFromString(content_bytes)
            d = protobuf_to_dict(fc)
            return (f"[文件] {d.get('name', '')} ({d.get('mime', '')}, {d.get('size', 0)}字节, key={d.get('key', '')})", d)
        if message_type == 15:
            mc = P.MediaContent()
            mc.ParseFromString(content_bytes)
            d = protobuf_to_dict(mc)
            return (f"[视频] {d.get('name', '')} (时长{d.get('duration', 0) / 1000:.1f}s, {d.get('size', 0)}字节, key={d.get('key', '')})", d)
        if message_type == 7:
            ac = P.AudioContent()
            ac.ParseFromString(content_bytes)
            d = protobuf_to_dict(ac)
            return (f"[语音] 时长{d.get('duration', 0) / 1000:.1f}s, key={d.get('key', '')}", d)
        if message_type == 10:
            sc = P.StickerContent()
            sc.ParseFromString(content_bytes)
            d = protobuf_to_dict(sc)
            return (f"[表情包] stickerId={d.get('stickerId', '')} key={d.get('key', '')}", d)
        if message_type == 14:
            cc = P.CardContent()
            cc.ParseFromString(content_bytes)
            d = protobuf_to_dict(cc)
            header = d.get('cardHeader') or {}
            title = header.get('title') or header.get('mainTitle') or ''
            json_card = d.get('jsonCard', '')
            parts = ['[卡片]']
            if title:
                parts.append(title)
            if d.get('cardDesc'):
                parts.append(f"({d['cardDesc']})")
            if json_card:
                parts.append(json_card[:2000])
            elif d.get('openCardContent'):
                parts.append(f"<openCardContent {len(d['openCardContent'])}字节>")
            return (' '.join(parts), d)
        if message_type == 11:
            mfc = P.MergeForwardContent()
            mfc.ParseFromString(content_bytes)
            d = protobuf_to_dict(mfc)
            msgs = d.get('messages', [])
            name = d.get('groupChatName') or f"{d.get('p2pCreatorName', '')}与{d.get('p2pPartnerName', '')}的会话"
            lines = [f'[合并转发] {name} 共{len(msgs)}条:']
            for m in msgs[:20]:
                sub_type = enum_to_int(m.get('type', 0))
                sub_summary, _ = decode_message_content(sub_type, m.get('content', b''))
                lines.append(f"  {m.get('fromId', '')}: {sub_summary}")
            return ('\n'.join(lines), d)
        if message_type == 20:
            lc = P.LocationContent()
            lc.ParseFromString(content_bytes)
            d = protobuf_to_dict(lc)
            desc = d.get('locationDescription') or {}
            return (f"[位置] {desc.get('name', '')} {desc.get('description', '')} ({d.get('latitude', '')},{d.get('longitude', '')})", d)
        if message_type == 6:
            sc = P.SystemContent()
            sc.ParseFromString(content_bytes)
            d = protobuf_to_dict(sc)
            texts = []
            for cv in (d.get('sysContentValues') or {}).values():
                for item in (cv or {}).get('items', []):
                    if item.get('text'):
                        texts.append(item['text'])
            return (f"[系统消息] type={d.get('typeNum') or d.get('type', '')} {' '.join(texts)}", d)
        if message_type == 23:
            sc = P.ShareUserCardContent()
            sc.ParseFromString(content_bytes)
            d = protobuf_to_dict(sc)
            return (f"[名片] {d.get('name', '')} (userId={d.get('userId', '')})", d)
        if message_type == 9:
            sc = P.ShareGroupChatContent()
            sc.ParseFromString(content_bytes)
            d = protobuf_to_dict(sc)
            chat = d.get('chat') or {}
            chat_name = chat.get('name', '')
            chat_id = d.get('chatId') or chat.get('id', '')
            return (f'[群分享] {chat_name} (chatId={chat_id})', d)
        if message_type == 16:
            sc = P.ShareCalendarEventContent()
            sc.ParseFromString(content_bytes)
            d = protobuf_to_dict(sc)
            return (f"[分享日程] 参与人数={d.get('attendeesCount', '?')}", d)
        if message_type == 17:
            hc = P.HongbaoContent()
            hc.ParseFromString(content_bytes)
            d = protobuf_to_dict(hc)
            return (f"[红包] {d.get('subject', '')}", d)
        if message_type == 12:
            cc = P.CalendarContent()
            cc.ParseFromString(content_bytes)
            d = protobuf_to_dict(cc)
            return (f"[日历] {d.get('calendar', '')}", d)
        if message_type == 19:
            vc = P.VideoChatContent()
            vc.ParseFromString(content_bytes)
            d = protobuf_to_dict(vc)
            topic = (d.get('meetingCard') or {}).get('topic', '')
            return (f'[视频会议] {topic}', d)
        if message_type == 8:
            ec = P.EmailContent()
            ec.ParseFromString(content_bytes)
            d = protobuf_to_dict(ec)
            return (f"[邮件] {d.get('title', '')} {d.get('text', '')}", d)
    except Exception as e:
        return (f'[{MSG_TYPE_NAMES.get(message_type, message_type)}消息解析失败: {e}]', None)
    return (f'[{MSG_TYPE_NAMES.get(message_type, message_type)}类型消息]', None)


def parse_ws_frame(raw: bytes, max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES):
    frame = P.Frame()
    frame.ParseFromString(raw)
    frame_d = protobuf_to_dict(frame)
    budget = int(max_decompressed_bytes)
    frame_payload = _maybe_decompress_payload(
        frame.payload,
        encoding=frame.payloadEncoding,
        headers=frame.headers,
        max_bytes=budget,
    )
    budget = max(0, budget - len(frame_payload))
    payload_type = (frame.payloadType or '').strip().lower()
    if (frame.service and frame.service != 1) or (payload_type and payload_type not in ('pb', 'protobuf')):
        return (frame_d, {'_non_im_frame': True, 'service': frame.service, 'method': frame.method, 'payloadType': payload_type})
    packet = P.Packet()
    packet.ParseFromString(frame_payload)
    packet_d = protobuf_to_dict(packet)
    if packet.payload:
        try:
            decompressed = _maybe_decompress_payload(packet.payload, max_bytes=budget)
            packet_d['payload'] = decompressed
            budget = max(0, budget - len(decompressed))
        except ValueError:
            raise
        except Exception:
            pass
    if packet_d.get('versionPayloads'):
        cleaned_vps = []
        for vp in packet_d['versionPayloads']:
            if not isinstance(vp, dict):
                continue
            vp_copy = dict(vp)
            vp_pl = vp_copy.get('payload')
            if isinstance(vp_pl, (bytes, bytearray)) and vp_pl:
                try:
                    decompressed = _maybe_decompress_payload(bytes(vp_pl), max_bytes=budget)
                    vp_copy['payload'] = decompressed
                    budget = max(0, budget - len(decompressed))
                except ValueError:
                    raise
                except Exception:
                    pass
            cleaned_vps.append(vp_copy)
        packet_d['versionPayloads'] = cleaned_vps
    return (frame_d, packet_d)


def _version_tuple(ver: str) -> tuple:
    parts = []
    for tok in re.findall(r'\d+', str(ver or '')):
        try:
            parts.append(int(tok))
        except ValueError:
            pass
    return tuple(parts)


def _iter_packet_payloads(packet: dict):
    """Yield candidate payload bytes from versionPayloads (highest version first) and packet.payload."""
    seen = set()
    vps = (packet or {}).get('versionPayloads') or []
    scored = []
    for idx, vp in enumerate(vps):
        if not isinstance(vp, dict):
            continue
        pl = vp.get('payload')
        if not isinstance(pl, (bytes, bytearray)) or not pl:
            continue
        vr = vp.get('versionRange') or {}
        start_t = _version_tuple(vr.get('start', ''))
        end_t = _version_tuple(vr.get('end', ''))
        scored.append((start_t, end_t, idx, bytes(pl)))
    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    for _, _, _, pl in scored:
        if pl not in seen:
            seen.add(pl)
            yield pl
    base_pl = (packet or {}).get('payload')
    if isinstance(base_pl, (bytes, bytearray)) and base_pl:
        b = bytes(base_pl)
        if b not in seen:
            seen.add(b)
            yield b


def _decode_single_push_payload(payload: bytes, cmd: int):
    out = []
    if not payload:
        return out
    pmr_d = None
    if cmd == 8320 and _LARK_ALL_PB2 is not None:
        try:
            ptm = _LARK_ALL_PB2.messages.PushTopicMessages()
            ptm.ParseFromString(payload)
            pmr_d = protobuf_to_dict(ptm)
        except Exception:
            pmr_d = None
    if pmr_d is None:
        pmr = P.PushMessagesRequest()
        pmr.ParseFromString(payload)
        pmr_d = protobuf_to_dict(pmr)
    at_me_map = pmr_d.get('messagesAtMe') or {}
    for k, v in (pmr_d.get('messages') or {}).items():
        message_type = enum_to_int(v.get('type', 0))
        chat_type = enum_to_int(v.get('chatType', 0))
        summary, data = decode_message_content(message_type, v.get('content', b''))
        root_id = v.get('rootId') or ''
        scope, anchor = resolve_scope(v.get('id'), message_type, chat_type, root_id, v.get('threadId') or '')
        out.append({'msg_id': v.get('id'), 'msg_type': message_type, 'msg_type_name': MSG_TYPE_NAMES.get(message_type, str(message_type)), 'from_id': v.get('fromId'), 'chat_id': v.get('chatId') or v.get('channelId'), 'chat_type': chat_type, 'chat_type_name': CHAT_TYPE_NAMES.get(chat_type, str(chat_type)), 'scope': scope, 'anchor': anchor, 'at_me': bool(at_me_map.get(v.get('id')) or at_me_map.get(k)), 'root_id': root_id, 'parent_id': v.get('parentId') or '', 'cid': v.get('cid') or '', 'position': v.get('position'), 'create_time': v.get('createTime'), 'content': summary, 'content_data': data})
    return out


def decode_push_packet(packet: dict):
    cmd = (packet or {}).get('cmd') or (packet or {}).get('command')
    merged = {}
    order = []
    last_err = None
    payloads = list(_iter_packet_payloads(packet))
    if not payloads:
        return []
    for pl in payloads:
        try:
            msgs = _decode_single_push_payload(pl, cmd)
        except Exception as e:
            last_err = e
            continue
        for m in msgs:
            mid = str(m.get('msg_id') or '')
            if not mid:
                order.append(m)
                continue
            prev = merged.get(mid)
            if prev is None:
                merged[mid] = m
                order.append(mid)
            else:
                prev_ph = is_unsupported_message_placeholder(prev.get('content', ''))
                curr_ph = is_unsupported_message_placeholder(m.get('content', ''))
                if (prev_ph and not curr_ph) or (not prev.get('content') and m.get('content')):
                    merged[mid] = m
    if not order and last_err is not None:
        raise last_err
    return [merged[x] if isinstance(x, str) else x for x in order]


def decode_push_messages(raw: bytes):
    _, packet = parse_ws_frame(raw)
    return decode_push_packet(packet)


def extract_reactions_from_message_reactions(message_reactions, cmd: int = 27) -> list:
    """Normalize lark.entities.MessageReaction list (shared by cmd=27 PushReactions & cmd=24 PullReactions)."""
    out = []
    for mr in (message_reactions or []):
        if not isinstance(mr, dict):
            continue
        msg_id = str(mr.get('messageId') or '').strip()
        if not msg_id:
            continue
        mr_upd = int(mr.get('updateTime') or 0)
        mr_nano = int(mr.get('nanoUpdateTime') or 0)
        for r in (mr.get('reactions') or []):
            if not isinstance(r, dict):
                continue
            emoji_type = str(r.get('type') or '').strip()
            if not emoji_type:
                continue
            r_nano = int(r.get('nanoUpdateTime') or mr_nano or 0)
            upd_map = r.get('udpateTimes') or r.get('updateTimes') or {}
            nano_map = r.get('nanoUpdateTimes') or {}
            uids = list(r.get('userIds') or [])
            for cid in (r.get('chatterIds') or []):
                if cid and cid not in uids:
                    uids.append(cid)
            for uid in uids:
                uid_s = str(uid or '').strip()
                if not uid_s:
                    continue
                nano_ts = int(nano_map.get(uid_s) or r_nano or 0)
                sec_ts = int(upd_map.get(uid_s) or 0)
                if sec_ts <= 0 and nano_ts > 0:
                    sec_ts = int(nano_ts // 1_000_000_000)
                if sec_ts <= 0 and mr_upd > 0:
                    sec_ts = mr_upd
                out.append({
                    'msg_id': msg_id,
                    'emoji_type': emoji_type,
                    'operator_id': uid_s,
                    'action': 'add',
                    'action_time': sec_ts,
                    'nano_time': nano_ts,
                    'cmd': int(cmd),
                })
    return out


def _extract_reaction_status_list(status_list, cmd: int = 137) -> list:
    out = []
    for st in (status_list or []):
        if not isinstance(st, dict):
            continue
        msg_id = str(st.get('messageId') or '').strip()
        emoji_type = str(st.get('reactionType') or '').strip()
        uid_s = str(st.get('userId') or '').strip()
        if not msg_id or not emoji_type or not uid_s:
            continue
        nano_ts = int(st.get('nanoUpdateTime') or 0)
        sec_ts = int(nano_ts // 1_000_000_000) if nano_ts > 0 else 0
        out.append({
            'msg_id': msg_id,
            'emoji_type': emoji_type,
            'operator_id': uid_s,
            'action': 'remove' if bool(st.get('isCancelled')) else 'add',
            'action_time': sec_ts,
            'nano_time': nano_ts,
            'cmd': int(cmd),
        })
    return out


def _decode_single_reaction_payload(payload: bytes, cmd: int) -> list:
    if not payload or _LARK_ALL_PB2 is None:
        return []
    if cmd == 27:
        pr = _LARK_ALL_PB2.reactions.PushReactions()
        pr.ParseFromString(payload)
        d = protobuf_to_dict(pr)
        return extract_reactions_from_message_reactions(d.get('messageReactions') or [], cmd=27)
    if cmd == 137:
        prs = _LARK_ALL_PB2.reactions.PushReactionStatus()
        prs.ParseFromString(payload)
        d = protobuf_to_dict(prs)
        out = _extract_reaction_status_list(d.get('userReactionStatus') or [], cmd=137)
        rswu = d.get('reactionStatusWithUsers')
        if isinstance(rswu, dict):
            st = rswu.get('reactionStatus')
            if isinstance(st, dict):
                out.extend(_extract_reaction_status_list([st], cmd=137))
        elif isinstance(rswu, list):
            for item in rswu:
                if isinstance(item, dict) and isinstance(item.get('reactionStatus'), dict):
                    out.extend(_extract_reaction_status_list([item['reactionStatus']], cmd=137))
        return out
    return []


def decode_reaction_packet(packet: dict) -> list:
    cmd = int((packet or {}).get('cmd') or (packet or {}).get('command') or 0)
    if cmd not in REACTION_PUSH_CMDS:
        return []
    payloads = list(_iter_packet_payloads(packet))
    if not payloads:
        return []
    merged = {}
    order = []
    last_err = None
    for pl in payloads:
        try:
            evs = _decode_single_reaction_payload(pl, cmd)
        except Exception as e:
            last_err = e
            continue
        for ev in evs:
            key = (ev['msg_id'], ev['emoji_type'], ev['operator_id'], ev['action'], int(ev.get('nano_time') or 0))
            if key not in merged:
                merged[key] = ev
                order.append(key)
    if not order and last_err is not None:
        raise last_err
    return [merged[k] for k in order]

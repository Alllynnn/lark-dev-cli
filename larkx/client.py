import asyncio
import json
import os
from pathlib import Path
import threading
import time
from urllib.parse import urlencode
import requests
import websockets
from loguru import logger
from .auth import LarkAuth
from .proto import builders, decoders, proto_pb2 as P
from .proto.ids import generate_access_key, generate_long_request_id, generate_request_cid, generate_request_id


def _decode_gateway_error(resp: requests.Response) -> str:
    """Decode protobuf or JSON error details returned by `/im/gateway/` on 400/403/900."""
    status = resp.status_code
    body = resp.content or b''
    if status in (400, 403, 900) and body:
        try:
            from .proto import lark_all_pb2
            err_cls = getattr(getattr(lark_all_pb2, 'basic', None), 'Error', None)
            if err_cls is not None:
                err = err_cls()
                err.ParseFromString(body)
                msg = getattr(err, 'userErrMessage', '') or getattr(err, 'message', '')
                code = getattr(err, 'code', 0)
                if code or msg:
                    return f'Gateway HTTP {status} (code={code}): {msg}'
        except Exception:
            pass
        try:
            data = resp.json()
            if isinstance(data, dict) and (data.get('message') or data.get('code') is not None):
                return f"Gateway HTTP {status} (code={data.get('code')}): {data.get('message', '')}"
        except Exception:
            pass
    text = (resp.text or '').strip()[:240]
    return f'Gateway HTTP {status}: {text}' if text else f'Gateway HTTP {status}'


class LarkClient:
    DEFAULT_COMMAND_VERSION = '7.72.0'

    def __init__(self, auth: LarkAuth):
        self.auth = auth
        self.auth.require_valid()
        if not self.auth.app_key or not self.auth.user_id:
            self.auth.validate(fetch_profile=True)
            self.auth.save()
        self.loop = asyncio.new_event_loop()
        self._loop_started = False
        self._thread_chats = {}
        self.ws_connected_at = 0.0
        self.ws_last_heartbeat_ok_ts = 0.0
        self.ws_last_frame_ts = 0.0
        self.ws_last_msg_ts = 0.0
        self.ws_last_reaction_ts = 0.0
        self.ws_connect_count = 0
        self.ws_frame_error_count = 0
        self.ws_empty_push_count = 0

    def build_ws_url(self) -> str:
        device_id = self.auth.device_id
        access_key = generate_access_key(f'2{self.auth.app_key}{device_id}f8a69f1719916z')
        ticket = self.auth.get_ticket()
        params = {
            'accept_encoding': 'gzip',
            'sdk_version': '7.72.8',
            'version_code': '7.72.8',
            'type': 'sdk_main',
            'platform': '',
            'terminal_type': '2',
            'device_model': '',
            'lark_version': '7.72.0',
            'net_status': '5',
            'lark_env': 'online',
            'request_id': generate_request_id(),
            'aid': '1',
            'fpid': '2',
            'device_id': device_id,
            'access_key': access_key,
            'ticket': ticket,
        }
        return f'{self.auth.region.ws_url}?{urlencode(params)}'

    @staticmethod
    def _wrap_frame(packet: P.Packet) -> bytes:
        frame = P.Frame()
        seconds = int(time.time())
        frame.seqid = seconds
        frame.logid = seconds
        frame.service = 1
        frame.method = 1
        entry = P.ExtendedEntry()
        entry.key = 'x-request-time'
        entry.value = str(int(time.time() * 1000))
        frame.headers.append(entry)
        frame.payloadType = 'pb'
        frame.payload = packet.SerializeToString()
        return frame.SerializeToString()

    async def send_ack(self, ws, sid: str):
        pkt = P.Packet()
        pkt.cmd = 1
        pkt.payloadType = 1
        pkt.sid = sid
        pkt.payload = b'\x08\x00'
        await ws.send(self._wrap_frame(pkt))

    async def send_heartbeat(self, ws):
        pkt = P.Packet()
        pkt.cmd = 4
        pkt.payloadType = 1
        await ws.send(self._wrap_frame(pkt))

    def _write_health(self, health_file, state: str, error: str = ''):
        if not health_file:
            return
        try:
            p = Path(health_file)
            p.parent.mkdir(parents=True, exist_ok=True)
            data = {
                'pid': os.getpid(),
                'state': state,
                'updated_at': round(time.time(), 3),
                'connected_at': round(self.ws_connected_at, 3),
                'last_heartbeat_ok_ts': round(self.ws_last_heartbeat_ok_ts, 3),
                'last_frame_ts': round(self.ws_last_frame_ts, 3),
                'last_msg_ts': round(self.ws_last_msg_ts, 3),
                'last_reaction_ts': round(self.ws_last_reaction_ts, 3),
                'connect_count': int(self.ws_connect_count),
                'frame_error_count': int(self.ws_frame_error_count),
                'empty_push_count': int(self.ws_empty_push_count),
                'error': str(error or '')[:240],
            }
            tmp = p.with_suffix(f'{p.suffix}.{os.getpid()}.tmp')
            tmp.write_text(json.dumps(data, ensure_ascii=False) + '\n', encoding='utf-8')
            os.replace(tmp, p)
        except Exception:
            pass

    async def heartbeat_loop(self, ws, interval=30, health_file=None):
        try:
            while True:
                await asyncio.sleep(interval)
                await asyncio.wait_for(self.send_heartbeat(ws), timeout=10.0)
                self.ws_last_heartbeat_ok_ts = time.time()
                self._write_health(health_file, 'connected')
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f'心跳失败，主动断开重连: {e}')
            self._write_health(health_file, 'heartbeat_failed', error=str(e))
            try:
                await asyncio.wait_for(ws.close(), timeout=5.0)
            except Exception:
                pass

    def _ensure_loop(self):
        if not self._loop_started:
            def run_loop(loop):
                asyncio.set_event_loop(loop)
                loop.run_forever()
            threading.Thread(target=run_loop, args=(self.loop,), daemon=True).start()
            self._loop_started = True

    async def connect_websocket(self, on_message, on_connected=None, health_file=None, on_reaction=None):
        self._ensure_loop()
        url = self.build_ws_url()
        self._write_health(health_file, 'connecting')
        async with websockets.connect(
            url,
            ping_interval=25,
            ping_timeout=15,
            close_timeout=10,
            max_size=16 * 1024 * 1024,
        ) as ws:
            now = time.time()
            self.ws_connect_count += 1
            self.ws_connected_at = now
            self.ws_last_heartbeat_ok_ts = now
            self.ws_last_frame_ts = now
            self._write_health(health_file, 'connected')
            logger.info(f'WS 已连接 (connect_count={self.ws_connect_count})')
            if on_connected is not None:
                asyncio.run_coroutine_threadsafe(on_connected(self.ws_connect_count), self.loop)
            heartbeat_task = asyncio.create_task(self.heartbeat_loop(ws, health_file=health_file))
            try:
                async for raw in ws:
                    self.ws_last_frame_ts = time.time()
                    try:
                        _, packet = decoders.parse_ws_frame(raw)
                        if packet.get('_non_im_frame'):
                            logger.debug(
                                f"跳过非 IM 帧 service={packet.get('service')} method={packet.get('method')} "
                                f"payloadType={packet.get('payloadType')} bytes={len(raw) if raw else 0}"
                            )
                            continue
                        sid = packet.get('sid')
                        cmd = packet.get('cmd') or packet.get('command')
                        if sid is not None:
                            await self.send_ack(ws, sid)
                        if cmd in decoders.REACTION_PUSH_CMDS:
                            if on_reaction is not None:
                                revents = decoders.decode_reaction_packet(packet)
                                for rev in revents:
                                    self.ws_last_reaction_ts = time.time()
                                    asyncio.run_coroutine_threadsafe(
                                        self._dispatch_reaction(rev, on_reaction), self.loop
                                    )
                            continue
                        if cmd not in (6, 8320):
                            continue
                        msgs = decoders.decode_push_packet(packet)
                        if not msgs:
                            self.ws_empty_push_count += 1
                            pl = packet.get('payload')
                            vps = packet.get('versionPayloads') or []
                            logger.warning(
                                f"cmd={cmd} 推送帧解析出 0 条消息 (payload_bytes={len(pl) if pl else 0}, "
                                f"versionPayloads={len(vps)}, keys={sorted(packet.keys())})"
                            )
                            continue
                        for msg in msgs:
                            if not msg.get('from_id'):
                                continue
                            self.ws_last_msg_ts = time.time()
                            asyncio.run_coroutine_threadsafe(self._dispatch(msg, on_message), self.loop)
                    except Exception as e:
                        self.ws_frame_error_count += 1
                        meta = ''
                        try:
                            f_dbg = P.Frame()
                            f_dbg.ParseFromString(raw)
                            meta = (
                                f" service={f_dbg.service} method={f_dbg.method} "
                                f"ptype={f_dbg.payloadType!r} penc={f_dbg.payloadEncoding!r} "
                                f"plen={len(f_dbg.payload)}"
                            )
                        except Exception:
                            pass
                        logger.warning(f'跳过异常帧 (bytes={len(raw) if raw else 0}{meta}): {e}')
                        continue
            finally:
                heartbeat_task.cancel()
                self._write_health(health_file, 'disconnected')

    async def _dispatch(self, msg, on_message):
        try:
            # 推送里没有会话模式,话题群的根消息要查过 chatMode 才能归到它自己的话题
            if msg['scope'] == 'chat' and msg.get('chat_type') == 2 and await asyncio.to_thread(self.is_thread_chat, msg['chat_id']):
                msg['scope'], msg['anchor'] = decoders.resolve_scope(msg['msg_id'], msg['msg_type'], 2, '', '', thread_chat=True)
            if decoders.is_unsupported_message_placeholder(msg.get('content', '')) and msg.get('msg_id'):
                for ver in (self.DEFAULT_COMMAND_VERSION, '8.0.0'):
                    try:
                        pulled = await asyncio.to_thread(self.pull_messages_by_ids, [msg['msg_id']], None, ver)
                        if pulled and not decoders.is_unsupported_message_placeholder(pulled[0].get('content', '')):
                            msg['msg_type'] = pulled[0]['msg_type']
                            msg['msg_type_name'] = pulled[0]['msg_type_name']
                            msg['content'] = pulled[0]['content']
                            msg['content_data'] = pulled[0]['content_data']
                            logger.info(f"自动补拉升级占位消息 msg_id={msg['msg_id']} (ver={ver}, type={msg['msg_type_name']})")
                            break
                    except Exception as re_err:
                        logger.warning(f"自动补拉占位消息失败 msg_id={msg['msg_id']} (ver={ver}): {re_err}")
            await on_message(msg)
        except Exception as e:
            logger.error(f'消息回调异常: {e}')

    async def _dispatch_reaction(self, rev, on_reaction):
        try:
            await on_reaction(rev)
        except Exception as e:
            logger.error(f'表情回调异常: {e}')

    def _gateway_post(self, packet: P.Packet, command_version: str = None) -> bytes:
        headers = {
            'content-type': 'application/x-protobuf',
            'accept': '*/*',
            'origin': self.auth.region.web_origin,
            'referer': self.auth.region.web_origin + '/',
            'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36',
            'x-appid': self.auth.gateway_app_id,
            'x-command': str(packet.cmd),
            'x-command-version': command_version or self.DEFAULT_COMMAND_VERSION,
            'x-lgw-os-type': '1',
            'x-lgw-terminal-type': '2',
            'x-source': 'web',
            'x-web-version': '3.9.32',
            'x-request-id': generate_long_request_id(),
        }
        resp = requests.post(self.auth.region.gateway_url, headers=headers, cookies=self.auth.cookies, data=packet.SerializeToString(), timeout=15)
        if not resp.ok:
            raise RuntimeError(_decode_gateway_error(resp))
        return resp.content

    def send_msg(self, text: str, chat_id: str, root_id: str=None):
        """返回服务端分配的消息 id;未能确认发送成功(请求失败,或响应里拿不到 id)时返回 None。"""
        thread_chat = bool(root_id) and self.is_thread_chat(chat_id)
        pkt = builders.build_send_message_packet(text, str(chat_id), generate_long_request_id(), root_id=root_id, thread_chat=thread_chat)
        try:
            content = self._gateway_post(pkt)
        except Exception as e:
            logger.error(f'发送消息失败: {e}')
            return None
        try:
            msg_id = builders.decode_put_message_response(content)
        except Exception as e:
            logger.error(f'服务端已接受发送请求,但响应解析失败,无法确认是否发出: {e}')
            return None
        if not msg_id:
            logger.error('服务端已接受发送请求,但响应里没有消息 id,无法确认是否发出')
            return None
        return msg_id

    def send_richtext(
        self,
        text: str,
        chat_id: str,
        *,
        title: str = None,
        root_id: str = None,
        mentions: list = None,
        at_all: bool = False,
        markdown: bool = True,
        force_post: bool = False,
    ):
        """发送富文本(POST, type=2)或带 @mention 的文本(TEXT, type=4)消息，返回 msg_id。"""
        from .im.richtext import build_post_content, build_text_with_mentions, has_rich_markdown
        from .proto import gateway

        req_cls = gateway.resolve_type('messages.PutMessageRequest')
        req = req_cls()
        use_post = bool(force_post) or bool(title and str(title).strip()) or (bool(markdown) and has_rich_markdown(text, title=title))
        req.type = 2 if use_post else 4
        req.chatId = str(chat_id)
        req.cid = generate_request_cid()
        req.isNotified = True
        req.version = 1
        if root_id:
            thread_chat = self.is_thread_chat(chat_id)
            req.rootId = str(root_id)
            req.parentId = str(root_id)
            if not thread_chat:
                req.isReplyInThread = True

        locale = getattr(getattr(self.auth, 'region', None), 'locale', 'zh_CN') or 'zh_CN'
        if use_post:
            build_post_content(
                req.content,
                text,
                title=title,
                mentions=mentions,
                at_all=at_all,
                locale=locale,
                cid_fn=generate_request_cid,
            )
        else:
            build_text_with_mentions(
                req.content,
                text,
                mentions=mentions,
                at_all=at_all,
                locale=locale,
                cid_fn=generate_request_cid,
            )

        for m in (mentions or []):
            uid = str((m or {}).get('user_id') or '').strip()
            if uid.isdigit():
                req.atUserIdList.append(int(uid))

        pkt = builders.wrap_packet(5, req, generate_long_request_id())
        content = self._gateway_post(pkt)
        msg_id = builders.decode_put_message_response(content)
        if not msg_id:
            raise RuntimeError('服务端已接受富文本消息，但响应中缺少 msg_id')
        return msg_id

    @staticmethod
    def _probe_image_dimensions(file_path: str) -> tuple:
        """Pure-stdlib image header parser for PNG/GIF/JPEG/WEBP returning (width, height)."""
        try:
            with open(file_path, 'rb') as fp:
                head = fp.read(64 * 1024)
            if len(head) >= 24 and head[:8] == b'\x89PNG\r\n\x1a\n':
                return (int.from_bytes(head[16:20], 'big'), int.from_bytes(head[20:24], 'big'))
            if len(head) >= 10 and head[:6] in (b'GIF87a', b'GIF89a'):
                return (int.from_bytes(head[6:8], 'little'), int.from_bytes(head[8:10], 'little'))
            if len(head) >= 30 and head[:4] == b'RIFF' and head[8:12] == b'WEBP':
                chunk = head[12:16]
                if chunk == b'VP8X':
                    w = 1 + int.from_bytes(head[24:27], 'little')
                    h = 1 + int.from_bytes(head[27:30], 'little')
                    return (w, h)
                if chunk == b'VP8 ' and len(head) >= 30:
                    w = int.from_bytes(head[26:28], 'little') & 0x3FFF
                    h = int.from_bytes(head[28:30], 'little') & 0x3FFF
                    return (w, h)
                if chunk == b'VP8L' and len(head) >= 25:
                    bits = int.from_bytes(head[21:25], 'little')
                    return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
            if len(head) >= 4 and head[:2] == b'\xff\xd8':
                i = 2
                n = len(head)
                while i + 9 < n:
                    if head[i] != 0xFF:
                        i += 1
                        continue
                    marker = head[i + 1]
                    if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        h = int.from_bytes(head[i + 5:i + 7], 'big')
                        w = int.from_bytes(head[i + 7:i + 9], 'big')
                        return (w, h)
                    if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                        i += 2
                    else:
                        seg_len = int.from_bytes(head[i + 2:i + 4], 'big')
                        if seg_len < 2:
                            break
                        i += 2 + seg_len
        except Exception:
            pass
        return (0, 0)

    def send_image(self, chat_id: str, image_path_or_key: str, *, root_id: str = None) -> dict:
        """发送图片消息；支持本地文件路径（自动上传获取 imageKey）或已有的 img_* key。"""
        from .media import upload_image
        from .proto import gateway

        target = str(image_path_or_key or '').strip()
        if not target:
            raise ValueError('必须提供图片文件路径或 imageKey')
        uploaded = None
        width, height, size = 0, 0, 0
        p = Path(target).expanduser()
        if p.is_file():
            width, height = self._probe_image_dimensions(str(p))
            uploaded = upload_image(self.auth, str(p))
            image_key = uploaded['key']
            size = int(uploaded.get('size') or p.stat().st_size)
        elif target.startswith('img_'):
            image_key = target
        else:
            raise FileNotFoundError(f'图片文件不存在且不是有效 imageKey: {target}')

        # Modern Feishu Web unified-crypto img_v3_* keys are delivered reliably via POST(type=2)
        # with RichTextElement(tag=2, IMG) carrying ImageProperty(token + originKey).
        ip_cls = gateway.resolve_type('entities.RichTextElement.ImageProperty')
        ip = ip_cls()
        ip.token = image_key
        ip.originKey = image_key
        if width > 0:
            ip.originWidth = width
        if height > 0:
            ip.originHeight = height
        if size > 0:
            ip.originSize = size

        req_cls = gateway.resolve_type('messages.PutMessageRequest')
        req = req_cls()
        req.type = 2
        req.chatId = str(chat_id)
        req.cid = generate_request_cid()
        req.isNotified = True
        req.version = 1
        eid = generate_request_cid()
        el = req.content.richText.elements.dictionary[eid]
        el.tag = 2  # IMG
        el.property = ip.SerializeToString()
        req.content.richText.elementIds.append(eid)
        req.content.richText.imageIds.append(eid)
        req.content.richText.innerText = '[图片]'
        if root_id:
            thread_chat = self.is_thread_chat(chat_id)
            req.rootId = str(root_id)
            req.parentId = str(root_id)
            if not thread_chat:
                req.isReplyInThread = True

        pkt = builders.wrap_packet(5, req, generate_long_request_id())
        content = self._gateway_post(pkt)
        msg_id = builders.decode_put_message_response(content)
        if not msg_id:
            raise RuntimeError('服务端已接受图片消息，但响应中缺少 msg_id')
        return {
            'msg_id': msg_id,
            'chat_id': str(chat_id),
            'image_key': image_key,
            'uploaded': bool(uploaded),
            'width': width or None,
            'height': height or None,
            'size': uploaded['size'] if uploaded else None,
            'mime': uploaded['mime'] if uploaded else None,
        }

    def send_file(
        self,
        chat_id: str,
        file_path_or_key: str,
        *,
        file_name: str = None,
        file_mime: str = None,
        file_size: int = None,
        root_id: str = None,
    ) -> dict:
        """发送文件消息；支持本地文件路径（自动上传获取 fileKey）或已有的 file_* key。"""
        from .media import upload_file
        from .proto import gateway

        target = str(file_path_or_key or '').strip()
        if not target:
            raise ValueError('必须提供文件路径或 fileKey')
        uploaded = None
        if Path(target).expanduser().is_file():
            uploaded = upload_file(self.auth, target, filename=file_name, mime=file_mime)
            file_key = uploaded['key']
            resolved_name = file_name or uploaded['name'] or Path(target).name
            resolved_mime = file_mime or uploaded['mime'] or 'application/octet-stream'
            resolved_size = int(file_size if file_size is not None else uploaded['size'])
        elif target.startswith('file_'):
            file_key = target
            resolved_name = file_name or 'attachment'
            resolved_mime = file_mime or 'application/octet-stream'
            resolved_size = int(file_size or 0)
        else:
            raise FileNotFoundError(f'文件不存在且不是有效 fileKey: {target}')

        req_cls = gateway.resolve_type('messages.PutMessageRequest')
        req = req_cls()
        req.type = 3
        req.chatId = str(chat_id)
        req.cid = generate_request_cid()
        req.isNotified = True
        req.version = 1
        req.content.fileKey = file_key
        req.content.fileName = resolved_name
        req.content.fileMime = resolved_mime
        if resolved_size > 0:
            req.content.fileSize = resolved_size
        if root_id:
            thread_chat = self.is_thread_chat(chat_id)
            req.rootId = str(root_id)
            req.parentId = str(root_id)
            if not thread_chat:
                req.isReplyInThread = True

        pkt = builders.wrap_packet(5, req, generate_long_request_id())
        content = self._gateway_post(pkt)
        msg_id = builders.decode_put_message_response(content)
        if not msg_id:
            raise RuntimeError('服务端已接受文件消息，但响应中缺少 msg_id')
        return {
            'msg_id': msg_id,
            'chat_id': str(chat_id),
            'file_key': file_key,
            'file_name': resolved_name,
            'file_mime': resolved_mime,
            'file_size': resolved_size,
            'uploaded': bool(uploaded),
        }

    def search(self, query: str):
        pkt = builders.build_search_packet(query, generate_long_request_id(), self.auth.region.locale)
        return builders.decode_search_response(self._gateway_post(pkt))

    def create_chat(self, user_id: str):
        pkt = builders.build_create_chat_packet(str(user_id), generate_long_request_id())
        return builders.decode_put_chat_response(self._gateway_post(pkt))

    def get_user_name(self, user_id: str, chat_id: str):
        try:
            pkt = builders.build_user_info_packet(str(user_id), str(chat_id), generate_long_request_id())
            return builders.decode_user_info_response(self._gateway_post(pkt), self.auth.region.locale)
        except Exception:
            return None

    def mark_read(self, chat_id: str, max_position: int, message_ids=None) -> bool:
        data = {'chatId': str(chat_id), 'maxPosition': int(max_position)}
        if message_ids:
            data['messageIds'] = [str(m) for m in message_ids]
        try:
            self.api('messages.PutReadMessagesRequest', data)
            return True
        except Exception as e:
            logger.debug(f'标记已读失败: {e}')
            return False

    def get_group_name(self, chat_id: str):
        try:
            pkt = builders.build_group_info_packet(str(chat_id), generate_long_request_id())
            return builders.decode_group_info_response(self._gateway_post(pkt))
        except Exception:
            return None

    def api(self, type_or_cmd, data: dict=None, raw: bytes=None, command_version: str=None):
        from .proto import gateway
        cmd, req_cls, resp_cls = gateway.resolve_cmd(type_or_cmd)
        req_msg = None
        if raw is not None:
            pkt = gateway.build_packet(cmd, generate_long_request_id(), req_bytes=raw)
        else:
            if req_cls is not None:
                req_msg = gateway.request_from_dict(req_cls, data or {})
            pkt = gateway.build_packet(cmd, generate_long_request_id(), req_msg=req_msg)
        content = self._gateway_post(pkt, command_version=command_version)
        resp_pkt = P.Packet()
        resp_pkt.ParseFromString(content)
        if resp_pkt.status not in (0, 200):
            raise RuntimeError(f'{type_or_cmd} failed with gateway status {resp_pkt.status}')
        if resp_cls is not None and resp_pkt.payload:
            return gateway.response_to_dict(resp_cls, resp_pkt.payload)
        from protobuf_to_dict import protobuf_to_dict
        return protobuf_to_dict(resp_pkt)

    def _detect_at_me(self, content_data) -> bool:
        my_uid = str(getattr(self.auth, 'user_id', '') or '').strip()
        if not my_uid or not isinstance(content_data, dict):
            return False
        rt = content_data.get('richText')
        if not isinstance(rt, dict):
            return False
        elements = (rt.get('elements') or {}).get('dictionary') or {}
        at_ids = rt.get('atIds') or list(elements.keys())
        for eid in at_ids:
            el = elements.get(eid)
            if not isinstance(el, dict) or el.get('tag') != 5:
                continue
            prop = el.get('property')
            if not isinstance(prop, (bytes, bytearray)) or not prop:
                continue
            try:
                ap = P.AtProperty()
                ap.ParseFromString(bytes(prop))
                if str(ap.userId or '').strip() in (my_uid, 'all'):
                    return True
            except Exception:
                continue
        return False

    def pull_messages_by_ids(self, message_ids, save_storage=None, command_version: str=None):
        ids = [str(mid) for mid in (message_ids or []) if str(mid).strip()]
        if not ids:
            return []
        resp = self.api('messages.PullMessagesByIdsRequest', {'messageIds': ids}, command_version=command_version)
        messages = (resp or {}).get('messages') or {}
        out = []
        for mid in ids:
            v = messages.get(mid)
            if not v:
                continue
            chat_id = str(v.get('chatId') or v.get('channelId') or '')
            thread_chat = self.is_thread_chat(chat_id) if chat_id else False
            message_type = decoders.enum_to_int(v.get('type', 0))
            chat_type = decoders.enum_to_int(v.get('chatType', 0))
            summary, data = decoders.decode_message_content(message_type, v.get('content', b''))
            root_id = v.get('rootId') or ''
            scope, anchor = decoders.resolve_scope(v.get('id'), message_type, chat_type, root_id, v.get('threadId') or '', thread_chat)
            msg = {'msg_id': v.get('id') or mid, 'msg_type': message_type, 'msg_type_name': decoders.MSG_TYPE_NAMES.get(message_type, str(message_type)), 'from_id': v.get('fromId'), 'chat_id': chat_id, 'chat_type': chat_type, 'chat_type_name': decoders.CHAT_TYPE_NAMES.get(chat_type, str(chat_type)), 'scope': scope, 'anchor': anchor, 'at_me': self._detect_at_me(data), 'root_id': root_id, 'parent_id': v.get('parentId') or '', 'cid': v.get('cid') or '', 'position': v.get('position') or 0, 'create_time': v.get('createTime'), 'content': summary, 'content_data': data}
            out.append(msg)
            if save_storage is not None:
                try:
                    save_storage.save_message(msg)
                except Exception:
                    pass
        return out

    def get_chat_info(self, chat_id: str):
        resp = self.api('chats.PullChatsByIdsRequest', {'chatIds': [str(chat_id)]})
        chats = (resp or {}).get('chats') or {}
        for _, chat in chats.items():
            return chat
        return None

    def get_chats_info(self, chat_ids):
        ids = [str(cid) for cid in (chat_ids or []) if str(cid).strip()]
        if not ids:
            return {}
        resp = self.api('chats.PullChatsByIdsRequest', {'chatIds': ids})
        return (resp or {}).get('chats') or {}

    def pull_active_feed(self, count: int = 40):
        return self.api(
            'feed.PullFeedCardsRequest',
            {'type': 1, 'pullType': 1, 'count': max(1, int(count))},
        ) or {}

    def pull_reactions(self, message_ids):
        ids = [str(mid).strip() for mid in (message_ids or []) if str(mid).strip()]
        if not ids:
            return []
        resp = self.api(
            'reactions.PullReactionsRequest',
            {'messageIds': ids, 'fetchUsers': True, 'fetchChatters': True},
        ) or {}
        return decoders.extract_reactions_from_message_reactions(
            resp.get('messageReactions') or [], cmd=24
        )

    def is_thread_chat(self, chat_id: str) -> bool:
        chat_id = str(chat_id)
        if chat_id not in self._thread_chats:
            try:
                info = self.get_chat_info(chat_id)
            except Exception as e:
                logger.debug(f'查询会话模式失败,按普通会话处理: {e}')
                return False
            if info is None:
                return False
            self._thread_chats[chat_id] = decoders.is_thread_chat(info)
        return self._thread_chats[chat_id]

    def pull_history(self, chat_id: str, positions, save_storage=None):
        resp = self.api('messages.PullMessagesByPositionsRequest', {'chatId': str(chat_id), 'positions': [int(p) for p in positions]})
        messages = (resp or {}).get('messages') or {}
        thread_chat = self.is_thread_chat(chat_id)
        out = []
        for pos_key, v in sorted(messages.items(), key=lambda kv: int(kv[0])):
            message_type = decoders.enum_to_int(v.get('type', 0))
            chat_type = decoders.enum_to_int(v.get('chatType', 0))
            summary, data = decoders.decode_message_content(message_type, v.get('content', b''))
            root_id = v.get('rootId') or ''
            scope, anchor = decoders.resolve_scope(v.get('id'), message_type, chat_type, root_id, v.get('threadId') or '', thread_chat)
            msg = {'msg_id': v.get('id'), 'msg_type': message_type, 'msg_type_name': decoders.MSG_TYPE_NAMES.get(message_type, str(message_type)), 'from_id': v.get('fromId'), 'chat_id': v.get('chatId') or v.get('channelId') or str(chat_id), 'chat_type': chat_type, 'chat_type_name': decoders.CHAT_TYPE_NAMES.get(chat_type, str(chat_type)), 'scope': scope, 'anchor': anchor, 'at_me': self._detect_at_me(data), 'root_id': root_id, 'parent_id': v.get('parentId') or '', 'cid': v.get('cid') or '', 'position': v.get('position') or int(pos_key), 'create_time': v.get('createTime'), 'content': summary, 'content_data': data}
            out.append(msg)
            if save_storage is not None:
                try:
                    save_storage.save_message(msg)
                except Exception:
                    pass
        return out

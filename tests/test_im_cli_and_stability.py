import argparse
import gzip
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from larkx.client import LarkClient, _decode_gateway_error
from larkx.docs.cli import add_docs_parsers
from larkx.im.cli import add_im_parsers
from larkx.media import upload_file, upload_image, upload_media
from larkx.proto import decoders, proto_pb2 as P
from larkx.region import get_region
from larkx.storage import Storage


class _FakeAuth:
    def __init__(self):
        self.region = get_region('feishu')
        self.cookies = {'session': 'fake-session'}
        self.gateway_app_id = '161471'
        self.user_id = '100001'
        self.app_key = 'fake-app-key'
        self.device_id = 'fake-device'

    def require_valid(self):
        return True


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, content=b'', text=''):
        self.status_code = status_code
        self._json = json_data
        self.content = content
        self.text = text or (json.dumps(json_data) if json_data is not None else '')

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        if self._json is None:
            raise ValueError('no json')
        return self._json


class MediaUploadTests(unittest.TestCase):
    def test_single_shot_image_upload(self):
        auth = _FakeAuth()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'demo.png'
            p.write_bytes(b'\x89PNG\r\n\x1a\n123456')
            captured = {}

            def fake_post(url, **kwargs):
                captured['url'] = url
                captured['meta'] = json.loads(kwargs['data']['data'])
                return _FakeResponse(200, {
                    'code': 0,
                    'file': {
                        'file_key': 'img_v3_test_key',
                        'name': 'demo.png',
                        'mime': 'image/png',
                        'size': 14,
                    },
                })

            with patch('larkx.media.requests.post', side_effect=fake_post):
                res = upload_image(auth, str(p))

            self.assertEqual(captured['url'], 'https://internal-api-lark-file.feishu.cn/uni_api/upload/file')
            self.assertEqual(captured['meta']['file_type'], 2)
            self.assertEqual(captured['meta']['mount_point'], 'im_file')
            self.assertEqual(res['key'], 'img_v3_test_key')
            self.assertEqual(res['mime'], 'image/png')

    def test_upload_disables_redirects_and_rejects_307(self):
        auth = _FakeAuth()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'demo.png'
            p.write_bytes(b'\x89PNG\r\n\x1a\n123456')

            def fake_post(url, **kwargs):
                self.assertIs(kwargs.get('allow_redirects'), False)
                return _FakeResponse(307, text='redirect')

            with patch('larkx.media.requests.post', side_effect=fake_post):
                with self.assertRaises(RuntimeError):
                    upload_image(auth, str(p))

    def test_chunked_upload_rejects_nonzero_part_code_and_invalid_chunk_size(self):
        auth = _FakeAuth()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'big.bin'
            p.write_bytes(b'A' * 15)
            with self.assertRaises(ValueError):
                upload_media(auth, str(p), chunk_size=0)

            def fake_post(url, **kwargs):
                self.assertIs(kwargs.get('allow_redirects'), False)
                if url.endswith('/uni_api/upload/create'):
                    return _FakeResponse(200, {'upload_id': 'up_123'})
                if url.endswith('/uni_api/upload/part'):
                    return _FakeResponse(200, {'code': 5001, 'message': 'part rejected'})
                raise AssertionError(f'unexpected url: {url}')

            with patch('larkx.media.requests.post', side_effect=fake_post):
                with self.assertRaises(RuntimeError):
                    upload_media(auth, str(p), chunk_size=10)

    def test_chunked_file_upload(self):
        auth = _FakeAuth()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'big.bin'
            p.write_bytes(b'A' * 10 + b'B' * 5)
            calls = []

            def fake_post(url, **kwargs):
                calls.append((url, kwargs))
                if url.endswith('/uni_api/upload/create'):
                    return _FakeResponse(200, {'upload_id': 'up_123'})
                if url.endswith('/uni_api/upload/part'):
                    return _FakeResponse(200, {'code': 0})
                if url.endswith('/uni_api/upload/complete'):
                    body = json.loads(kwargs['data'])
                    self.assertEqual(body['upload_id'], 'up_123')
                    self.assertEqual(sorted(body['part_to_crc32'].keys()), ['1', '2'])
                    return _FakeResponse(200, {
                        'code': 0,
                        'file': {'file_key': 'file_v3_chunked_key', 'size': 15},
                    })
                raise AssertionError(f'unexpected url: {url}')

            with patch('larkx.media.requests.post', side_effect=fake_post):
                res = upload_media(auth, str(p), media_type='file', chunk_size=10)

            self.assertEqual(res['key'], 'file_v3_chunked_key')
            self.assertEqual(len(calls), 4)  # create + 2 parts + complete

    def test_upload_empty_file_rejected(self):
        auth = _FakeAuth()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'empty.txt'
            p.write_bytes(b'')
            with self.assertRaises(ValueError):
                upload_file(auth, str(p))


class DecoderAndStorageStabilityTests(unittest.TestCase):
    def test_placeholder_detection(self):
        self.assertTrue(decoders.is_unsupported_message_placeholder('当前版本暂不支持查看此消息，请升级至最新版本'))
        self.assertTrue(decoders.is_unsupported_message_placeholder("The current version doesn't support viewing this message."))
        self.assertFalse(decoders.is_unsupported_message_placeholder('正常消息内容'))

    def test_gzip_ws_frame_decompression(self):
        pkt = P.Packet()
        pkt.cmd = 6
        pkt.sid = 'sid_1'
        pkt.payload = b''
        frame = P.Frame()
        frame.service = 1
        frame.method = 1
        frame.payloadType = 'pb'
        frame.payloadEncoding = 'gzip'
        frame.payload = gzip.compress(pkt.SerializeToString())

        _, parsed = decoders.parse_ws_frame(frame.SerializeToString())
        self.assertEqual(parsed.get('cmd'), 6)
        self.assertEqual(parsed.get('sid'), 'sid_1')

    def test_non_im_frame_skipped(self):
        frame = P.Frame()
        frame.service = 99
        frame.method = 1
        frame.payloadType = 'json'
        frame.payload = b'{}'
        _, parsed = decoders.parse_ws_frame(frame.SerializeToString())
        self.assertTrue(parsed.get('_non_im_frame'))

    def test_gzip_decompression_bomb_rejected(self):
        pkt = P.Packet()
        pkt.cmd = 6
        pkt.payload = b'A' * 2048
        frame = P.Frame()
        frame.service = 1
        frame.method = 1
        frame.payloadType = 'pb'
        frame.payloadEncoding = 'gzip'
        frame.payload = gzip.compress(pkt.SerializeToString())

        with self.assertRaises(ValueError):
            decoders.parse_ws_frame(frame.SerializeToString(), max_decompressed_bytes=256)

    def test_extract_reactions_and_storage_dedup(self):
        evs = decoders.extract_reactions_from_message_reactions([
            {
                'messageId': '7001',
                'updateTime': 1700000000,
                'reactions': [
                    {'type': 'THUMBSUP', 'userIds': ['1001'], 'nanoUpdateTimes': {'1001': 1700000000123456789}},
                ],
            }
        ])
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]['emoji_type'], 'THUMBSUP')

        with tempfile.TemporaryDirectory() as tmp:
            st = Storage(url=f'sqlite:///{tmp}/test.db')
            self.assertTrue(st.save_reaction(evs[0], chat_id='9001', operator_name='Member'))
            # Exact duplicate should return False
            self.assertFalse(st.save_reaction(evs[0], chat_id='9001', operator_name='Member'))
            # State transition add -> remove -> add (even without nano_time) must be preserved
            ev_add1 = {'msg_id': '7002', 'emoji_type': 'OK', 'operator_id': '1001', 'action': 'add', 'action_time': 1700000010, 'nano_time': 0}
            ev_rem = {'msg_id': '7002', 'emoji_type': 'OK', 'operator_id': '1001', 'action': 'remove', 'action_time': 1700000011, 'nano_time': 0}
            ev_add2 = {'msg_id': '7002', 'emoji_type': 'OK', 'operator_id': '1001', 'action': 'add', 'action_time': 1700000011, 'nano_time': 0}
            self.assertTrue(st.save_reaction(ev_add1, chat_id='9001'))
            self.assertTrue(st.save_reaction(ev_rem, chat_id='9001'))
            self.assertTrue(st.save_reaction(ev_add2, chat_id='9001'))
            rows = st.list_reactions(msg_id='7002')
            self.assertEqual(len(rows), 3)

    def test_storage_placeholder_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = Storage(url=f'sqlite:///{tmp}/test.db')
            base_msg = {
                'msg_id': '8001',
                'chat_id': '9001',
                'chat_type': 2,
                'scope': 'chat',
                'anchor': '',
                'from_id': '1001',
                'msg_type': 4,
                'msg_type_name': 'TEXT',
                'content': '当前版本暂不支持查看此消息',
                'position': 10,
                'create_time': 1700000000,
            }
            self.assertTrue(st.save_message(base_msg))
            upgraded = dict(base_msg, msg_type=2, msg_type_name='POST', content='真实正文内容')
            self.assertTrue(st.save_message(upgraded))
            row = st.get_message_by_id('8001')
            self.assertEqual(row.content, '真实正文内容')
            self.assertEqual(st.get_chat_max_position('9001'), 10)


class GatewayErrorAndMediaSendTests(unittest.TestCase):
    def test_decode_gateway_json_error(self):
        resp = _FakeResponse(400, {'code': 10002, 'message': 'bad param'}, content=b'{"code":10002,"message":"bad param"}')
        msg = _decode_gateway_error(resp)
        self.assertIn('400', msg)
        self.assertIn('bad param', msg)

    def test_api_raises_on_nonzero_packet_status(self):
        client = LarkClient(_FakeAuth())
        fail_pkt = P.Packet()
        fail_pkt.status = 500
        try:
            with patch.object(client, '_gateway_post', return_value=fail_pkt.SerializeToString()):
                with self.assertRaises(RuntimeError):
                    client.api('messages.DeleteMessageRequest', {'id': '7001'})
        finally:
            client.loop.close()

    def test_detect_at_me_for_recovered_messages(self):
        client = LarkClient(_FakeAuth())
        try:
            ap = P.AtProperty(userId='100001', content='@Member')
            data = {'richText': {'atIds': ['e1'], 'elements': {'dictionary': {'e1': {'tag': 5, 'property': ap.SerializeToString()}}}}}
            self.assertTrue(client._detect_at_me(data))
            ap_other = P.AtProperty(userId='999999', content='@Other')
            data_other = {'richText': {'atIds': ['e1'], 'elements': {'dictionary': {'e1': {'tag': 5, 'property': ap_other.SerializeToString()}}}}}
            self.assertFalse(client._detect_at_me(data_other))
        finally:
            client.loop.close()

    def test_send_image_with_existing_key(self):
        client = LarkClient(_FakeAuth())
        resp_pkt = P.Packet()
        put_resp = P.PutMessageResponse()
        put_resp.message.id = '777777'
        resp_pkt.payload = put_resp.SerializeToString()

        with patch.object(client, '_gateway_post', return_value=resp_pkt.SerializeToString()) as mock_post:
            res = client.send_image('9001', 'img_v3_existing_key')
        client.loop.close()

        self.assertEqual(res['msg_id'], '777777')
        self.assertEqual(res['image_key'], 'img_v3_existing_key')
        self.assertFalse(res['uploaded'])
        mock_post.assert_called_once()


class IMCliSafetyTests(unittest.TestCase):
    def _build_parser(self):
        parser = argparse.ArgumentParser(prog='lark', allow_abbrev=False)
        sub = parser.add_subparsers(dest='cmd', required=True)
        add_im_parsers(sub)
        add_docs_parsers(sub)
        return parser

    def test_high_risk_commands_require_yes_in_json_mode(self):
        parser = self._build_parser()
        cases = [
            ['recall', '7001', '--json'],
            ['forward', '9001', '7001', '--json'],
            ['urgent', '9001', '7001', '--json'],
            ['pin', 'add', '9001', '7001', '--replace-oldest', '--json'],
            ['pin', 'remove', '9001', '123', '--json'],
            ['group', 'remove-member', '9001', '1001', '--json'],
            ['group', 'delete-tab', '9001', '55', '--json'],
            ['fav', 'remove', '88', '--json'],
            ['status', 'delete', '99', '--json'],
            ['doc', 'rm', 'nodcnDemo', '--json'],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                args = parser.parse_args(argv)
                out = io.StringIO()
                err = io.StringIO()
                with patch('sys.stdout', out), patch('sys.stderr', err):
                    rc = args.fn(args)
                self.assertEqual(rc, 2)
                parsed = json.loads(out.getvalue())
                self.assertTrue(parsed.get('blocked'))

    def test_abbreviated_yes_and_conflicting_urgent_flags_rejected(self):
        parser = self._build_parser()
        for argv in [
            ['recall', '7001', '--y'],
            ['doc', 'rm', 'nodcnDemo', '--y'],
            ['pin', 'add', '9001', '7001', '--replace-oldest', '--y'],
            ['urgent', '9001', '7001', '--users', '1001', '--all', '--yes'],
        ]:
            with self.subTest(argv=argv):
                with patch('sys.stderr', io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        parser.parse_args(argv)
                self.assertEqual(ctx.exception.code, 2)

    def test_dry_run_commands_return_zero_without_network(self):
        parser = self._build_parser()
        cases = [
            ['send-image', '9001', 'img_v3_demo', '--dry-run', '--json'],
            ['send-file', '9001', 'file_v3_demo', '--dry-run', '--json'],
            ['edit', '7001', 'updated', '--dry-run', '--json'],
            ['recall', '7001', '--dry-run', '--json'],
            ['forward', '9001', '7001', '7002', '--dry-run', '--json'],
            ['urgent', '9001', '7001', '--dry-run', '--json'],
            ['pin', 'add', '9001', '7001', '--dry-run', '--json'],
            ['pin', 'remove', '9001', '123', '--dry-run', '--json'],
            ['group', 'create', 'TestGroup', '--dry-run', '--json'],
            ['group', 'update', '9001', '--name', 'NewName', '--dry-run', '--json'],
            ['fav', 'add', '9001', '7001', '--dry-run', '--json'],
            ['status', 'create', 'Focus', '--dry-run', '--json'],
            ['status', 'set', '123', '--duration', '30', '--dry-run', '--json'],
            ['status', 'clear', '--dry-run', '--json'],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                args = parser.parse_args(argv)
                out = io.StringIO()
                with patch('sys.stdout', out):
                    rc = args.fn(args)
                self.assertEqual(rc, 0)
                parsed = json.loads(out.getvalue())
                self.assertTrue(parsed.get('dry_run'))


if __name__ == '__main__':
    unittest.main()

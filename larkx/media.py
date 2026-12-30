import json
import mimetypes
import os
import zlib
from pathlib import Path
import requests
from loguru import logger
from .auth import LarkAuth
from .config import load_config
from .region import get_region

# Feishu Web /uni_api/upload/* threshold (4 MiB matches web-client-next)
CHUNK_THRESHOLD_BYTES = 4 * 1024 * 1024
UPLOAD_FILE_TYPE_FILE = 1
UPLOAD_FILE_TYPE_IMAGE = 2
UPLOAD_FILE_TYPE_STICKER = 3
UPLOAD_FILE_TYPE_AUDIO = 4
UPLOAD_FILE_TYPE_MEDIA = 5
UPLOAD_FILE_TYPE_AVATAR = 7

_MEDIA_TYPE_MAP = {
    'file': UPLOAD_FILE_TYPE_FILE,
    'image': UPLOAD_FILE_TYPE_IMAGE,
    'sticker': UPLOAD_FILE_TYPE_STICKER,
    'audio': UPLOAD_FILE_TYPE_AUDIO,
    'media': UPLOAD_FILE_TYPE_MEDIA,
    'avatar': UPLOAD_FILE_TYPE_AVATAR,
}


def message_resource_url(msg_id: str, key: str, chat_id: str, host: str=None) -> str:
    """host 为所属区域的文件主机(LarkAuth.region.file_host),不传时取 LARKX_REGION。"""
    host = host or get_region(load_config()['region']).file_host
    return f'{host}/download/messages/{msg_id}/keys/{key}?chat_id={chat_id}'


def extract_resource_key(msg_type: int, content_data: dict) -> str:
    if not content_data:
        return ''
    if msg_type == 5:
        v2 = content_data.get('imageV2') or {}
        if v2.get('imageKey'):
            return v2['imageKey']
        img = (content_data.get('image') or {}).get('origin') or {}
        return img.get('key') or (content_data.get('image') or {}).get('imageKey', '')
    if msg_type in (3, 15, 7, 10):
        return content_data.get('key', '')
    return ''


def download(auth: LarkAuth, url: str, out_path: str=None, max_bytes: int=200 * 1024 * 1024):
    with requests.get(url, cookies=auth.cookies, timeout=60, stream=True) as r:
        r.raise_for_status()
        content_type = r.headers.get('content-type', '')
        if not out_path:
            buf = b''
            for chunk in r.iter_content(1 << 16):
                buf += chunk
                if len(buf) > max_bytes:
                    raise ValueError('文件过大')
            return (buf, content_type)
        n = 0
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, 'wb') as f:
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)
                n += len(chunk)
                if n > max_bytes:
                    raise ValueError('文件过大')
        return (out_path, content_type, n)


def download_message_resource(auth: LarkAuth, msg: dict, out_path: str=None):
    key = extract_resource_key(msg.get('msg_type', 0), msg.get('content_data') or {})
    if not key:
        raise ValueError('该消息没有可下载的资源')
    url = message_resource_url(msg['msg_id'], key, msg['chat_id'], host=auth.region.file_host)
    logger.info(f'下载资源: {url}')
    return download(auth, url, out_path)


def _upload_headers(auth: LarkAuth) -> dict:
    return {
        'origin': auth.region.web_origin,
        'referer': auth.region.web_origin + '/',
        'x-Source': 'web',
        'x-web-version': '3.9.32',
        'X-AppID': str(auth.gateway_app_id),
        'locale': auth.region.locale,
    }


def _parse_upload_response(resp: requests.Response) -> dict:
    if not (200 <= resp.status_code < 300):
        try:
            payload = resp.json()
        except Exception:
            payload = None
        if isinstance(payload, dict):
            err = payload.get('err')
            if isinstance(err, dict):
                msg = err.get('user_err_message') or err.get('message') or str(err)
                code = err.get('code', resp.status_code)
                raise RuntimeError(f'上传失败 (HTTP {resp.status_code}, code={code}): {msg}')
            if payload.get('message'):
                raise RuntimeError(f"上传失败 (HTTP {resp.status_code}): {payload.get('message')}")
        raise RuntimeError(f'上传失败 (HTTP {resp.status_code}): {resp.text[:240]}')
    try:
        payload = resp.json()
    except Exception as exc:
        raise RuntimeError(f'上传响应解析失败 (HTTP {resp.status_code}): {resp.text[:240]}') from exc
    if not isinstance(payload, dict) or payload.get('code') != 0:
        raise RuntimeError(f"上传失败: {payload.get('message') if isinstance(payload, dict) else payload}")
    file_info = payload.get('file') or {}
    key = file_info.get('file_key') or file_info.get('file_token') or ''
    if not key:
        raise RuntimeError(f'上传成功但响应缺少 file_key: {payload}')
    return {
        'key': key,
        'name': file_info.get('name') or '',
        'mime': file_info.get('mime') or '',
        'size': int(file_info.get('size') or 0),
        'raw': payload,
    }


def upload_media(
    auth: LarkAuth,
    file_path: str,
    *,
    media_type: str = 'file',
    filename: str = None,
    mime: str = None,
    mount_point: str = 'im_file',
    chunk_size: int = CHUNK_THRESHOLD_BYTES,
    timeout: int = 120,
) -> dict:
    """Upload a local image/file via Feishu Web `/uni_api/upload/*` and return `{key, name, mime, size, raw}`."""
    auth.require_valid()
    if int(chunk_size) <= 0:
        raise ValueError('chunk_size 必须为正整数')
    key_type = _MEDIA_TYPE_MAP.get((media_type or 'file').strip().lower())
    if key_type is None:
        raise ValueError(f"不支持的 media_type: {media_type!r}, 可选: {', '.join(_MEDIA_TYPE_MAP)}")

    path = Path(file_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f'文件不存在: {path}')
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f'文件为空，无法上传: {path}')

    resolved_name = (filename or path.name).strip() or path.name
    guessed_mime, _ = mimetypes.guess_type(resolved_name)
    resolved_mime = (mime or guessed_mime or ('image/png' if key_type == UPLOAD_FILE_TYPE_IMAGE else 'application/octet-stream')).strip()
    meta = {
        'mime': resolved_mime,
        'name': resolved_name,
        'size': size,
        'mount_point': mount_point,
        'file_type': key_type,
    }
    headers = _upload_headers(auth)
    base_url = auth.region.file_host

    if size < chunk_size:
        url = f'{base_url}/uni_api/upload/file'
        with path.open('rb') as fp:
            resp = requests.post(
                url,
                headers=headers,
                cookies=auth.cookies,
                data={'data': json.dumps(meta, ensure_ascii=False)},
                files={'file': (resolved_name, fp, resolved_mime)},
                allow_redirects=False,
                timeout=timeout,
            )
        result = _parse_upload_response(resp)
        result['name'] = result['name'] or resolved_name
        result['mime'] = result['mime'] or resolved_mime
        result['size'] = result['size'] or size
        return result

    # Chunked upload for large files (>= 4 MiB)
    create_resp = requests.post(
        f'{base_url}/uni_api/upload/create',
        headers={**headers, 'content-type': 'application/json'},
        cookies=auth.cookies,
        data=json.dumps(meta, ensure_ascii=False),
        allow_redirects=False,
        timeout=timeout,
    )
    if not (200 <= create_resp.status_code < 300):
        raise RuntimeError(f'分片上传初始化失败 (HTTP {create_resp.status_code}): {create_resp.text[:240]}')
    try:
        create_data = create_resp.json()
    except Exception as exc:
        raise RuntimeError(f'分片上传初始化响应解析失败: {create_resp.text[:240]}') from exc
    if not isinstance(create_data, dict):
        raise RuntimeError(f'分片上传初始化响应格式异常: {create_data}')
    if create_data.get('code') not in (None, 0):
        raise RuntimeError(f"分片上传初始化失败 (code={create_data.get('code')}): {create_data.get('message', '')}")
    upload_id = create_data.get('upload_id') or ''
    if not upload_id:
        raise RuntimeError(f'分片上传初始化响应缺少 upload_id: {create_data}')

    part_to_crc32 = {}
    with path.open('rb') as fp:
        offset = 0
        part_id = 1
        while offset < size:
            chunk = fp.read(chunk_size)
            if not chunk:
                break
            end_offset = offset + len(chunk)
            part_meta = {
                'upload_id': upload_id,
                'part': {
                    'part_id': part_id,
                    'offset': end_offset,
                    'size': len(chunk),
                },
            }
            part_resp = requests.post(
                f'{base_url}/uni_api/upload/part',
                headers=headers,
                cookies=auth.cookies,
                data={'data': json.dumps(part_meta, ensure_ascii=False)},
                files={'file': (resolved_name, chunk, 'application/octet-stream')},
                allow_redirects=False,
                timeout=timeout,
            )
            if not (200 <= part_resp.status_code < 300):
                raise RuntimeError(f'分片 #{part_id} 上传失败 (HTTP {part_resp.status_code}): {part_resp.text[:240]}')
            if part_resp.text and part_resp.text.strip():
                try:
                    part_body = part_resp.json()
                except Exception as exc:
                    raise RuntimeError(f'分片 #{part_id} 响应解析失败: {part_resp.text[:240]}') from exc
                if isinstance(part_body, dict) and part_body.get('code') not in (None, 0):
                    raise RuntimeError(f"分片 #{part_id} 上传失败 (code={part_body.get('code')}): {part_body.get('message', '')}")
            part_to_crc32[str(part_id)] = zlib.crc32(chunk) & 0xFFFFFFFF
            offset = end_offset
            part_id += 1

    if offset != size:
        raise RuntimeError(f'分片上传提前结束：期望上传 {size} 字节，实际仅读取 {offset} 字节')

    complete_body = {
        'mime': resolved_mime,
        'name': resolved_name,
        'upload_id': upload_id,
        'file_type': key_type,
        'part_to_crc32': part_to_crc32,
    }
    complete_resp = requests.post(
        f'{base_url}/uni_api/upload/complete',
        headers={**headers, 'content-type': 'application/json'},
        cookies=auth.cookies,
        data=json.dumps(complete_body, ensure_ascii=False),
        allow_redirects=False,
        timeout=timeout,
    )
    result = _parse_upload_response(complete_resp)
    result['name'] = result['name'] or resolved_name
    result['mime'] = result['mime'] or resolved_mime
    result['size'] = result['size'] or size
    return result


def upload_image(auth: LarkAuth, image_path: str, *, filename: str = None, mime: str = None) -> dict:
    return upload_media(auth, image_path, media_type='image', filename=filename, mime=mime)


def upload_file(auth: LarkAuth, file_path: str, *, filename: str = None, mime: str = None) -> dict:
    return upload_media(auth, file_path, media_type='file', filename=filename, mime=mime)

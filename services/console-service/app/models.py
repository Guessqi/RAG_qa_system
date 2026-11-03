"""独立模型管理：密钥只在后端保存；OCR 用小型测试图片验证结构化接口。"""
import json
import struct
import zlib
import time
import urllib.error
import urllib.request

from ingest_contracts.model_config import ROLES, merge_model, public_model, save_model
from .multipart import build_multipart


def _ocr_test_image() -> bytes:
    """无外部依赖生成 64×64 空白 PNG，仅用于连接测试。"""
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff)
    header = struct.pack('>IIBBBBB', 64, 64, 8, 2, 0, 0, 0)
    pixels = (b'\x00' + b'\xff' * 64 * 3) * 64
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + chunk(b'IDAT', zlib.compress(pixels)) + chunk(b'IEND', b'')


def list_models():
    return [public_model(role) for role in ROLES]


def test_model(role: str, changes: dict) -> dict:
    value = merge_model(role, changes)
    protocol = value['protocol']
    endpoint = value['base_url'] if role == 'ocr' else value['base_url'] + ('/api/tags' if protocol == 'ollama' else '/models')
    headers = {}
    if value['api_key'] and protocol != 'ollama':
        header = value.get('api_key_header', 'Authorization') if role == 'ocr' else 'Authorization'
        headers[header] = ('Bearer ' if header == 'Authorization' else '') + value['api_key']
    body = None
    if role == 'ocr':
        image = _ocr_test_image()
        content_type, body = build_multipart(filename='connection-test.png', data=image, content_type='image/png', fields={})
        headers['Content-Type'] = content_type
    request = urllib.request.Request(endpoint, data=body, headers=headers)
    started = time.monotonic()
    try:
        # 禁止重定向，防止供应商重定向把 Authorization 发送到其他地址。
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, hdrs, newurl):
                return None
        timeout = value['timeout_s'] if role == 'ocr' else min(value['timeout_s'], 15)
        with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
            data = json.loads(response.read(2 * 1024 * 1024))
        if not isinstance(data, dict):
            raise ValueError('invalid model list')
        if role == 'ocr':
            structured = data.get('result')
            valid = data.get('success') is True and isinstance(structured, dict) and any(
                isinstance(structured.get(key), kind) for key, kind in
                [('parsing_res_list', list), ('overall_ocr_res', dict), ('layout_det_res', dict)])
            result = {'ok': valid,
                      'detail': '测试图片请求成功，OCR 鉴权及结构化响应通过' if valid else '响应不是兼容的结构化 OCR 结果',
                      'info': {'probe': 'test_image', 'structure_valid': valid}}
        else:
            rows = data.get('models' if protocol == 'ollama' else 'data')
            if not isinstance(rows, list):
                raise ValueError('invalid model list')
            names = [str(m.get('name') or m.get('model') or m.get('id') or '') for m in rows if isinstance(m, dict)]
            found = value['model'] in names or (protocol == 'ollama' and value['model'] + ':latest' in names)
            detail = '连接和鉴权通过，已找到模型' if found else '服务可达，但模型列表中没有所填模型，请核对名称'
            result = {'ok': found, 'detail': detail, 'info': {'model_count': len(names), 'model_found': found}}
    except urllib.error.HTTPError as exc:
        result = {'ok': False, 'detail': f'服务返回 HTTP {exc.code}；请检查地址、权限和密钥', 'info': {}}
    except (OSError, urllib.error.URLError):
        result = {'ok': False, 'detail': '连接失败或超时，请检查服务地址和网络', 'info': {}}
    except (ValueError, TypeError):
        result = {'ok': False, 'detail': '响应格式不兼容，请检查服务协议和接口地址', 'info': {}}
    result['elapsed_ms'] = round((time.monotonic() - started) * 1000, 1)
    return result

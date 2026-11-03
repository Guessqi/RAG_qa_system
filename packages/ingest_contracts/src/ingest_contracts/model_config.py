"""模型连接配置（纯标准库，可由启动器直接加载，不依赖契约包初始化）。"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import tempfile
import threading
from urllib.parse import urlsplit

MODEL_FILE = Path(__file__).resolve().parents[4] / '.console' / 'models.json'
LOCK = threading.RLock()
ROLES = {'embedding': '嵌入模型', 'vlm': '视觉模型', 'ocr': 'OCR 文字识别'}
LEGACY_KEYS = {'embedding': 'model', 'vlm': 'vlm', 'ocr': 'ocr'}


def read_store() -> dict:
    if not MODEL_FILE.is_file():
        return {}
    data = json.loads(MODEL_FILE.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('模型配置文件格式错误')
    return data


def defaults(role: str, env=None) -> dict:
    if role not in ROLES:
        raise ValueError('未知模型用途')
    e = os.environ if env is None else env
    if role == 'ocr':
        key = e.get('OCR_API_KEY', '')
        return {
            'mode': 'api_key' if key else 'local', 'protocol': 'pp_structure',
            'base_url': e.get('OCR_API_URL') or 'http://10.1.85.122:8001/ocr_structure',
            'model': '', 'api_key': key, 'api_key_header': e.get('OCR_API_KEY_HEADER') or 'Authorization',
            'timeout_s': float(e.get('OCR_TIMEOUT') or 120), 'dim': 1024,
        }
    embed = role == 'embedding'
    prefix = 'INGEST_EMBED' if embed else 'VLM'
    protocol = e.get('INGEST_EMBED_BACKEND' if embed else 'VLM_PROVIDER', 'ollama')
    protocol = protocol if protocol in ('ollama', 'openai') else 'ollama'
    key = e.get(prefix + '_API_KEY', '')
    return {
        'mode': 'api_key' if protocol == 'openai' and key else 'local',
        'protocol': protocol,
        'base_url': (e.get('INGEST_EMBED_API_URL', '') if protocol == 'openai' and embed else '')
            or e.get('INGEST_OLLAMA_URI' if embed else 'VLM_API_URL')
            or (e.get('OLLAMA_URI') if embed else '')
            or ('http://127.0.0.1:11434' if embed else 'http://10.1.85.122:11434'),
        'model': e.get(prefix + '_MODEL') or ('bge-m3:latest' if embed else 'qwen3-vl:2b'),
        'api_key': key,
        'timeout_s': float(e.get('INGEST_EMBED_TIMEOUT_S' if embed else 'VLM_TIMEOUT') or (60 if embed else 900)),
        'dim': 1024,
    }


def get_model(role: str, env=None) -> dict:
    value = defaults(role, env)
    stored = read_store().get(role)
    if stored is None:
        # 兼容旧组件页保存过的模型地址；只迁移模型字段。
        legacy = MODEL_FILE.with_name('components.json')
        if legacy.is_file():
            old = json.loads(legacy.read_text(encoding='utf-8')).get(LEGACY_KEYS[role], {}).get('values', {})
            for name in ('model', 'dim'):
                if name in old:
                    value[name] = old[name]
            if old.get('ollama_uri'):
                value['base_url'] = old['ollama_uri']
            if role == 'ocr':
                if old.get('api_url'):
                    value['base_url'] = old['api_url']
                if old.get('token'):
                    value.update(api_key=old['token'], mode='api_key')
    else:
        value.update(stored)
    return value


def validated(value: dict, role: str | None = None) -> dict:
    result = dict(value)
    if result.get('mode') not in ('local', 'api_key'):
        raise ValueError('请选择本地部署或 API Key 模式')
    if result['mode'] == 'api_key':
        result['protocol'] = 'pp_structure' if role == 'ocr' else 'openai'
        if not str(result.get('api_key') or '').strip():
            raise ValueError('API Key 模式必须提供密钥')
    if role == 'ocr' and result.get('protocol') != 'pp_structure':
        raise ValueError('OCR 目前支持 PP-Structure 兼容的结构化识别协议')
    if result.get('protocol') not in (('pp_structure',) if role == 'ocr' else ('ollama', 'openai')):
        raise ValueError('仅支持 Ollama 或 OpenAI 兼容协议')
    url = str(result.get('base_url') or '').strip().rstrip('/')
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError('服务地址必须是 HTTP(S) 基址，不能包含账号、查询参数或锚点')
    try:
        parts.port
    except ValueError:
        raise ValueError('服务端口无效') from None
    if result['protocol'] == 'openai':
        for suffix in ('/chat/completions', '/embeddings', '/models'):
            if url.endswith(suffix):
                url = url[:-len(suffix)]
                break
        if not urlsplit(url).path.strip('/'):
            url += '/v1'
    elif result['protocol'] == 'ollama':
        for suffix in ('/api/chat', '/api/embed', '/api'):
            if url.endswith(suffix):
                url = url[:-len(suffix)]
                break
    elif not parts.path.strip('/'):
        url += '/ocr_structure'
    result['base_url'] = url
    result['model'] = str(result.get('model') or '').strip()
    if not result['model'] and role != 'ocr':
        raise ValueError('模型名称不能为空')
    result['timeout_s'] = float(result.get('timeout_s') or 60)
    if not math.isfinite(result['timeout_s']) or not 0 < result['timeout_s'] <= 1800:
        raise ValueError('超时必须在 0 到 1800 秒之间')
    if int(result.get('dim', 1024)) != 1024:
        raise ValueError('当前向量契约仅支持 1024 维')
    result['dim'] = 1024
    if role == 'ocr':
        header = str(result.get('api_key_header') or 'Authorization')
        if header not in ('Authorization', 'X-API-Key', 'api-key'):
            raise ValueError('不支持的 API Key 请求头')
        result['api_key_header'] = header
    result['api_key'] = str(result.get('api_key') or '').strip()
    if '\n' in result['api_key'] or '\r' in result['api_key']:
        raise ValueError('API Key 不允许包含换行')
    return result


def merge_model(role: str, changes: dict) -> dict:
    allowed = {'mode', 'protocol', 'base_url', 'model', 'api_key', 'timeout_s', 'dim', 'clear_api_key', 'api_key_header'}
    if set(changes) - allowed:
        raise ValueError('包含未知模型配置字段')
    value = get_model(role)
    # 空密钥表示保持原值；明确清除必须使用 clear_api_key。
    value.update({k: v for k, v in changes.items() if k not in ('api_key', 'clear_api_key')})
    if changes.get('clear_api_key'):
        value['api_key'] = ''
    elif changes.get('api_key'):
        value['api_key'] = changes['api_key']
    return validated(value, role)


def public_model(role: str, value: dict | None = None) -> dict:
    raw = dict(get_model(role) if value is None else value)
    has_key = bool(raw.pop('api_key', ''))
    return {'key': role, 'title': ROLES[role], **raw, 'api_key_configured': has_key}


def save_model(role: str, changes: dict) -> dict:
    with LOCK:
        value = merge_model(role, changes)
        store = read_store()
        store[role] = value
        MODEL_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=MODEL_FILE.parent, prefix='.models-', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(store, handle, ensure_ascii=False, indent=2)
            os.replace(temporary, MODEL_FILE)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return public_model(role, value)


def runtime_env() -> dict[str, str]:
    """只导出已保存/旧组件配置；未配置时保持部署环境原样。"""
    saved = read_store()
    legacy = MODEL_FILE.with_name('components.json')
    old = json.loads(legacy.read_text(encoding='utf-8')) if legacy.is_file() else {}
    result = {}
    for role in ROLES:
        if role not in saved and LEGACY_KEYS[role] not in old:
            continue
        v = validated(get_model(role), role)
        if role == 'embedding':
            result.update(INGEST_EMBED_BACKEND=v['protocol'], INGEST_EMBED_MODEL=v['model'],
                          INGEST_OLLAMA_URI=v['base_url'], INGEST_EMBED_API_URL=v['base_url'],
                          INGEST_EMBED_API_KEY=v['api_key'] if v['protocol'] == 'openai' else '',
                          INGEST_EMBED_TIMEOUT_S=str(v['timeout_s']))
        elif role == 'vlm':
            result.update(VLM_PROVIDER=v['protocol'], VLM_MODEL=v['model'], VLM_API_URL=v['base_url'],
                          VLM_API_KEY=v['api_key'] if v['protocol'] == 'openai' else '',
                          VLM_TIMEOUT=str(int(v['timeout_s'])))
        else:
            result.update(OCR_PROVIDER='pp_structure', OCR_API_URL=v['base_url'],
                          OCR_API_KEY=v['api_key'], OCR_API_KEY_HEADER=v['api_key_header'],
                          OCR_TIMEOUT=str(int(v['timeout_s'])))
    return result

"""模型配置隔离测试，不启动 HTTP 服务，不调用外部供应商。"""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / 'services/console-service'), str(ROOT / 'packages/ingest_contracts/src')]
from ingest_contracts import model_config as config
from app import components, models, server


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.patcher = patch.object(config, 'MODEL_FILE', Path(self.temp.name) / 'models.json')
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.env = patch.dict('os.environ', {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def api(self):
        return dict(mode='api_key', base_url='https://provider.example', model='test-model', api_key='secret-unit-test')

    def test_separate_components_and_routes(self):
        keys = {s.key for s in components.COMPONENTS}
        self.assertFalse(keys & {'model', 'vlm', 'ocr'})
        self.assertEqual({item['key'] for item in models.list_models()}, {'embedding', 'vlm', 'ocr'})
        handler = object.__new__(server.Handler)
        self.assertIsNotNone(handler._resolve('GET', '/models'))
        self.assertIsNotNone(handler._resolve('POST', '/models/embedding/test'))
        self.assertIsNone(handler._resolve('POST', '/models/nope'))

    def test_save_key_never_in_read_or_save_response(self):
        saved = config.save_model('embedding', self.api())
        self.assertTrue(saved['api_key_configured'])
        self.assertNotIn('secret-unit-test', json.dumps(saved))
        self.assertNotIn('secret-unit-test', json.dumps(models.list_models()))
        self.assertEqual(config.get_model('embedding')['api_key'], 'secret-unit-test')
        config.save_model('embedding', {'model': 'changed', 'api_key': ''})
        self.assertEqual(config.get_model('embedding')['api_key'], 'secret-unit-test')

    def test_missing_key_and_invalid_urls_rejected(self):
        with self.assertRaises(ValueError):
            config.save_model('vlm', {**self.api(), 'api_key': ''})
        for url in ('ftp://example.com', 'http://user:pass@example.com', 'http://example.com?key=bad'):
            with self.assertRaises(ValueError):
                config.save_model('vlm', {**self.api(), 'base_url': url})
        self.assertFalse(config.MODEL_FILE.exists())

    def test_local_openai_and_runtime_env(self):
        config.save_model('embedding', {'mode': 'local', 'protocol': 'openai', 'base_url': 'http://127.0.0.1:8000', 'model': 'bge'})
        env = config.runtime_env()
        self.assertEqual(env['INGEST_EMBED_API_URL'], 'http://127.0.0.1:8000/v1')
        self.assertEqual(env['INGEST_EMBED_API_KEY'], '')
        config.save_model('vlm', self.api())
        self.assertEqual(config.runtime_env()['VLM_PROVIDER'], 'openai')
        self.assertEqual(config.runtime_env()['VLM_API_KEY'], 'secret-unit-test')

    def test_legacy_model_migration(self):
        config.MODEL_FILE.with_name('components.json').write_text(json.dumps({'model': {'values': {'ollama_uri': 'http://192.168.1.8:11434', 'model': 'legacy'}}}))
        self.assertEqual(config.get_model('embedding')['model'], 'legacy')
        self.assertEqual(config.runtime_env()['INGEST_OLLAMA_URI'], 'http://192.168.1.8:11434')

    def test_probe_sends_key_only_from_backend(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"data":[{"id":"test-model"}]}'
        opener = Mock()
        opener.open.return_value = response
        with patch.object(models.urllib.request, 'build_opener', return_value=opener):
            result = models.test_model('embedding', self.api())
        self.assertTrue(result['ok'])
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, 'https://provider.example/v1/models')
        self.assertEqual(request.get_header('Authorization'), 'Bearer secret-unit-test')
        self.assertNotIn('secret-unit-test', json.dumps(result))
        self.assertFalse(config.MODEL_FILE.exists())

    def test_api_handler_response_and_restart(self):
        handler = object.__new__(server.Handler)
        handler._read_json = lambda: {'values': self.api()}
        responses = []
        handler._ok = lambda **payload: responses.append(payload)
        handler._h_model('/models/embedding', {})
        self.assertEqual(responses[0]['restart_required'], ['embed', 'orchestrator'])
        self.assertNotIn('secret-unit-test', json.dumps(responses))

    def test_managed_services_get_saved_model(self):
        from app import config_store
        config.save_model('embedding', self.api())
        with patch.object(config_store, 'read_overrides_raw', return_value={}):
            result = config_store.env_for_managed_service({'INGEST_EMBED_BACKEND': 'ollama'})
        self.assertEqual(result['INGEST_EMBED_BACKEND'], 'openai')
        self.assertEqual(result['INGEST_EMBED_MODEL'], 'test-model')

    def test_clear_key_switch_local(self):
        config.save_model('embedding', self.api())
        with self.assertRaises(ValueError):
            config.save_model('embedding', {'clear_api_key': True})
        config.save_model('embedding', {'mode': 'local', 'protocol': 'ollama', 'clear_api_key': True})
        self.assertFalse(config.public_model('embedding')['api_key_configured'])
        self.assertEqual(config.runtime_env()['INGEST_EMBED_API_KEY'], '')

    def test_generic_config_view_masks_api_keys(self):
        from app import config_store
        catalog = {'groups': [{'service': 'parse', 'items': [
            {'name': 'VLM_API_KEY', 'kind': 'str', 'default': ''}]}]}
        with patch.object(config_store, 'build_catalog', return_value=catalog), \
                patch.object(config_store, 'read_overrides_raw', return_value={}), \
                patch.dict('os.environ', {'VLM_API_KEY': 'unit-private'}):
            self.assertNotIn('unit-private', json.dumps(config_store.build_values_view()))

    def test_ocr_settings_migrate_and_reach_runtime(self):
        config.MODEL_FILE.with_name('components.json').write_text(json.dumps({'ocr': {'values': {
            'api_url': 'https://ocr.example/ocr_structure', 'token': 'ocr-private'}}}))
        value = config.public_model('ocr')
        self.assertTrue(value['api_key_configured'])
        self.assertEqual(value['protocol'], 'pp_structure')
        self.assertNotIn('ocr-private', json.dumps(value))
        env = config.runtime_env()
        self.assertEqual(env['OCR_API_URL'], 'https://ocr.example/ocr_structure')
        self.assertEqual(env['OCR_API_KEY'], 'ocr-private')
        self.assertNotIn('VLM_PROVIDER', env)

    def test_ocr_api_key_and_protocol(self):
        with self.assertRaises(ValueError):
            config.save_model('ocr', {'mode': 'api_key'})
        config.save_model('ocr', {'mode': 'api_key', 'api_key': 'ocr-private',
                                 'base_url': 'https://ocr.example/recognize', 'api_key_header': 'X-API-Key'})
        self.assertEqual(config.runtime_env()['OCR_API_KEY_HEADER'], 'X-API-Key')
        self.assertEqual(config.runtime_env()['OCR_API_URL'], 'https://ocr.example/recognize')
        with self.assertRaises(ValueError):
            config.save_model('ocr', {'api_key_header': 'Host'})
        with self.assertRaises(ValueError):
            config.save_model('ocr', {'mode': 'local', 'protocol': 'openai'})

    def test_ocr_probe_uploads_image_and_checks_structure(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"success":true,"result":{"parsing_res_list":[],"width":64,"height":64}}'
        opener = Mock()
        opener.open.return_value = response
        with patch.object(models.urllib.request, 'build_opener', return_value=opener):
            result = models.test_model('ocr', {'mode': 'api_key', 'api_key': 'ocr-private', 'api_key_header': 'X-API-Key'})
        self.assertTrue(result['ok'])
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(opener.open.call_args.kwargs['timeout'], 120)
        self.assertEqual(request.get_header('X-api-key'), 'ocr-private')
        self.assertIn(b'name="file"', request.data)
        self.assertIn(models._ocr_test_image(), request.data)
        self.assertNotIn('ocr-private', json.dumps(result))
        self.assertFalse(config.MODEL_FILE.exists())

    def test_ocr_api_handler_requires_parse_restart(self):
        handler = object.__new__(server.Handler)
        handler._read_json = lambda: {'values': {'mode': 'local'}}
        responses = []
        handler._ok = lambda **payload: responses.append(payload)
        handler._h_model('/models/ocr', {})
        self.assertEqual(responses[0]['restart_required'], ['parse'])

    def test_ocr_probe_rejects_plain_text_response(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"success":true,"result":{"text":"hello"}}'
        opener = Mock()
        opener.open.return_value = response
        with patch.object(models.urllib.request, 'build_opener', return_value=opener):
            self.assertFalse(models.test_model('ocr', {})['ok'])


if __name__ == '__main__':
    unittest.main()

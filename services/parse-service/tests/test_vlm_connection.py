"""只导入视觉客户端，跳过 ASGI 应用初始化；所有 HTTP 均模拟。"""
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for name, path in [('app', ROOT / 'app'), ('app.core', ROOT / 'app/core'),
                   ('app.core.img_service', ROOT / 'app/core/img_service')]:
    package = types.ModuleType(name)
    package.__path__ = [str(path)]
    sys.modules[name] = package

from PIL import Image
import requests
from app.core.img_service import vlm_client as vlm


class VlmTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.image = Path(self.temp.name) / 'sample.png'
        Image.new('RGB', (4, 4), 'white').save(self.image)
        self.flags = patch.multiple(vlm.config, VLM_ENABLED=True, VLM_PROVIDER='openai',
            VLM_API_URL='https://provider.example/v1', VLM_API_KEY='unit-secret',
            VLM_MODEL='vision-test', VLM_MAX_ATTEMPTS=1, VLM_FAIL_FAST=True)
        self.flags.start()
        self.addCleanup(self.flags.stop)

    def test_multimodal_request_and_response(self):
        response = Mock(status_code=200)
        response.json.return_value = {'choices': [{'message': {'content': '{"type":"chart","description":"销售图表"}'}}]}
        with patch.object(vlm.requests, 'post', return_value=response) as post:
            result = vlm.describe_image(str(self.image))
        self.assertEqual(result['description'], '销售图表')
        self.assertEqual(result['type'], 'chart')
        self.assertEqual(post.call_args.args[0], 'https://provider.example/v1/chat/completions')
        args = post.call_args.kwargs
        self.assertEqual(args['headers']['Authorization'], 'Bearer unit-secret')
        self.assertFalse(args['allow_redirects'])
        message = args['json']['messages'][0]
        self.assertEqual(message['content'][1]['type'], 'image_url')
        self.assertTrue(message['content'][1]['image_url']['url'].startswith('data:image/jpeg;base64,'))
        self.assertNotIn('options', args['json'])

    def test_ollama_still_uses_native_messages(self):
        response = Mock(status_code=200)
        response.json.return_value = {'message': {'content': '{"description":"本地识别"}'}}
        with patch.object(vlm.config, 'VLM_PROVIDER', 'ollama'), patch.object(vlm.requests, 'post', return_value=response) as post:
            result = vlm.describe_image(str(self.image))
        self.assertEqual(result['description'], '本地识别')
        self.assertTrue(post.call_args.args[0].endswith('/api/chat'))
        self.assertIn('images', post.call_args.kwargs['json']['messages'][0])
        self.assertEqual(post.call_args.kwargs['headers'], {})

    def test_auth_error_does_not_include_response_body(self):
        response = Mock(status_code=401, text='unit-secret')
        response.raise_for_status.side_effect = requests.HTTPError('HTTP 401', response=response)
        with patch.object(vlm.requests, 'post', return_value=response):
            with self.assertRaises(vlm.VlmClientError) as error:
                vlm.describe_image(str(self.image))
        self.assertNotIn('unit-secret', str(error.exception))


if __name__ == '__main__':
    unittest.main()

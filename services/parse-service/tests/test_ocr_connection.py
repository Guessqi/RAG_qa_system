"""OCR 连接适配回归：不初始化 ASGI、不发送真实请求。"""
from pathlib import Path
import sys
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

import requests
from app.core.img_service import ocr_client as ocr


class OcrTests(unittest.TestCase):
    def setUp(self):
        self.flags = patch.multiple(ocr.config, OCR_PROVIDER='pp_structure', OCR_API_KEY='',
                                   OCR_API_KEY_HEADER='Authorization', OCR_API_URL='https://ocr.example/recognize')
        self.flags.start()
        self.addCleanup(self.flags.stop)
        self.files = {'file': ('test.png', b'image', 'image/png')}
        self.payload = {
            'width': 1000, 'height': 800, 'page_index': 0,
            'parsing_res_list': [
                {'block_label': 'text', 'block_content': '识别正文', 'block_bbox': [10, 20, 200, 50]},
                {'block_label': 'table', 'block_content': '<table><tr><td>数据</td></tr></table>', 'block_bbox': [10, 60, 300, 200]}],
            'layout_det_res': {'boxes': [{'label': 'image', 'coordinate': [500, 30, 800, 300], 'score': 0.99}]},
        }

    def response(self):
        response = Mock(status_code=200)
        response.json.return_value = {'success': True, 'result': self.payload}
        return response

    def test_local_keeps_wire_format_and_all_structure(self):
        with patch.object(ocr.requests, 'post', return_value=self.response()) as post:
            result = ocr._post_ocr_request(self.files)
        self.assertIs(result, self.payload)
        self.assertEqual(post.call_args.args[0], 'https://ocr.example/recognize')
        self.assertEqual(post.call_args.kwargs['files'], self.files)
        self.assertEqual(post.call_args.kwargs['headers'], {})
        self.assertFalse(post.call_args.kwargs['allow_redirects'])
        items = ocr._parse_structured_blocks(result, set())
        self.assertEqual(items[0]['metadata']['bbox'], [10, 20, 200, 50])
        self.assertEqual(items[1]['content_type'], 'table')
        self.assertEqual(items[1]['text'], self.payload['parsing_res_list'][1]['block_content'])
        with patch.object(ocr.config, 'PDF_FIGURE_LABELS', 'image'):
            self.assertEqual(ocr._parse_figure_regions(result)[0]['bbox'], [500., 30., 800., 300.])

    def test_api_key_headers(self):
        for header, expected in [('Authorization', 'Bearer ocr-private'), ('X-API-Key', 'ocr-private'), ('api-key', 'ocr-private')]:
            with patch.multiple(ocr.config, OCR_API_KEY='ocr-private', OCR_API_KEY_HEADER=header), \
                    patch.object(ocr.requests, 'post', return_value=self.response()) as post:
                result = ocr._post_ocr_request(self.files)
            self.assertEqual(post.call_args.kwargs['headers'], {header: expected})
            self.assertEqual(result['width'], 1000)

    def test_auth_failure_not_retried_and_no_key_echo(self):
        response = Mock(status_code=401, text='ocr-private')
        response.raise_for_status.side_effect = requests.HTTPError('HTTP 401', response=response)
        with patch.object(ocr.requests, 'post', return_value=response):
            with self.assertRaises(requests.HTTPError) as error:
                ocr._post_ocr_request(self.files)
        self.assertFalse(ocr._should_retry_ocr(error.exception))
        self.assertNotIn('ocr-private', str(error.exception))

    def test_incompatible_result_rejected(self):
        for payload in ([], {'success': False, 'error': 'ocr-private'}, {'success': True, 'result': ['not-structure']}):
            response = Mock(status_code=200)
            response.json.return_value = payload
            with patch.object(ocr.requests, 'post', return_value=response):
                with self.assertRaises(ocr.OcrResponseError) as error:
                    ocr._post_ocr_request(self.files)
            self.assertNotIn('ocr-private', str(error.exception))

    def test_redirect_does_not_forward_key(self):
        response = Mock(status_code=302)
        with patch.object(ocr.requests, 'post', return_value=response) as post:
            with self.assertRaises(ocr.OcrResponseError):
                ocr._post_ocr_request(self.files)
        self.assertFalse(post.call_args.kwargs['allow_redirects'])


if __name__ == '__main__':
    unittest.main()

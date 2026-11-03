import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / 'services/embed-service'), str(ROOT / 'packages/ingest_contracts/src')]
import httpx
from app.domain import EmbeddingBackendError
from app.domain.backends import OpenAIHttpBackend, build_backend
from app.settings import EmbedSettings


class OpenAITests(unittest.TestCase):
    def backend(self, handler, key='unit-secret'):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(client.close)
        return OpenAIHttpBackend(base_url='https://provider.example/v1', api_key=key, client=client)

    def test_auth_order_and_request(self):
        def handler(request):
            self.assertEqual(request.url.path, '/v1/embeddings')
            self.assertEqual(request.headers['Authorization'], 'Bearer unit-secret')
            self.assertEqual(json.loads(request.content)['input'], ['first', 'second'])
            return httpx.Response(200, json={'data': [{'index': 1, 'embedding': [2.] * 1024}, {'index': 0, 'embedding': [1.] * 1024}]})
        backend = self.backend(handler)
        vectors = backend.embed(['first', 'second'])
        self.assertEqual([row[0] for row in vectors], [1., 2.])
        self.assertNotIn('unit-secret', json.dumps(backend.describe()))

    def test_local_no_auth(self):
        def handler(request):
            self.assertNotIn('Authorization', request.headers)
            return httpx.Response(200, json={'data': [{'index': 0, 'embedding': [0.] * 1024}]})
        self.assertEqual(len(self.backend(handler, key='').embed(['x'])[0]), 1024)

    def test_auth_failure_no_response_or_key_leak(self):
        backend = self.backend(lambda request: httpx.Response(401, text='unit-secret'))
        with self.assertRaises(EmbeddingBackendError) as raised:
            backend.embed(['x'])
        self.assertIn('401', str(raised.exception))
        self.assertNotIn('unit-secret', str(raised.exception))

    def test_malformed_vectors_rejected(self):
        for rows in ([{'index': 0, 'embedding': [0.]}], [{'index': 1, 'embedding': [0.] * 1024}], []):
            backend = self.backend(lambda request: httpx.Response(200, json={'data': rows}))
            with self.assertRaises(EmbeddingBackendError):
                backend.embed(['x'])

    def test_factory_and_secret_repr(self):
        settings = EmbedSettings.from_env({'INGEST_EMBED_BACKEND': 'openai', 'INGEST_EMBED_API_URL': 'https://provider.example/v1', 'INGEST_EMBED_API_KEY': 'unit-secret'})
        self.assertNotIn('unit-secret', str(settings))
        self.assertEqual(build_backend(settings).name, 'openai')


if __name__ == '__main__':
    unittest.main()

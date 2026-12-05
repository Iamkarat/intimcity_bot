import json
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from config import load_settings
from services.gpt_analysis import GPTAnalyzer, RESPONSE_SCHEMA, SYSTEM_PROMPT


class ModelSelectionTests(unittest.IsolatedAsyncioTestCase):
    def test_default_and_explicit_override(self):
        for raw, expected in [(None, 'gpt-4.1'), ('', 'gpt-4.1'),
                              ('gpt-5-mini', 'gpt-5-mini')]:
            with self.subTest(raw=raw), patch.dict(os.environ, {}, clear=True):
                if raw is not None:
                    os.environ['OPENAI_MODEL'] = raw
                with patch('config.load_dotenv'):
                    self.assertEqual(load_settings(Path('/unused')).openai_model, expected)

    async def test_request_preserves_prompt_schema_and_input(self):
        for model in [None, '', 'gpt-5-mini']:
            with self.subTest(model=model):
                analyzer = GPTAnalyzer('test-key') if model is None else GPTAnalyzer('test-key', model)
                response = Mock(status=200)
                response.json = AsyncMock(return_value={
                    'choices': [{'message': {'content': json.dumps({'serious_gemor': False})}}]
                })
                context = Mock()
                context.__aenter__ = AsyncMock(return_value=response)
                context.__aexit__ = AsyncMock(return_value=False)
                session = Mock()
                session.post.return_value = context
                with patch.object(analyzer, '_session_for', AsyncMock(return_value=session)):
                    result = await analyzer._request('synthetic report', 'synthetic extra data')
                payload = session.post.call_args.kwargs['json']
                self.assertEqual(payload['model'], model or 'gpt-4.1')
                self.assertEqual(payload['messages'][0], {'role': 'system', 'content': SYSTEM_PROMPT})
                self.assertIn('synthetic report', payload['messages'][1]['content'])
                self.assertIn('synthetic extra data', payload['messages'][1]['content'])
                self.assertEqual(payload['response_format']['json_schema'], RESPONSE_SCHEMA)
                self.assertEqual(result, {'serious_gemor': False})

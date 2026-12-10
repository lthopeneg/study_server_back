import unittest
from types import SimpleNamespace
from unittest.mock import patch

from google.genai import types

from services.news_llm import GEMINI_MODEL, OPENAI_MODEL, call_news_llm


def gemini_response(text):
    return SimpleNamespace(text=text)


def openai_response(text):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))]
    )


class NewsLlmTests(unittest.TestCase):
    def setUp(self):
        self.gemini_context = patch('services.news_llm.genai.Client')
        self.gemini_client = self.gemini_context.start()
        self.addCleanup(self.gemini_context.stop)
        self.gemini_client.return_value.__enter__.return_value = (
            self.gemini_client.return_value
        )

    @patch('services.news_llm.OpenAI')
    def test_uses_gemini_first(self, openai_client):
        self.gemini_client.return_value.models.generate_content.return_value = (
            gemini_response(' Gemini 결과 ')
        )

        with patch.dict('os.environ', {'GEMINI_API_KEY': 'gemini'}, clear=True):
            result = call_news_llm('prompt')

        self.assertEqual(result, 'Gemini 결과')
        gemini_call = self.gemini_client.return_value.models.generate_content.call_args
        self.assertEqual(gemini_call.kwargs['model'], GEMINI_MODEL)
        self.assertEqual(gemini_call.kwargs['model'], 'gemini-4-hydrogen')
        self.assertEqual(
            gemini_call.kwargs['config'].thinking_config.thinking_level,
            types.ThinkingLevel.LOW,
        )
        openai_client.assert_not_called()
        self.gemini_client.return_value.__exit__.assert_called_once()

    @patch('services.news_llm.OpenAI')
    def test_falls_back_to_openai_and_preserves_json_mode(self, openai_client):
        self.gemini_client.return_value.models.generate_content.side_effect = RuntimeError(
            'unavailable'
        )
        openai_client.return_value.chat.completions.create.return_value = (
            openai_response('{"selected": true}')
        )

        with patch.dict(
            'os.environ',
            {'GEMINI_API_KEY': 'gemini', 'OPENAI_API_KEY': 'openai'},
            clear=True,
        ):
            result = call_news_llm('prompt', is_json=True)

        self.assertEqual(result, '{"selected": true}')
        gemini_config = (
            self.gemini_client.return_value.models.generate_content.call_args.kwargs['config']
        )
        self.assertEqual(gemini_config.response_mime_type, 'application/json')
        openai_call = openai_client.return_value.chat.completions.create.call_args
        self.assertEqual(openai_call.kwargs['model'], OPENAI_MODEL)
        self.assertEqual(openai_call.kwargs['model'], 'gpt-6-luna')
        self.assertEqual(openai_call.kwargs['reasoning_effort'], 'low')
        self.assertEqual(
            openai_call.kwargs['response_format'], {'type': 'json_object'}
        )
        self.gemini_client.return_value.__exit__.assert_called_once()

    @patch('services.news_llm.OpenAI')
    def test_uses_openai_when_only_openai_key_exists(self, openai_client):
        openai_client.return_value.chat.completions.create.return_value = (
            openai_response('OpenAI 결과')
        )

        with patch.dict('os.environ', {'OPENAI_API_KEY': 'openai'}, clear=True):
            result = call_news_llm('prompt')

        self.assertEqual(result, 'OpenAI 결과')
        openai_call = openai_client.return_value.chat.completions.create.call_args
        self.assertEqual(openai_call.kwargs['model'], 'gpt-6-luna')
        self.assertEqual(openai_call.kwargs['reasoning_effort'], 'low')
        self.assertNotIn('response_format', openai_call.kwargs)
        self.gemini_client.assert_not_called()

    @patch('services.news_llm.OpenAI')
    def test_allows_model_override_via_env(self, openai_client):
        self.gemini_client.return_value.models.generate_content.side_effect = RuntimeError(
            'unavailable'
        )
        openai_client.return_value.chat.completions.create.return_value = (
            openai_response('백업 결과')
        )

        with patch.dict(
            'os.environ',
            {
                'GEMINI_API_KEY': 'gemini',
                'OPENAI_API_KEY': 'openai',
                'NEWS_GEMINI_MODEL': 'gemini-3.8-flash',
                'NEWS_OPENAI_MODEL': 'gpt-5.6-luna',
            },
            clear=True,
        ):
            result = call_news_llm('prompt')

        self.assertEqual(result, '백업 결과')
        self.assertEqual(
            self.gemini_client.return_value.models.generate_content.call_args.kwargs['model'],
            'gemini-3.8-flash',
        )
        self.assertEqual(
            openai_client.return_value.chat.completions.create.call_args.kwargs['model'],
            'gpt-5.6-luna',
        )

    def test_rejects_missing_api_keys(self):
        with patch.dict('os.environ', {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, 'API 키'):
                call_news_llm('prompt')

    @patch('services.news_llm.OpenAI')
    def test_reports_failure_when_both_providers_fail(self, openai_client):
        self.gemini_client.return_value.models.generate_content.side_effect = RuntimeError(
            'gemini failure'
        )
        openai_client.return_value.chat.completions.create.side_effect = RuntimeError(
            'openai failure'
        )

        with patch.dict(
            'os.environ',
            {'GEMINI_API_KEY': 'gemini', 'OPENAI_API_KEY': 'openai'},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, 'AI 뉴스 생성에 실패'):
                call_news_llm('prompt')

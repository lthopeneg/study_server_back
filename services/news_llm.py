"""자동·수동 AI 뉴스 생성에서 공유하는 LLM 호출 정책입니다."""

import os

from google import genai
from google.genai import types
from openai import OpenAI


GEMINI_MODEL = 'gemini-4-hydrogen'
GEMINI_THINKING_LEVEL = 'LOW'
OPENAI_MODEL = 'gpt-6-luna'
OPENAI_REASONING_EFFORT = 'low'
AI_REQUEST_TIMEOUT_SECONDS = 20


def call_news_llm(prompt, *, is_json=False, log=None):
    """Gemini를 우선 호출하고 실패하면 OpenAI로 전환합니다."""
    gemini_key = os.getenv('GEMINI_API_KEY')
    openai_key = os.getenv('OPENAI_API_KEY')
    if not gemini_key and not openai_key:
        raise RuntimeError('AI 뉴스 생성 API 키가 설정되어 있지 않습니다.')

    gemini_model = (os.getenv('NEWS_GEMINI_MODEL') or GEMINI_MODEL).strip()
    openai_model = (os.getenv('NEWS_OPENAI_MODEL') or OPENAI_MODEL).strip()

    if gemini_key:
        try:
            if log:
                log(f'   [안내] Gemini({gemini_model}) API 호출 시도 중...')
            config_kwargs = {
                'thinking_config': types.ThinkingConfig(
                    thinking_level=GEMINI_THINKING_LEVEL
                )
            }
            if is_json:
                config_kwargs['response_mime_type'] = 'application/json'
            request_options = {
                'model': gemini_model,
                'contents': prompt,
                'config': types.GenerateContentConfig(**config_kwargs),
            }
            with genai.Client(
                api_key=gemini_key,
                http_options={'timeout': AI_REQUEST_TIMEOUT_SECONDS * 1_000},
            ) as client:
                response = client.models.generate_content(**request_options)
            if response.text and response.text.strip():
                return response.text.strip()
            raise RuntimeError('Gemini가 빈 응답을 반환했습니다.')
        except Exception as error:
            if log:
                log(f'   ⚠️ Gemini 호출 실패: {error}')
            if not openai_key:
                raise RuntimeError('AI 뉴스 생성에 실패했습니다.') from error

    if log:
        log(f'   -> OpenAI({openai_model})로 백업 호출 시도 중...')
    try:
        completion_kwargs = {
            'model': openai_model,
            'messages': [{'role': 'user', 'content': prompt}],
            'reasoning_effort': OPENAI_REASONING_EFFORT,
        }
        if is_json:
            completion_kwargs['response_format'] = {'type': 'json_object'}
        response = OpenAI(
            api_key=openai_key,
            timeout=AI_REQUEST_TIMEOUT_SECONDS,
            max_retries=0,
        ).chat.completions.create(**completion_kwargs)
        content = response.choices[0].message.content
        if not content or not content.strip():
            raise RuntimeError('AI가 기사 응답을 생성하지 않았습니다.')
        return content.strip()
    except Exception as error:
        if log:
            log(f'   ❌ OpenAI 호출 실패: {error}')
        raise RuntimeError('AI 뉴스 생성에 실패했습니다.') from error

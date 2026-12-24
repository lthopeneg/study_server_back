import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from services.practice_ai import (
    DEFAULT_PRACTICE_AI_MODEL,
    GENERATION_TIMEOUT_SECONDS,
    REVIEW_TIMEOUT_SECONDS,
    SCENARIO_TIMEOUT_SECONDS,
    _create_response,
    collect_research_context,
    collect_research_context_with_metadata,
    generate_problem_draft,
    generate_scenario_draft,
    repair_problem_draft,
    resolve_practice_ai_model,
    resolve_practice_reasoning_effort,
    review_problem_draft,
)
from services.generation_cancel import GenerationCancelled


class PracticeAiTests(unittest.TestCase):
    def test_closes_stream_when_generation_is_cancelled(self):
        cancel_event = MagicMock()
        cancel_event.is_set.side_effect = [False, True]
        stream = MagicMock()
        stream.__iter__.return_value = iter([SimpleNamespace(type='response.output_text.delta')])
        stream_manager = MagicMock()
        stream_manager.__enter__.return_value = stream
        client = MagicMock()
        client.responses.stream.return_value = stream_manager

        with self.assertRaises(GenerationCancelled):
            _create_response(client, cancel_event, model='test-model', input='prompt')

        stream_manager.__exit__.assert_called_once()
        stream.get_final_response.assert_not_called()

    @patch('services.practice_ai.collect_research_context', return_value='연구노트 내용')
    @patch('services.practice_ai.OpenAI')
    def test_expands_short_scenario_and_generates_extra_request(self, openai_class, _collect_context):
        client = MagicMock()
        client.responses.create.return_value = SimpleNamespace(output_text=json.dumps({
            'scenario': '쇼핑몰 상품 이미지 처리 API가 외부 판매자의 데이터를 수신합니다.',
            'extra_request': '두 유형의 파일 구조와 데이터 흐름을 일관되게 구성합니다.',
        }))
        openai_class.return_value = client

        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}, clear=False):
            os.environ.pop('PRACTICE_AI_MODEL', None)
            os.environ.pop('PRACTICE_AI_REASONING_EFFORT', None)
            result = generate_scenario_draft(
                language='C#', major_topic='입력데이터 검증 및 표현',
                minor_topic='메모리 버퍼 오버플로우', difficulty='beginner',
                minimum_files=3, target_blank_count=3, scenario_seed='쇼핑몰 API',
                extra_request_seed='', reference_scope='latest', model='gpt-5.6-luna',
            )

        self.assertIn('쇼핑몰', result['scenario'])
        self.assertTrue(result['extra_request'])
        self.assertEqual(openai_class.call_args.kwargs['timeout'], SCENARIO_TIMEOUT_SECONDS)
        request = client.responses.create.call_args.kwargs
        self.assertEqual(request['model'], DEFAULT_PRACTICE_AI_MODEL)
        self.assertEqual(request['reasoning'], {'effort': 'low'})
        self.assertIn('쇼핑몰 API', request['input'])
        self.assertEqual(request['max_output_tokens'], 2_500)

    @patch('services.practice_ai.collect_research_context', return_value='연구노트 내용')
    @patch('services.practice_ai.OpenAI')
    def test_replaces_exact_blank_count_with_server_target_policy(self, openai_class, _collect_context):
        client = MagicMock()
        client.responses.create.return_value = SimpleNamespace(output_text=json.dumps({
            'scenario': '배송 조회 API가 외부 운송장 식별자를 처리합니다.',
            'extra_request': (
                '두 유형의 흐름을 일관되게 구성합니다. '
                '2유형은 보안상 의미 있는 빈칸을 정확히 3개 설정합니다. '
                '한글 주석으로 업무 흐름을 설명합니다.'
            ),
        }))
        openai_class.return_value = client

        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}):
            result = generate_scenario_draft(
                language='Python', major_topic='입력데이터 검증 및 표현',
                minor_topic='메모리 버퍼 오버플로우', difficulty='beginner',
                minimum_files=3, target_blank_count=3, scenario_seed='',
                extra_request_seed='', reference_scope='latest', model='gpt-5.6-luna',
            )

        self.assertNotIn('정확히 3개', result['extra_request'])
        self.assertIn('빈칸 3개 이상을 목표', result['extra_request'])
        self.assertIn('자연스럽게 만들 수 없다면 더 적게', result['extra_request'])
        self.assertIn('한글 주석', result['extra_request'])

    @patch('services.practice_ai.collect_research_context', return_value='연구노트 내용')
    @patch('services.practice_ai.secrets.choice', return_value='보안 관제 센터의 이벤트 수집 및 분석 업무')
    @patch('services.practice_ai.OpenAI')
    def test_assigns_non_commerce_domain_when_scenario_is_empty(
        self, openai_class, choice, _collect_context,
    ):
        client = MagicMock()
        client.responses.create.return_value = SimpleNamespace(output_text=json.dumps({
            'scenario': '보안 관제 센터가 외부 장비의 이벤트 데이터를 수신합니다.',
            'extra_request': '두 유형의 데이터 흐름을 일관되게 구성합니다.',
        }))
        openai_class.return_value = client

        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}):
            result = generate_scenario_draft(
                language='Python', major_topic='입력데이터 검증 및 표현',
                minor_topic='메모리 버퍼 오버플로우', difficulty='beginner',
                minimum_files=3, target_blank_count=3, scenario_seed='',
                extra_request_seed='', reference_scope='latest', model='gpt-5.6-luna',
            )

        self.assertIn('보안 관제', result['scenario'])
        choice.assert_called_once()
        request = client.responses.create.call_args.kwargs['input']
        self.assertIn('서버가 지정한 업무 분야: 보안 관제 센터', request)
        self.assertIn('온라인 쇼핑몰, 상품 등록, 상품 이미지, 주문 또는 배송 업무로 바꾸지 않습니다.', request)

    @patch('services.practice_ai.OpenAI')
    def test_reviews_generated_problem_quality(self, openai_class):
        client = MagicMock()
        client.responses.create.return_value = SimpleNamespace(output_text=json.dumps({
            'score': 88,
            'blocking_issues': [],
            'warnings': ['빈칸 하나가 다소 쉽습니다.'],
            'summary': '보안 흐름은 올바릅니다.',
        }))
        openai_class.return_value = client

        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}):
            result = review_problem_draft(
                {'variants': []},
                language='Python', major_topic='입력데이터 검증 및 표현',
                minor_topic='메모리 버퍼 오버플로우', difficulty='beginner',
                model='gpt-5.6-luna',
            )

        self.assertEqual(result['score'], 88)
        self.assertEqual(result['blocking_issues'], [])
        self.assertIn('빈칸', result['warnings'][0])
        self.assertEqual(openai_class.call_args.kwargs['timeout'], REVIEW_TIMEOUT_SECONDS)
        request = client.responses.create.call_args.kwargs
        self.assertEqual(request['model'], DEFAULT_PRACTICE_AI_MODEL)
        self.assertEqual(request['reasoning'], {'effort': 'low'})
        prompt = request['input']
        self.assertIn('Sink에 도달하지 않으면 관련 없는 정답', prompt)
        self.assertIn('가장 핵심적인 함수·메서드·조건 요소', prompt)
        self.assertIn('정답이 주변에 보인다는 이유만으로 blocking_issues', prompt)

    @patch('services.practice_ai.OpenAI')
    def test_repairs_invalid_generated_problem_with_validation_error(self, openai_class):
        client = MagicMock()
        client.responses.create.return_value = SimpleNamespace(output_text=json.dumps({
            'variants': [{'problem_type': 'secure_blank'}],
        }))
        openai_class.return_value = client

        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}):
            result = repair_problem_draft(
                {'variants': []},
                '원본 데이터 길이 검사가 누락되었습니다.',
                language='Python',
                runtime_platform=None,
                project_type=None,
                major_topic='입력데이터 검증 및 표현',
                minor_topic='메모리 버퍼 오버플로우',
                difficulty='beginner',
                minimum_files=3,
                target_blank_count=3,
                scenario='',
                extra_request='',
                reference_scope='latest',
                model='gpt-5.6-luna',
            )

        self.assertEqual(result['variants'][0]['problem_type'], 'secure_blank')
        self.assertEqual(openai_class.call_args.kwargs['timeout'], GENERATION_TIMEOUT_SECONDS)
        request = client.responses.create.call_args.kwargs
        self.assertEqual(request['model'], DEFAULT_PRACTICE_AI_MODEL)
        self.assertEqual(request['reasoning'], {'effort': 'low'})
        prompt = request['input']
        self.assertIn('원본 데이터 길이 검사가 누락', prompt)
        self.assertIn('기존 JSON', prompt)
        self.assertIn('영문 단일 식별자 하나만', prompt)
        self.assertIn('문자열 리터럴은 정답으로 사용하지 않습니다', prompt)

    @patch('services.practice_ai.collect_research_context', return_value='연구노트 내용')
    @patch('services.practice_ai.OpenAI')
    def test_uses_fixed_default_model_and_reasoning_with_responses_api(self, openai_class, _collect_context):
        client = MagicMock()
        client.responses.create.return_value = SimpleNamespace(
            output_text=json.dumps({'variants': []}),
        )
        openai_class.return_value = client

        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}):
            os.environ.pop('PRACTICE_AI_MODEL', None)
            os.environ.pop('PRACTICE_AI_REASONING_EFFORT', None)
            result = generate_problem_draft(
                language='Python',
                runtime_platform=None,
                project_type=None,
                major_topic='입력데이터 검증 및 표현',
                minor_topic='SQL 삽입',
                difficulty='beginner',
                minimum_files=3,
                target_blank_count=3,
                scenario='',
                extra_request='',
                reference_scope='latest',
                model='gpt-5.6-luna',
            )

        self.assertEqual(result, {'variants': []})
        self.assertEqual(openai_class.call_args.kwargs['timeout'], GENERATION_TIMEOUT_SECONDS)
        request = client.responses.create.call_args.kwargs
        self.assertEqual(request['model'], 'gpt-6.1-terra')
        self.assertEqual(request['reasoning'], {'effort': 'low'})
        self.assertEqual(request['text'], {'format': {'type': 'json_object'}})
        self.assertIn('Sink까지 전달되는 값의 유입 라인만', request['input'])
        self.assertIn('answers 배열의 첫 번째 빈칸', request['input'])
        self.assertIn('가장 핵심적인 함수·메서드·조건 요소', request['input'])
        self.assertIn('점, 공백, 따옴표, 괄호 또는 연산자', request['input'])
        self.assertIn('고정 문자열이 필요하면 별도의 이름 있는 상수', request['input'])
        self.assertIn('문제 파일은 최대 5개', request['input'])
        self.assertIn('requirements.txt', request['input'])
        self.assertIn('lineselection, secureblank', request['input'])

    def test_resolves_model_and_reasoning_effort_from_environment(self):
        with patch.dict('os.environ', {'PRACTICE_AI_MODEL': 'gpt-6.1-custom', 'PRACTICE_AI_REASONING_EFFORT': 'medium'}):
            self.assertEqual(resolve_practice_ai_model(), 'gpt-6.1-custom')
            self.assertEqual(resolve_practice_reasoning_effort(), 'medium')

        with patch.dict('os.environ', {'PRACTICE_AI_MODEL': '   ', 'PRACTICE_AI_REASONING_EFFORT': 'invalid'}):
            self.assertEqual(resolve_practice_ai_model(), DEFAULT_PRACTICE_AI_MODEL)
            self.assertEqual(resolve_practice_reasoning_effort(), 'low')

    @patch('services.practice_ai.collect_research_context', return_value='연구노트 내용')
    @patch('services.practice_ai.OpenAI')
    def test_adds_csharp_runtime_conditions_to_prompt(self, openai_class, _collect_context):
        client = MagicMock()
        client.responses.create.return_value = SimpleNamespace(output_text=json.dumps({'variants': []}))
        openai_class.return_value = client

        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}):
            generate_problem_draft(
                language='C#',
                runtime_platform='dotnet_framework',
                project_type='aspnet_mvc5',
                major_topic='입력데이터 검증 및 표현',
                minor_topic='SQL 삽입',
                difficulty='beginner',
                minimum_files=3,
                target_blank_count=4,
                scenario='',
                extra_request='',
                reference_scope='latest',
                model='gpt-5.6-luna',
            )

        prompt = client.responses.create.call_args.kwargs['input']
        self.assertIn('실행 환경: .NET Framework', prompt)
        self.assertIn('프로젝트 유형: ASP.NET MVC 5', prompt)
        self.assertIn('의미 있는 빈칸을 4개 이상 만드는 것을 목표', prompt)
        self.assertIn('각각 최소 1개', prompt)

    @patch('services.practice_ai.collect_research_context', return_value='연구노트 내용')
    @patch('services.practice_ai.OpenAI')
    def test_requests_transformed_korean_scenario_comments(self, openai_class, _collect_context):
        client = MagicMock()
        client.responses.create.return_value = SimpleNamespace(output_text=json.dumps({'variants': []}))
        openai_class.return_value = client

        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}):
            generate_problem_draft(
                language='Python',
                runtime_platform=None,
                project_type=None,
                major_topic='입력데이터 검증 및 표현',
                minor_topic='SQL 삽입',
                difficulty='beginner',
                minimum_files=3,
                target_blank_count=3,
                scenario='직원 검색 시스템에서 부서명으로 검색한다.',
                extra_request='',
                reference_scope='latest',
                model='gpt-5.6-luna',
            )

        prompt = client.responses.create.call_args.kwargs['input']
        self.assertIn('원문을 그대로 복사하지 말고', prompt)
        self.assertIn('자연스럽게 재구성한 한글 주석', prompt)
        self.assertIn('line_selection과 secure_blank 양쪽 코드', prompt)
        self.assertIn('정답 라인·빈칸 정답을 직접 알려주거나', prompt)

    @patch('services.practice_ai.collect_research_context', return_value='연구노트 내용')
    @patch('services.practice_ai.OpenAI')
    def test_requests_framework_project_type_auto_selection(self, openai_class, _collect_context):
        client = MagicMock()
        client.responses.create.return_value = SimpleNamespace(output_text=json.dumps({
            'project_type': 'aspnet_web_api2',
            'variants': [],
        }))
        openai_class.return_value = client

        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}):
            result = generate_problem_draft(
                language='C#',
                runtime_platform='dotnet_framework',
                project_type='auto',
                major_topic='입력데이터 검증 및 표현',
                minor_topic='메모리 버퍼 오버플로우',
                difficulty='beginner',
                minimum_files=3,
                target_blank_count=3,
                scenario='외부 장비가 JSON으로 패킷을 전송한다.',
                extra_request='',
                reference_scope='latest',
                model='gpt-5.6-luna',
            )

        self.assertEqual(result['project_type'], 'aspnet_web_api2')
        prompt = client.responses.create.call_args.kwargs['input']
        self.assertIn('시나리오 기반 자동 선택', prompt)
        self.assertIn('ASP.NET Web API 2(aspnet_web_api2)', prompt)
        self.assertIn('최상위 project_type', prompt)

    def test_collect_research_context_prioritizes_primary_guide_and_latest_weekly_notes(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as tmpdir:
            root = Path(tmpdir)
            (root / 'Prompts').mkdir()
            (root / 'Notes').mkdir()
            (root / 'Experiments' / 'week10').mkdir(parents=True)

            (root / 'Prompts' / '03_SECOLAB_문제_출제_검수_통합_가이드.md').write_text('통합 가이드 내용', encoding='utf-8')
            (root / 'Prompts' / '01_파이썬_SECOLAB_문제_출제_가이드_01.txt').write_text('구형 가이드 1', encoding='utf-8')
            (root / 'Prompts' / '01_파이썬_SECOLAB_문제_출제_가이드_02.txt').write_text('구형 가이드 2', encoding='utf-8')
            (root / 'Prompts' / 'v02_generator_vulnerable_code.txt').write_text('구형 v02-1', encoding='utf-8')
            (root / 'Prompts' / 'v02_generator_secure_blank.txt').write_text('구형 v02-2', encoding='utf-8')

            for num in range(28, 33):
                note_path = root / 'Notes' / f'{num}_연구노트.txt'
                note_path.write_text(f'# {num}주차 범용 품질 기준', encoding='utf-8')
                # 최신 번호가 더 오래된 mtime을 가져도 번호순으로 선택되는지 검증
                os.utime(note_path, (1_700_000_000 - num * 100, 1_700_000_000 - num * 100))

            (root / 'Experiments' / 'week10' / 'summary.md').write_text('솔트 해시 관련 실험 요약', encoding='utf-8')

            with patch.dict('os.environ', {'RESEARCH_NOTES_PATH': str(root)}):
                latest_ctx, referenced_notes = collect_research_context_with_metadata(
                    '보안기능', '솔트 없이 일방향 해시 함수 사용', 'latest',
                )
                all_ctx = collect_research_context('보안기능', '솔트 없이 일방향 해시 함수 사용', 'all')

            self.assertEqual(referenced_notes[0], 'Prompts/03_SECOLAB_문제_출제_검수_통합_가이드.md')
            self.assertIn('Notes/32_연구노트.txt', referenced_notes)
            self.assertIn('Experiments/week10/summary.md', referenced_notes)
            self.assertIn('### Prompts/03_SECOLAB_문제_출제_검수_통합_가이드.md', latest_ctx)
            self.assertNotIn('01_파이썬_SECOLAB_문제_출제_가이드_01.txt', latest_ctx)
            self.assertNotIn('v02_generator_vulnerable_code.txt', latest_ctx)
            self.assertIn('### Notes/32_연구노트.txt', latest_ctx)
            self.assertIn('### Notes/31_연구노트.txt', latest_ctx)
            self.assertIn('### Notes/30_연구노트.txt', latest_ctx)
            self.assertIn('### Notes/29_연구노트.txt', latest_ctx)
            self.assertLess(latest_ctx.index('### Notes/32_연구노트.txt'), latest_ctx.index('### Notes/31_연구노트.txt'))
            self.assertIn('### Experiments/week10/summary.md', latest_ctx)
            self.assertIn('### Notes/28_연구노트.txt', all_ctx)


if __name__ == '__main__':
    unittest.main()

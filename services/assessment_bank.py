import hashlib
import json
import re
from pathlib import Path

from extensions import db
from models import AssessmentExam, AssessmentQuestion

DEFAULT_BANK_DIR = Path(__file__).resolve().parent.parent / 'data' / 'assessments'
VALID_QUESTION_TYPES = {'multiple-choice', 'subjective'}
VALID_ORIGIN_TYPES = {'past-based', 'variant'}
_WHITESPACE_RE = re.compile(r'\s+')


def normalize_answer(value):
    if value is None:
        return ''
    return _WHITESPACE_RE.sub(' ', str(value).strip()).lower()


def is_answer_correct(question_type, accepted_answers, user_answer):
    normalized_user = normalize_answer(user_answer)
    if not normalized_user:
        return False
    if question_type == 'multiple-choice':
        return any(normalize_answer(item) == normalized_user for item in accepted_answers)
    compact_user = normalized_user.replace(' ', '')
    for accepted in accepted_answers:
        normalized_accepted = normalize_answer(accepted)
        if normalized_accepted == normalized_user or normalized_accepted.replace(' ', '') == compact_user:
            return True
    return False


def _question_content_hash(payload):
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _validate_question_payload(exam_slug, item):
    source_key = str(item.get('source_key') or '').strip()
    if not source_key:
        raise ValueError(f'{exam_slug}: source_key is required')
    question_type = str(item.get('question_type') or '').strip()
    if question_type not in VALID_QUESTION_TYPES:
        raise ValueError(f'{source_key}: unsupported question_type {question_type!r}')
    origin_type = str(item.get('origin_type') or 'past-based').strip()
    if origin_type not in VALID_ORIGIN_TYPES:
        raise ValueError(f'{source_key}: unsupported origin_type {origin_type!r}')

    options = item.get('options')
    if question_type == 'multiple-choice':
        if not isinstance(options, list) or len(options) < 2:
            raise ValueError(f'{source_key}: multiple-choice requires at least 2 options')
        option_keys = {str(opt.get('key', '')).strip() for opt in options if isinstance(opt, dict)}
        if '' in option_keys or len(option_keys) != len(options):
            raise ValueError(f'{source_key}: invalid option keys')
    else:
        options = None

    accepted_answers = item.get('accepted_answers')
    if not isinstance(accepted_answers, list) or not accepted_answers:
        raise ValueError(f'{source_key}: accepted_answers must be a non-empty list')
    cleaned_answers = [str(ans).strip() for ans in accepted_answers if str(ans).strip()]
    if not cleaned_answers:
        raise ValueError(f'{source_key}: accepted_answers cannot be blank')

    if question_type == 'multiple-choice':
        option_keys = {str(opt['key']).strip() for opt in options}
        if not all(ans in option_keys for ans in cleaned_answers):
            raise ValueError(f'{source_key}: accepted_answers must match option keys')

    return {
        'source_key': source_key,
        'round_no': int(item.get('round_no', 1)),
        'round_label': str(item.get('round_label') or f"{int(item.get('round_no', 1))}회차").strip(),
        'question_no': int(item.get('question_no', 1)),
        'question_type': question_type,
        'origin_type': origin_type,
        'category': str(item.get('category') or '').strip(),
        'points': int(item.get('points', 10)),
        'title': str(item.get('title') or '').strip(),
        'prompt': str(item.get('prompt') or '').strip(),
        'code_language': str(item['code_language']).strip() if item.get('code_language') else None,
        'code_snippet': str(item['code_snippet']) if item.get('code_snippet') else None,
        'options': options,
        'placeholder': str(item['placeholder']).strip() if item.get('placeholder') else None,
        'accepted_answers': cleaned_answers,
        'answer_label': str(item.get('answer_label') or cleaned_answers[0]).strip(),
        'explanation': str(item.get('explanation') or '').strip(),
    }


def sync_assessment_question_bank(bank_dir=None):
    """Load JSON question bank files and upsert exams/questions idempotently."""
    target_dir = Path(bank_dir) if bank_dir else DEFAULT_BANK_DIR
    summary = {'exams_upserted': 0, 'questions_created': 0, 'questions_updated': 0, 'questions_unchanged': 0}
    if not target_dir.exists():
        return summary

    json_files = sorted(target_dir.glob('*.json'))
    for path in json_files:
        raw = json.loads(path.read_text(encoding='utf-8'))
        slug = str(raw.get('slug') or '').strip()
        if not slug:
            raise ValueError(f'{path.name}: exam slug is required')

        exam = AssessmentExam.query.filter_by(slug=slug).first()
        if exam is None:
            exam = AssessmentExam(
                slug=slug,
                code=str(raw.get('code') or '00').strip(),
                title=str(raw.get('title') or slug).strip(),
                subtitle=str(raw.get('subtitle') or '').strip() or None,
                description=str(raw.get('description') or '').strip() or None,
                display_order=int(raw.get('display_order', 0)),
                is_active=True,
            )
            db.session.add(exam)
            db.session.flush()
        else:
            exam.code = str(raw.get('code') or exam.code).strip()
            exam.title = str(raw.get('title') or exam.title).strip()
            exam.subtitle = str(raw.get('subtitle') or '').strip() or None
            exam.description = str(raw.get('description') or '').strip() or None
            exam.display_order = int(raw.get('display_order', exam.display_order))
            exam.is_active = True
        summary['exams_upserted'] += 1

        questions_raw = raw.get('questions') or []
        for q_raw in questions_raw:
            normalized = _validate_question_payload(slug, q_raw)
            content_hash = _question_content_hash(normalized)
            existing = AssessmentQuestion.query.filter_by(source_key=normalized['source_key']).first()

            if existing is None:
                question = AssessmentQuestion(
                    exam_id=exam.id,
                    source_key=normalized['source_key'],
                    content_hash=content_hash,
                    round_no=normalized['round_no'],
                    round_label=normalized['round_label'],
                    question_no=normalized['question_no'],
                    question_type=normalized['question_type'],
                    origin_type=normalized['origin_type'],
                    category=normalized['category'],
                    points=normalized['points'],
                    title=normalized['title'],
                    prompt=normalized['prompt'],
                    code_language=normalized['code_language'],
                    code_snippet=normalized['code_snippet'],
                    options_json=json.dumps(normalized['options'], ensure_ascii=False)
                    if normalized['options'] is not None
                    else None,
                    placeholder=normalized['placeholder'],
                    accepted_answers_json=json.dumps(normalized['accepted_answers'], ensure_ascii=False),
                    answer_label=normalized['answer_label'],
                    explanation=normalized['explanation'],
                    is_active=True,
                )
                db.session.add(question)
                summary['questions_created'] += 1
            elif existing.content_hash != content_hash or existing.exam_id != exam.id or not existing.is_active:
                existing.exam_id = exam.id
                existing.content_hash = content_hash
                existing.round_no = normalized['round_no']
                existing.round_label = normalized['round_label']
                existing.question_no = normalized['question_no']
                existing.question_type = normalized['question_type']
                existing.origin_type = normalized['origin_type']
                existing.category = normalized['category']
                existing.points = normalized['points']
                existing.title = normalized['title']
                existing.prompt = normalized['prompt']
                existing.code_language = normalized['code_language']
                existing.code_snippet = normalized['code_snippet']
                existing.options_json = (
                    json.dumps(normalized['options'], ensure_ascii=False)
                    if normalized['options'] is not None
                    else None
                )
                existing.placeholder = normalized['placeholder']
                existing.accepted_answers_json = json.dumps(
                    normalized['accepted_answers'], ensure_ascii=False
                )
                existing.answer_label = normalized['answer_label']
                existing.explanation = normalized['explanation']
                existing.is_active = True
                summary['questions_updated'] += 1
            else:
                summary['questions_unchanged'] += 1

    db.session.commit()
    return summary


def serialize_question_for_client(question):
    """Serialize a question without leaking accepted answers or explanation."""
    options = json.loads(question.options_json) if question.options_json else None
    code_snippet = (
        {'language': question.code_language or 'TEXT', 'code': question.code_snippet}
        if question.code_snippet
        else None
    )
    return {
        'id': question.id,
        'source_key': question.source_key,
        'round_no': question.round_no,
        'round_label': question.round_label,
        'question_no': question.question_no,
        'type': question.question_type,
        'origin_type': question.origin_type,
        'category': question.category,
        'points': question.points,
        'title': question.title,
        'prompt': question.prompt,
        'code_snippet': code_snippet,
        'options': options,
        'placeholder': question.placeholder,
    }


def grade_assessment_questions(questions, answers_map):
    earned_points = 0
    total_points = 0
    correct_count = 0
    results = {}

    for question in questions:
        total_points += question.points
        accepted_answers = json.loads(question.accepted_answers_json)
        user_answer = answers_map.get(str(question.id), '')
        if not isinstance(user_answer, str):
            user_answer = ''
        correct = is_answer_correct(question.question_type, accepted_answers, user_answer)
        if correct:
            earned_points += question.points
            correct_count += 1
        results[str(question.id)] = {
            'is_correct': correct,
            'correct_option_keys': accepted_answers if question.question_type == 'multiple-choice' else [],
            'answer_label': question.answer_label,
            'explanation': question.explanation,
        }

    return {
        'earned_points': earned_points,
        'total_points': total_points,
        'correct_count': correct_count,
        'total_count': len(questions),
        'results': results,
    }

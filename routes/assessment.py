import random
from datetime import timezone

from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required

from extensions import db
from models import AssessmentAttempt, AssessmentExam, AssessmentQuestion, User
from services.assessment_bank import (
    VALID_QUESTION_TYPES,
    grade_assessment_questions,
    serialize_question_for_client,
)

assessment_bp = Blueprint('assessment', __name__, url_prefix='/api/admin/assessments')


def _admin_user():
    user = User.query.filter_by(login_id=get_jwt_identity()).first()
    return user if user and user.role == 'ADMIN' else None


def _serialize_attempt(attempt):
    return {
        'id': attempt.id,
        'exam_slug': attempt.exam_slug,
        'exam_title': attempt.exam_title,
        'mode': attempt.mode,
        'mode_label': attempt.mode_label,
        'earned_points': attempt.earned_points,
        'total_points': attempt.total_points,
        'correct_count': attempt.correct_count,
        'total_count': attempt.total_count,
        'submitted_at': (
            attempt.submitted_at.replace(tzinfo=timezone.utc).isoformat()
            if attempt.submitted_at
            else None
        ),
    }


@assessment_bp.get('/exams')
@jwt_required()
def list_assessment_exams():
    admin = _admin_user()
    if not admin:
        return jsonify({'status': 'error', 'message': '접근 권한이 없습니다.'}), 403

    exams = (
        AssessmentExam.query.filter_by(is_active=True)
        .order_by(AssessmentExam.display_order.asc(), AssessmentExam.id.asc())
        .all()
    )

    payload = []
    for exam in exams:
        questions = (
            AssessmentQuestion.query.filter_by(exam_id=exam.id, is_active=True)
            .order_by(AssessmentQuestion.round_no.asc(), AssessmentQuestion.question_no.asc(), AssessmentQuestion.id.asc())
            .all()
        )
        rounds_map = {}
        mc_count = 0
        subj_count = 0
        for q in questions:
            if q.question_type == 'multiple-choice':
                mc_count += 1
            else:
                subj_count += 1
            entry = rounds_map.get(q.round_no)
            if entry is None:
                rounds_map[q.round_no] = {
                    'round_no': q.round_no,
                    'round_label': q.round_label,
                    'question_count': 1,
                }
            else:
                entry['question_count'] += 1

        latest_attempt = (
            AssessmentAttempt.query.filter_by(user_id=admin.id, exam_slug=exam.slug)
            .order_by(AssessmentAttempt.submitted_at.desc(), AssessmentAttempt.id.desc())
            .first()
        )

        payload.append({
            'id': exam.id,
            'slug': exam.slug,
            'code': exam.code,
            'title': exam.title,
            'subtitle': exam.subtitle,
            'description': exam.description,
            'total_questions': len(questions),
            'multiple_choice_count': mc_count,
            'subjective_count': subj_count,
            'rounds': [rounds_map[key] for key in sorted(rounds_map.keys())],
            'latest_attempt': _serialize_attempt(latest_attempt) if latest_attempt else None,
        })

    return jsonify({'status': 'success', 'data': payload})


@assessment_bp.get('/exams/<string:slug>/session')
@jwt_required()
def get_assessment_session(slug):
    admin = _admin_user()
    if not admin:
        return jsonify({'status': 'error', 'message': '접근 권한이 없습니다.'}), 403

    exam = AssessmentExam.query.filter_by(slug=slug.strip()[:50], is_active=True).first()
    if not exam:
        return jsonify({'status': 'error', 'message': '시험을 찾을 수 없습니다.'}), 404

    mode = (request.args.get('mode') or 'round').strip().lower()
    if mode not in {'round', 'random'}:
        return jsonify({'status': 'error', 'message': '지원하지 않는 출제 방식입니다.'}), 400

    question_type = (request.args.get('question_type') or 'all').strip().lower()
    if question_type != 'all' and question_type not in VALID_QUESTION_TYPES:
        return jsonify({'status': 'error', 'message': '지원하지 않는 문항 유형 필터입니다.'}), 400

    base_query = AssessmentQuestion.query.filter_by(exam_id=exam.id, is_active=True)
    if question_type != 'all':
        base_query = base_query.filter_by(question_type=question_type)

    if mode == 'round':
        round_no = request.args.get('round_no', type=int)
        if round_no is None:
            first_q = base_query.order_by(AssessmentQuestion.round_no.asc()).first()
            round_no = first_q.round_no if first_q else 1
        if round_no < 1:
            return jsonify({'status': 'error', 'message': '회차 번호가 올바르지 않습니다.'}), 400

        questions = (
            base_query.filter_by(round_no=round_no)
            .order_by(AssessmentQuestion.question_no.asc(), AssessmentQuestion.id.asc())
            .all()
        )
        if not questions:
            return jsonify({'status': 'error', 'message': '해당 회차에 등록된 문항이 없습니다.'}), 404
        mode_label = questions[0].round_label
        total_available = len(questions)
    else:
        requested_count = request.args.get('count', 10, type=int)
        if requested_count is None or requested_count < 1 or requested_count > 100:
            return jsonify({'status': 'error', 'message': '랜덤 출제 문항 수는 1~100 사이여야 합니다.'}), 400
        pool = base_query.order_by(AssessmentQuestion.id.asc()).all()
        if not pool:
            return jsonify({'status': 'error', 'message': '조건에 맞는 출제 가능 문항이 없습니다.'}), 404
        total_available = len(pool)
        sample_size = min(requested_count, total_available)
        questions = random.sample(pool, sample_size)
        type_suffix = (
            ' · 객관식'
            if question_type == 'multiple-choice'
            else ' · 주관식'
            if question_type == 'subjective'
            else ''
        )
        mode_label = f'랜덤 {sample_size}문항{type_suffix}'

    return jsonify({
        'status': 'success',
        'data': {
            'exam': {
                'id': exam.id,
                'slug': exam.slug,
                'code': exam.code,
                'title': exam.title,
                'subtitle': exam.subtitle,
                'description': exam.description,
            },
            'mode': mode,
            'mode_label': mode_label,
            'total_available': total_available,
            'questions': [serialize_question_for_client(q) for q in questions],
        },
    })


@assessment_bp.post('/exams/<string:slug>/submit')
@jwt_required()
def submit_assessment(slug):
    admin = _admin_user()
    if not admin:
        return jsonify({'status': 'error', 'message': '접근 권한이 없습니다.'}), 403

    exam = AssessmentExam.query.filter_by(slug=slug.strip()[:50], is_active=True).first()
    if not exam:
        return jsonify({'status': 'error', 'message': '시험을 찾을 수 없습니다.'}), 404

    body = request.get_json(silent=True) or {}
    mode = str(body.get('mode') or 'round').strip().lower()
    if mode not in {'round', 'random'}:
        return jsonify({'status': 'error', 'message': '출제 방식 값이 올바르지 않습니다.'}), 400

    mode_label = str(body.get('mode_label') or '').strip()[:120] or (
        '회차 평가' if mode == 'round' else '랜덤 평가'
    )

    raw_ids = body.get('question_ids')
    if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 100:
        return jsonify({'status': 'error', 'message': '채점할 문항 ID 목록이 올바르지 않습니다.'}), 400

    question_ids = []
    seen = set()
    for item in raw_ids:
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            return jsonify({'status': 'error', 'message': '문항 ID 형식이 올바르지 않습니다.'}), 400
        if item not in seen:
            seen.add(item)
            question_ids.append(item)

    raw_answers = body.get('answers')
    if raw_answers is None:
        raw_answers = {}
    if not isinstance(raw_answers, dict):
        return jsonify({'status': 'error', 'message': '답안 형식이 올바르지 않습니다.'}), 400

    answers_map = {str(k): (v if isinstance(v, str) else '') for k, v in raw_answers.items()}

    db_questions = (
        AssessmentQuestion.query.filter(
            AssessmentQuestion.exam_id == exam.id,
            AssessmentQuestion.is_active.is_(True),
            AssessmentQuestion.id.in_(question_ids),
        ).all()
    )
    question_by_id = {q.id: q for q in db_questions}
    if len(question_by_id) != len(question_ids):
        return jsonify({'status': 'error', 'message': '유효하지 않은 문항이 포함되어 있습니다.'}), 400

    ordered_questions = [question_by_id[qid] for qid in question_ids]
    graded = grade_assessment_questions(ordered_questions, answers_map)

    attempt = AssessmentAttempt(
        user_id=admin.id,
        exam_id=exam.id,
        exam_slug=exam.slug,
        exam_title=exam.title,
        mode=mode,
        mode_label=mode_label,
        earned_points=graded['earned_points'],
        total_points=graded['total_points'],
        correct_count=graded['correct_count'],
        total_count=graded['total_count'],
    )
    db.session.add(attempt)
    db.session.commit()

    return jsonify({
        'status': 'success',
        'data': {
            **graded,
            'attempt': _serialize_attempt(attempt),
        },
    })


@assessment_bp.get('/attempts')
@jwt_required()
def list_assessment_attempts():
    admin = _admin_user()
    if not admin:
        return jsonify({'status': 'error', 'message': '접근 권한이 없습니다.'}), 403

    exam_slug = (request.args.get('exam_slug') or '').strip()[:50]
    limit = request.args.get('limit', 15, type=int)
    if limit is None or limit < 1 or limit > 50:
        return jsonify({'status': 'error', 'message': '조회 개수는 1~50 사이여야 합니다.'}), 400

    query = AssessmentAttempt.query.filter_by(user_id=admin.id)
    if exam_slug:
        query = query.filter_by(exam_slug=exam_slug)

    attempts = (
        query.order_by(AssessmentAttempt.submitted_at.desc(), AssessmentAttempt.id.desc())
        .limit(limit)
        .all()
    )

    return jsonify({
        'status': 'success',
        'data': [_serialize_attempt(item) for item in attempts],
    })

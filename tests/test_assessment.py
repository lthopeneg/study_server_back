import unittest

from flask import Flask
from flask_jwt_extended import JWTManager, create_access_token

from extensions import db
from models import AssessmentAttempt, AssessmentExam, AssessmentQuestion, User
from routes.assessment import assessment_bp
from services.assessment_bank import sync_assessment_question_bank


class AssessmentBankAndApiTestCase(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI='sqlite://',
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            JWT_SECRET_KEY='assessment-test-secret-key-with-32-bytes',
        )
        db.init_app(self.app)
        JWTManager(self.app)
        self.app.register_blueprint(assessment_bp)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()

        self.admin = User(login_id='admin', password='hash', email='admin@example.com', role='ADMIN')
        self.user = User(login_id='user', password='hash', email='user@example.com', role='USER')
        db.session.add_all([self.admin, self.user])
        db.session.commit()

        sync_assessment_question_bank()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def headers(self, identity):
        return {'Authorization': f'Bearer {create_access_token(identity=identity)}'}

    def test_seed_sync_loads_120_questions_and_is_idempotent(self):
        self.assertEqual(AssessmentExam.query.count(), 3)
        self.assertEqual(AssessmentQuestion.query.count(), 120)

        for slug in ('eipe', 'sqld', 'adsp'):
            exam = AssessmentExam.query.filter_by(slug=slug).one()
            self.assertEqual(AssessmentQuestion.query.filter_by(exam_id=exam.id).count(), 40)

        second_sync = sync_assessment_question_bank()
        self.assertEqual(second_sync['questions_created'], 0)
        self.assertEqual(second_sync['questions_updated'], 0)
        self.assertEqual(second_sync['questions_unchanged'], 120)

    def test_only_admin_can_access_assessment_endpoints(self):
        res_exams = self.client.get('/api/admin/assessments/exams', headers=self.headers('user'))
        self.assertEqual(res_exams.status_code, 403)

        res_session = self.client.get(
            '/api/admin/assessments/exams/eipe/session?mode=round&round_no=1',
            headers=self.headers('user'),
        )
        self.assertEqual(res_session.status_code, 403)

        res_submit = self.client.post(
            '/api/admin/assessments/exams/eipe/submit',
            json={'mode': 'round', 'question_ids': [1], 'answers': {}},
            headers=self.headers('user'),
        )
        self.assertEqual(res_submit.status_code, 403)

    def test_round_session_hides_answers_and_random_session_samples_count(self):
        res_round = self.client.get(
            '/api/admin/assessments/exams/eipe/session?mode=round&round_no=1',
            headers=self.headers('admin'),
        )
        self.assertEqual(res_round.status_code, 200)
        data = res_round.get_json()['data']
        self.assertEqual(data['mode'], 'round')
        self.assertEqual(len(data['questions']), 10)
        for q in data['questions']:
            self.assertNotIn('accepted_answers', q)
            self.assertNotIn('answer_label', q)
            self.assertNotIn('explanation', q)

        res_random = self.client.get(
            '/api/admin/assessments/exams/sqld/session?mode=random&count=20',
            headers=self.headers('admin'),
        )
        self.assertEqual(res_random.status_code, 200)
        rand_data = res_random.get_json()['data']
        self.assertEqual(rand_data['mode'], 'random')
        self.assertEqual(len(rand_data['questions']), 20)
        self.assertEqual(len({q['id'] for q in rand_data['questions']}), 20)

    def test_server_side_grading_and_attempt_persistence(self):
        res_session = self.client.get(
            '/api/admin/assessments/exams/eipe/session?mode=round&round_no=1',
            headers=self.headers('admin'),
        )
        questions = res_session.get_json()['data']['questions']
        question_ids = [q['id'] for q in questions]

        # Q1(객관식 정답 '2'), Q6(주관식 C 포인터 'public' 소문자 입력 테스트), Q7(주관식 '[4,8]' 공백 변형 테스트)
        answers = {
            str(questions[0]['id']): '2',
            str(questions[5]['id']): '  public ',
            str(questions[6]['id']): '[4,8]',
            str(questions[9]['id']): '세션하이재킹',
        }

        res_submit = self.client.post(
            '/api/admin/assessments/exams/eipe/submit',
            json={
                'mode': 'round',
                'mode_label': '1회차 · 필기·실기 핵심 기출',
                'question_ids': question_ids,
                'answers': answers,
            },
            headers=self.headers('admin'),
        )
        self.assertEqual(res_submit.status_code, 200)
        result = res_submit.get_json()['data']
        self.assertEqual(result['correct_count'], 4)
        self.assertEqual(result['earned_points'], 40)
        self.assertEqual(result['total_points'], 100)
        self.assertTrue(result['results'][str(questions[0]['id'])]['is_correct'])
        self.assertTrue(result['results'][str(questions[5]['id'])]['is_correct'])
        self.assertTrue(result['results'][str(questions[6]['id'])]['is_correct'])
        self.assertTrue(result['results'][str(questions[9]['id'])]['is_correct'])
        self.assertFalse(result['results'][str(questions[1]['id'])]['is_correct'])

        self.assertEqual(AssessmentAttempt.query.count(), 1)
        res_attempts = self.client.get(
            '/api/admin/assessments/attempts?exam_slug=eipe',
            headers=self.headers('admin'),
        )
        self.assertEqual(res_attempts.status_code, 200)
        attempts = res_attempts.get_json()['data']
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]['earned_points'], 40)


if __name__ == '__main__':
    unittest.main()

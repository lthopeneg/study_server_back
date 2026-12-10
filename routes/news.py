import email.utils
from datetime import datetime
from flask import Blueprint, jsonify, request, current_app, g
from flask_jwt_extended import get_jwt_identity, jwt_required
from sqlalchemy import case, func
from extensions import db
from models import SecurityNews, DailyMainNews, User, UserNewsBookmark
from news_persistence import MANUAL_SELECTION_REASON, save_daily_main_news
from services.news_ai import NewsSourceValidationError, write_news_article
from extensions import limiter
from audit import record_audit_event

# '/api/news' 로 시작하는 주소 묶음 선언
news_bp = Blueprint('news', __name__, url_prefix='/api/news')

ISO_DATE_PREFIX_PATTERN = r'^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}'
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 50

def parse_positive_int_arg(name, default, maximum=None):
    raw_value = request.args.get(name)
    if raw_value is None:
        return default
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return None
    if value < 1 or (maximum is not None and value > maximum):
        return None
    return value

def parse_news_date(news):
    if not news.pub_date:
        return news.created_at or datetime.min
    try:
        return email.utils.parsedate_to_datetime(news.pub_date).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError):
        try:
            return datetime.fromisoformat(news.pub_date.replace(" ", "T")).replace(tzinfo=None)
        except (TypeError, ValueError, OverflowError):
            return news.created_at or datetime.min

def get_ai_article_ids_by_url(news_items):
    links = {news.link for news in news_items if news.link}
    if not links:
        return {}

    articles = (
        DailyMainNews.query
        .filter(DailyMainNews.original_url.in_(links))
        .order_by(DailyMainNews.id.desc())
        .all()
    )
    result = {}
    for article in articles:
        result.setdefault(article.original_url, article.id)
    return result

@news_bp.route('/', methods=['GET'])
def get_news():
    page = parse_positive_int_arg('page', 1)
    limit = parse_positive_int_arg('limit', DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE)
    if page is None or limit is None:
        return jsonify({
            "status": "error",
            "message": f"page는 1 이상의 정수이고 limit은 1~{MAX_PAGE_SIZE} 사이의 정수여야 합니다."
        }), 400

    try:
        # ISO 8601(시간대 포함 가능)과 기존 RFC 822 날짜를 MySQL DateTime으로 변환합니다.
        # DB가 정렬과 페이지 슬라이싱을 담당해 전체 뉴스가 앱 메모리에 올라오지 않습니다.
        parsed_pub_date = case(
            (
                SecurityNews.pub_date.op('REGEXP')(ISO_DATE_PREFIX_PATTERN),
                func.str_to_date(
                    func.replace(func.left(SecurityNews.pub_date, 19), 'T', ' '),
                    '%Y-%m-%d %H:%i:%s'
                )
            ),
            else_=func.str_to_date(SecurityNews.pub_date, '%a, %e %b %Y %H:%i:%s +0900')
        )

        total_count = SecurityNews.query.count()
        paginated_news = (
            SecurityNews.query
            .order_by(
                parsed_pub_date.desc(),
                SecurityNews.created_at.desc(),
                SecurityNews.id.desc()
            )
            .offset((page - 1) * limit)
            .limit(limit)
            .all()
        )
        ai_article_ids_by_url = get_ai_article_ids_by_url(paginated_news)

        result = []
        for news in paginated_news:
            dt = parse_news_date(news)
            display_date = "" if dt == datetime.min else dt.strftime("%Y-%m-%d %H:%M")
            result.append({
                "id": news.id, "title": news.title, "link": news.link, 
                "pub_date": display_date, "source": news.source,
                "ai_article_id": ai_article_ids_by_url.get(news.link),
            })

        return jsonify({"status": "success", "data": result, "total": total_count, "page": page, "total_pages": (total_count + limit - 1) // limit}), 200
    except Exception:
        current_app.logger.exception("News list query failed")
        return jsonify({"status": "error", "message": "뉴스를 불러오는데 실패했습니다."}), 500

@news_bp.route('/ai-history', methods=['GET'])
def get_ai_news_history():
    page = parse_positive_int_arg('page', 1)
    limit = parse_positive_int_arg('limit', 12, MAX_PAGE_SIZE)
    if page is None or limit is None:
        return jsonify({
            "status": "error",
            "message": f"page는 1 이상의 정수이고 limit은 1~{MAX_PAGE_SIZE} 사이의 정수여야 합니다."
        }), 400

    try:
        total_count = DailyMainNews.query.count()
        news_list = (
            DailyMainNews.query
            .order_by(DailyMainNews.created_at.desc(), DailyMainNews.id.desc())
            .offset((page - 1) * limit)
            .limit(limit)
            .all()
        )
        result = [{
            "id": n.id, "title": n.title, "original_url": n.original_url, "created_at": n.created_at.strftime("%Y-%m-%d")
        } for n in news_list]
        return jsonify({
            "status": "success",
            "data": result,
            "total": total_count,
            "page": page,
            "total_pages": (total_count + limit - 1) // limit
        }), 200
    except Exception:
        current_app.logger.exception("AI news history query failed")
        return jsonify({"status": "error", "message": "AI 뉴스 기록을 불러오는데 실패했습니다."}), 500

@news_bp.route('/daily-main', methods=['GET'])
def get_daily_main_news():
    raw_news_id = request.args.get('id')
    news_id = None
    if raw_news_id is not None:
        news_id = parse_positive_int_arg('id', None)
        if news_id is None:
            return jsonify({
                "status": "error",
                "message": "id는 1 이상의 정수여야 합니다."
            }), 400

    try:
        if news_id is not None:
            news = db.session.get(DailyMainNews, news_id)
        else:
            news = DailyMainNews.query.order_by(DailyMainNews.id.desc()).first()

        if not news:
            return jsonify({"status": "success", "data": None}), 200

        return jsonify({"status": "success", "data": {
            "id": news.id, "title": news.title, "content_md": news.content_md,
            "original_url": news.original_url, "selection_reason": news.selection_reason,
            "created_at": news.created_at.strftime("%Y-%m-%d %H:%M:%S")
        }}), 200
    except Exception:
        current_app.logger.exception("Daily main news query failed")
        return jsonify({"status": "error", "message": "AI 메인 뉴스를 불러오는데 실패했습니다."}), 500


@news_bp.route('/daily-main/<int:news_id>', methods=['DELETE'])
@jwt_required()
def delete_daily_main_news(news_id):
    user = User.query.filter_by(login_id=get_jwt_identity()).first()
    if not user or user.role != 'ADMIN':
        return jsonify({'status': 'error', 'message': '접근 권한이 없습니다.'}), 403

    news = db.session.get(DailyMainNews, news_id)
    if not news:
        return jsonify({'status': 'error', 'message': 'AI 기사를 찾을 수 없습니다.'}), 404

    UserNewsBookmark.query.filter_by(item_type='daily_main', news_id=news_id).delete(
        synchronize_session=False,
    )
    db.session.delete(news)
    db.session.commit()
    record_audit_event('news.ai_delete', actor=user, target_type='daily_main_news', target_id=news_id)
    return jsonify({'status': 'success', 'message': 'AI 기사를 삭제했습니다.'}), 200


@news_bp.route('/<int:news_id>/generate-ai-article', methods=['POST'])
@jwt_required()
@limiter.limit('20 per hour')
def generate_ai_article_from_news(news_id):
    user = User.query.filter_by(login_id=get_jwt_identity()).first()
    if not user or user.role != 'ADMIN':
        return jsonify({'status': 'error', 'message': '접근 권한이 없습니다.'}), 403

    news = db.session.get(SecurityNews, news_id)
    if not news:
        return jsonify({'status': 'error', 'message': '뉴스를 찾을 수 없습니다.'}), 404
    existing = DailyMainNews.query.filter_by(original_url=news.link).first()
    if existing:
        return jsonify({
            'status': 'error',
            'message': '이미 AI 기사로 작성된 뉴스입니다.',
            'data': {'id': existing.id},
        }), 409

    title, url = news.title, news.link
    db.session.remove()
    try:
        content = write_news_article(title, url)
        article, created = save_daily_main_news(db, DailyMainNews, {
            'title': title,
            'content_md': content,
            'original_url': url,
            'selection_reason': MANUAL_SELECTION_REASON,
        }, log=current_app.logger.info)
        if not created:
            return jsonify({
                'status': 'error',
                'message': '이미 AI 기사로 작성된 뉴스입니다.',
                'data': {'id': article.id},
            }), 409
        record_audit_event('news.ai_generate', actor=user, target_type='daily_main_news', target_id=article.id,
                           details={'source_news_id': news_id})
        return jsonify({
            'status': 'success',
            'message': 'AI 기사를 작성했습니다.',
            'data': {'id': article.id},
        }), 201
    except NewsSourceValidationError as error:
        return jsonify({'status': 'error', 'message': str(error)}), 422
    except ValueError as error:
        current_app.logger.error('Unexpected news source validation failure type=%s request_id=%s',
                                 type(error).__name__, getattr(g, 'request_id', '-'))
        return jsonify({'status': 'error', 'message': '기사 원문을 처리하지 못했습니다.'}), 422
    except RuntimeError as error:
        current_app.logger.error('Manual AI news generation failed type=%s request_id=%s',
                                 type(error).__name__, getattr(g, 'request_id', '-'))
        return jsonify({'status': 'error', 'message': 'AI 기사 작성 서비스에 연결하지 못했습니다. 잠시 후 다시 시도해주세요.'}), 502
    except Exception as error:
        current_app.logger.error('Manual AI news generation failed type=%s request_id=%s',
                                 type(error).__name__, getattr(g, 'request_id', '-'))
        return jsonify({'status': 'error', 'message': 'AI 기사 작성 중 오류가 발생했습니다.'}), 500

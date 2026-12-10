import json
import sys
from datetime import datetime, date
from pathlib import Path
import time
from sqlalchemy import or_
from extensions import db
from models import SecurityNews, DailyMainNews
from news_persistence import MANUAL_SELECTION_REASON, save_daily_main_news
from services.news_ai import NewsSourceValidationError, fetch_article_body
from services.news_llm import call_news_llm

PROMPT_DIR = Path(__file__).resolve().parent / "News_prompt"
MAX_PENDING_NEWS = 200


def _auto_daily_news_filter():
    return or_(
        DailyMainNews.selection_reason.is_(None),
        DailyMainNews.selection_reason != MANUAL_SELECTION_REASON,
    )


def has_today_auto_news(today=None):
    target_date = today or date.today()
    return (
        DailyMainNews.query
        .filter(_auto_daily_news_filter())
        .filter(db.func.date(DailyMainNews.created_at) == target_date)
        .first()
        is not None
    )


def fetch_pending_news(limit=MAX_PENDING_NEWS):
    """마지막 자동 AI 기사 생성 이후 수집되어 아직 AI 기사로 작성되지 않은 뉴스를 가져옵니다."""
    latest_auto_news = (
        DailyMainNews.query
        .filter(_auto_daily_news_filter())
        .order_by(DailyMainNews.created_at.desc(), DailyMainNews.id.desc())
        .first()
    )
    query = SecurityNews.query
    if latest_auto_news and latest_auto_news.created_at:
        query = query.filter(SecurityNews.created_at > latest_auto_news.created_at)
    existing_urls = db.session.query(DailyMainNews.original_url)
    query = query.filter(~SecurityNews.link.in_(existing_urls))
    recent_news = (
        query.order_by(SecurityNews.created_at.desc(), SecurityNews.id.desc())
        .limit(limit)
        .all()
    )
    recent_news.reverse()
    return [{"id": n.id, "title": n.title, "link": n.link} for n in recent_news]


def scrape_article_body(url):
    """공개 주소·리다이렉트·응답 크기 검증을 거쳐 기사 본문만 추출합니다."""
    try:
        return fetch_article_body(url)
    except NewsSourceValidationError as e:
        print(f"스크래핑 검증 제외 ({url}): {e}")
        return ""
    except Exception as e:
        print(f"스크래핑 에러 ({url}): {type(e).__name__}")
        return ""


def generate_ai_news():
    from app import app

    with app.app_context():
        today = date.today()
        if has_today_auto_news(today):
            print(f"[{datetime.now()}] 오늘의 AI 메인 뉴스가 이미 작성되어 있습니다.")
            return

        print(f"[{datetime.now()}] 🤖 AI 자동 메인 뉴스 생성 파이프라인 시작 (2단계 압축 선발 + 이중화)...")
        news_list = fetch_pending_news()
        # 외부 AI 호출 중에는 DB 연결을 점유하지 않습니다. 저장 단계에서 새 연결을 받습니다.
        db.session.remove()
        
        if not news_list:
            print("오늘 수집된 뉴스가 없습니다.")
            return

        # ==========================================================
        # Step 1: [예선전] 제목만 보고 TOP 3 선정
        # ==========================================================
        print(f"-> 1단계(예선): 오늘 수집된 {len(news_list)}개의 기사 중 TOP 3 후보 선정 중...")
        
        with open(PROMPT_DIR / 'check_prompt.txt', 'r', encoding='utf-8') as f:
            check_prompt_prelim = f.read()
            
        candidates_text_prelim = "오늘의 기사 전체 목록 (제목만 제공):\n"
        for i, news in enumerate(news_list):
            candidates_text_prelim += f"[{i+1}] 제목: {news['title']}\n    URL: {news['link']}\n"
            
        final_prompt_prelim = f"{check_prompt_prelim}\n\n{candidates_text_prelim}"
        
        response_prelim_text = call_news_llm(final_prompt_prelim, is_json=True, log=print)
        
        try:
            parsed_data = json.loads(response_prelim_text)
            
            # [방어 로직] 구글이 배열 [ ] 로 줬을 때와 OpenAI가 오브젝트 { } 로 줬을 때 모두 호환
            if isinstance(parsed_data, list):
                top3_list = parsed_data
            else:
                # "top3_urls" 키를 찾고, 혹시 다른 이름으로 줬다면 첫 번째 리스트 값을 찾음
                top3_list = parsed_data.get("top3_urls", [])
                if not top3_list:
                    for k, v in parsed_data.items():
                        if isinstance(v, list):
                            top3_list = v
                            break
                            
            print("   [예선 통과] 데이터 확보 완료. URL 추출 중...")
        except Exception as e:
            print("   JSON 파싱 에러 (예선전):", e)
            raise RuntimeError("예선 AI 응답을 JSON으로 해석할 수 없습니다.") from e
            
        print("   (API 호출 속도 조절을 위해 5초 대기합니다...)")
        time.sleep(5)

        # ==========================================================
        # Step 2: [결승전] TOP 3 본문 읽고 최종 1개 선정
        # ==========================================================
        print("-> 2단계(결승): TOP 3 기사 본문 검증 및 최종 우승 기사 선정 중...")
        
        with open(PROMPT_DIR / 'check_prompt_final.txt', 'r', encoding='utf-8') as f:
            check_prompt_final = f.read()
            
        candidates_text_final = "TOP 3 후보 기사 상세 내용:\n"
        
        # [환각 방어 및 재시도 로직] 본문을 가져올 수 있는 정상적인 기사만 결승에 진출시킵니다.
        valid_candidates = []
        for i, item in enumerate(top3_list):
            if isinstance(item, dict):
                url = item.get("selected_url") or item.get("url")
            else:
                url = item  # 문자열인 경우 그대로 url로 인식
                
            if not url:
                continue
            matched_news = next((n for n in news_list if n['link'] == url), None)
            if not matched_news:
                print("   [경고] AI가 뉴스 목록에 없는 URL을 반환하여 제외합니다.")
                continue
            title = matched_news['title']
            
            full_body = scrape_article_body(url)
            
            # 본문이 50자 이하이거나 에러가 났다면 후보에서 즉시 제외 (다음 후보로 넘어감)
            if not full_body or len(full_body.strip()) < 50:
                print(f"   [경고] {title} 스크래핑 실패. 결승 후보에서 제외합니다.")
                continue
                
            valid_candidates.append({
                "title": title,
                "url": url,
                "full_body": full_body
            })
            time.sleep(0.5)
            
        # 살아남은 후보가 하나도 없다면 취소
        if not valid_candidates:
            raise RuntimeError("TOP 3 후보 모두 본문을 가져올 수 없습니다.")
            
        # 살아남은 정상 기사들만 AI에게 제공
        for i, cand in enumerate(valid_candidates):
            short_body = cand['full_body'][:1000] + "..." if len(cand['full_body']) > 1000 else cand['full_body']
            candidates_text_final += f"[{i+1}] 제목: {cand['title']}\n    URL: {cand['url']}\n    본문 내용: {short_body}\n\n"
            
        final_prompt_final = f"{check_prompt_final}\n\n{candidates_text_final}"
        response_final_text = call_news_llm(final_prompt_final, is_json=True, log=print)
        
        try:
            selected_info = json.loads(response_final_text)
            selected_title = selected_info.get("selected_title")
            selected_url = selected_info.get("selected_url")
            selection_reason = selected_info.get("selection_reason")
            if not selected_title or not selected_url:
                raise ValueError("필수 선정 결과가 없습니다.")
            if not any(candidate['url'] == selected_url for candidate in valid_candidates):
                raise ValueError("최종 선정 URL이 검증된 후보 목록에 없습니다.")
            print(f"   [최종 선정 완료] {selected_title}")
        except Exception as e:
            print("   JSON 파싱 에러 (결승전):", e)
            raise RuntimeError("결승 AI 응답이 올바르지 않습니다.") from e
        print("   (API 호출 속도 조절을 위해 5초 대기합니다...)")
        time.sleep(5)
        # ==========================================================
        # Step 3: 최종 기사 요약 및 마크다운 작성
        # ==========================================================
        print("-> 3단계: AI 심층 요약 및 마크다운 기사 작성 중...")
        
        with open(PROMPT_DIR / 'make_news_prompt.txt', 'r', encoding='utf-8') as f:
            make_prompt = f.read()
            
        # 이미 2단계에서 검증해둔 본문(full_body)을 찾아서 재활용합니다 (스크래핑 2번 할 필요 방지)
        article_body = ""
        for cand in valid_candidates:
            if cand['url'] == selected_url:
                article_body = cand['full_body']
                break
                
        if not article_body or len(article_body.strip()) < 50:
            raise RuntimeError("최종 기사 본문을 확보하지 못했습니다.")
            
        safe_url = selected_url.replace('http://', 'https://')
        
        final_prompt_3 = f"{make_prompt}\n\n[원문 제목]: {selected_title}\n[원문 URL]: {safe_url}\n[본문 내용]:\n{article_body}"
        
        final_markdown = call_news_llm(final_prompt_3, log=print)
        if not final_markdown or not final_markdown.strip():
            raise RuntimeError("AI가 기사 본문을 생성하지 않았습니다.")
        
        # ==========================================================
        # Step 4: DB 저장
        # ==========================================================
        print("-> 4단계: DB에 완성된 기사 저장 중...")
        _, created = save_daily_main_news(
            db,
            DailyMainNews,
            {
                "title": selected_title,
                "content_md": final_markdown,
                "original_url": selected_url,
                "selection_reason": selection_reason,
            },
        )
        if not created:
            print("✅ 기존에 저장된 AI 뉴스를 확인하여 중복 저장 없이 완료했습니다.")
            return
        
        print("✅ 2단계 압축 선발 + AI 폴백 이중화 파이프라인이 성공적으로 완료되었습니다!")

if __name__ == "__main__":
    try:
        generate_ai_news()
    except Exception as error:
        print(f"::error title=AI 뉴스 생성 실패::{type(error).__name__}: {error}")
        sys.exit(1)

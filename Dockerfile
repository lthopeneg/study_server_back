# 가볍고 안정적인 파이썬 3.11 슬림 버전 사용
FROM python:3.11-slim

WORKDIR /app

# 암호화된 운영 DB 백업과 복구에 필요한 최소 클라이언트 도구
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    default-mysql-client openssl \
    && rm -rf /var/lib/apt/lists/*

# 패키지 목록 복사 및 설치
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --upgrade pip setuptools wheel \
    && python -m pip install --no-cache-dir -r requirements.txt

# 소스 코드 전체 복사
COPY . .

# Gunicorn 서버 포트 노출
EXPOSE 5000

# Oracle Cloud 무료 티어의 메모리를 고려해 단일 프로세스와 2개 스레드로 실행
# AI 문제 생성(초안·검수·자동 수정) 대기 시간을 고려해 Gunicorn 워커 타임아웃을 300초로 유지
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "2", "--timeout", "300", "--access-logfile", "-", "--error-logfile", "-", "app:app"]

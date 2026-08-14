#!/bin/bash
# 로마드 챗봇 서버 시작 스크립트

cd "$(dirname "$0")"

# .env 파일 확인
if [ ! -f ".env" ]; then
  echo "[ERROR] .env 파일이 없습니다. .env 파일을 생성하고 ANTHROPIC_API_KEY를 설정하세요."
  exit 1
fi

# chatbot.db 없으면 초기화
if [ ! -f "chatbot.db" ]; then
  echo "[INFO] DB 초기화 중..."
  python3 ingest_kakao.py init
  python3 ingest_kakao.py faq data/faq.csv
  python3 build_index.py
fi

echo "[INFO] 서버 시작: http://0.0.0.0:8000"
python3 -m uvicorn app:app --host 0.0.0.0 --port 8000

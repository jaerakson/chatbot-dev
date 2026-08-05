FROM python:3.11-slim

WORKDIR /app

# torch CPU 전용 설치 (CUDA 불필요, 이미지 크기 절감)
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu

# 의존성 설치
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 소스 복사
COPY app.py prompt.txt prompt_rag.txt ingest_kakao.py build_index.py ./
COPY data/ data/

# 환경변수 기본값
ENV DB_PATH=/app/data/chatbot.db
ENV PYTHONUNBUFFERED=1

# 데이터 볼륨 마운트 포인트
VOLUME ["/app/data", "/root/.cache/huggingface"]

EXPOSE 8000

# 기동: workers=1 (SQLite 단일 쓰기 + 임베딩 모델 메모리 공유)
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]

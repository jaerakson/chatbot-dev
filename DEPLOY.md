# 로마드 챗봇 배포 가이드

## 서버 요구사항

| 항목 | 최소 | 권장 |
|------|------|------|
| RAM | 4GB | 8GB (KURE-v1 모델 ~2.5GB 상주) |
| 디스크 | 5GB | 10GB (Docker 이미지 + 모델 캐시) |
| CPU | 2코어 | 4코어 |
| OS | Linux (amd64) | Ubuntu 22.04+ |

## 1. 사전 준비

```bash
# Docker + Docker Compose 설치 (이미 있으면 스킵)
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER

# 프로젝트 클론
git clone <repo-url> && cd chatbot-dev

# 환경변수 설정
cp .env.example .env
# .env에 ANTHROPIC_API_KEY 입력
```

## 2. 최초 기동

```bash
# DB 초기화 (data/ 디렉토리에 chatbot.db 생성)
mkdir -p data hf-cache
python3 ingest_kakao.py init
python3 ingest_kakao.py faq data/faq.csv

# Docker 빌드 + 기동
docker compose up -d --build

# 로그 확인 (KURE-v1 최초 다운로드 ~2.2GB, 5~10분 소요)
docker compose logs -f
```

최초 기동 시 임베딩 모델(KURE-v1)이 자동 다운로드됩니다. `hf-cache/` 볼륨에 캐시되므로 이후 재시작 시 10~15초면 로드됩니다.

## 3. Mac에서 크로스빌드 (서버가 Linux인 경우)

```bash
# buildx로 linux/amd64 이미지 빌드 + 레지스트리 푸시
docker buildx build --platform linux/amd64 -t your-registry/lomad-chatbot:latest --push .

# 서버에서
docker compose pull && docker compose up -d
```

서버에서 직접 빌드하는 게 더 간단합니다:
```bash
docker compose up -d --build
```

## 4. HTTPS 리버스 프록시

### Caddy (권장 — 자동 HTTPS)

```
# /etc/caddy/Caddyfile
chat.lomad.co.kr {
    reverse_proxy localhost:8000
}
```

```bash
sudo systemctl reload caddy
```

### nginx

```nginx
server {
    listen 443 ssl;
    server_name chat.lomad.co.kr;

    ssl_certificate /etc/letsencrypt/live/chat.lomad.co.kr/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/chat.lomad.co.kr/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 60s;
    }
}
```

## 5. 카카오 오픈빌더 연동

1. [카카오 오픈빌더](https://chatbot.kakao.com/) 접속
2. 스킬 관리 → 스킬 생성
3. URL: `https://chat.lomad.co.kr/skill`
4. Method: POST
5. 테스트 후 시나리오에 스킬 연결

## 6. 직원 알림 웹훅 (선택)

`.env` 또는 `docker-compose.yml`에 웹훅 URL 설정:

```bash
# 잔디
ALERT_WEBHOOK_URL=https://wh.jandi.com/connect-api/webhook/xxxxx

# 슬랙
ALERT_WEBHOOK_URL=https://hooks.slack.com/services/xxxxx
```

긴급(이중결제, 파손 등) + 리드(전화번호) + 중요 상담 시 자동 알림.

## 7. 업데이트 배포

```bash
git pull
docker compose up -d --build
# DB는 볼륨(./data/)에 영속 → 소실 없음
```

## 8. 백업

```bash
# DB 백업 (운영 중에도 안전 — WAL 모드)
cp data/chatbot.db data/chatbot.db.bak-$(date +%Y%m%d)

# 자동 백업 (cron)
0 3 * * * cp /path/to/data/chatbot.db /path/to/data/chatbot.db.bak-$(date +\%Y\%m\%d)
```

## 9. 트러블슈팅

| 증상 | 원인 | 해결 |
|------|------|------|
| 기동 후 2분간 응답 없음 | KURE-v1 모델 로드 중 | 정상, healthcheck start_period=120s |
| "database is locked" | 동시 쓰기 충돌 | WAL + busy_timeout 적용 확인 |
| 챗봇 답변 안 됨 | API 키 누락/만료 | .env의 ANTHROPIC_API_KEY 확인 |
| 임베딩 검색 안 됨 | embedding NULL | 관리자 > RAG 설정 > 임베딩 동기화 |
| 메모리 부족 | KURE-v1 ~2.5GB | RAM 8GB 권장, 또는 ko-sroberta로 교체 |

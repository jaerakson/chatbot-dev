# 로마드(LOMAD) 야간 상담 챗봇

하이엔드 수입 가구·오디오·리빙 BNPL 커머스의 야간 자동 상담 챗봇.
RAG + 프롬프트 캐싱 기반, 카카오 오픈빌더 / 채널톡 동시 연동.

---

## 기술 스택

| 항목 | 내용 |
|------|------|
| 언어 | Python 3.9+ |
| 웹 프레임워크 | FastAPI |
| DB | SQLite (WAL 모드, busy_timeout=5000) |
| LLM | Anthropic Claude (기본: Haiku 4.5, 관리자에서 변경 가능) |
| 임베딩 | nlpai-lab/KURE-v1 (1024차원, 한국어 특화) |
| 배포 | Docker Compose (Linux) / 직접 실행 (맥미니) |

---

## 주요 기능

| 기능 | 설명 |
|------|------|
| **3-tier RAG** | 즉답(≥0.92) → RAG(≥0.55) → 폴백 자동 전환, LLM 생략 가능 |
| **카카오 오픈빌더** | `/skill` 엔드포인트, 야간 시간대 자동 감지 |
| **채널톡 연동** | `/channeltalk` 웹훅, 야간/주간 자동 판단, 상담원 답변 후 30분 침묵 |
| **자동 크롤링** | lomad.co.kr FAQ 자동 수집 + 임베딩, 반복 간격/시작 시간 설정 |
| **동의어 쿼리 확장** | 동의어 테이블 기반 검색 품질 향상 |
| **Q&A 자동 추출** | 상담 CSV → AI Q&A 추출 → pending 검토 → FAQ 등록 |
| **QA 품질 분석** | 상담사 vs 챗봇 답변 비교, 병렬 처리(5 workers), 이어가기 지원 |
| **비용 관리** | 일일 한도(KRW), 쿨다운, 실시간 비용 표시 (₩/USD) |
| **보안** | SHA-256+salt 패스워드 해싱, API 키 관리, 세션 쿠키 |
| **관리자 UX** | 토스트 알림, 검색, 페이징, 공통 상단 네비 |

### 비용 최적화 스택

| 기술 | 효과 |
|------|------|
| 프롬프트 캐싱 (ephemeral) | 입력 토큰 90% 할인 (캐시 히트 시) |
| RAG 검색 | ~30K tok → ~2.5K tok (관련 FAQ만 주입) |
| 즉답 캐시 | LLM 호출 생략 (score ≥ 0.92, 0원) |
| Claude Haiku 4.5 | Sonnet 대비 1/5 비용 |

---

## 디렉터리 구조

```
chatbot-dev/
  app.py              # FastAPI 메인 서버 (~8150줄, 챗봇+관리자+RAG 엔진+QA 분석)
  prompt.txt          # Full 모드 시스템 프롬프트 ({FAQ} 플레이스홀더)
  prompt_rag.txt      # RAG 모드 시스템 프롬프트 (역할·정책만, {FAQ} 없음)
  build_index.py      # FAQ 임베딩 인덱스 빌더 (CLI)
  ingest_kakao.py     # DB 초기화 + FAQ CSV 적재 + 카톡 원문 적재
  start.sh            # 개발/맥미니용 서버 시작 스크립트
  data/faq.csv        # FAQ 시드 데이터
  chatbot.db          # SQLite DB (git 미추적)
  .env                # ANTHROPIC_API_KEY 등 (git 미추적)
  Dockerfile
  docker-compose.yml
  DEPLOY.md           # 배포 가이드 (Docker, Caddy/nginx, 카카오·채널톡 연동)
  docs/
    SETUP_MACMINI.md  # 맥미니 파일 복사 설치 가이드
    project-reference.md  # DB 스키마·관리자 페이지 상세 레퍼런스
```

---

## 빠른 시작 (개발)

```bash
pip install -r requirements.txt

python3 ingest_kakao.py init               # DB 초기화
python3 ingest_kakao.py faq data/faq.csv   # FAQ 시드 적재
python3 build_index.py                     # 임베딩 인덱스 빌드

python3 -m uvicorn app:app --reload --port 8000
```

- 챗봇 테스트: `http://localhost:8000/`
- 관리자: `http://localhost:8000/admin`

---

## 배포

Docker Compose 기반 배포는 [DEPLOY.md](./DEPLOY.md), 맥미니 설치는 [docs/SETUP_MACMINI.md](./docs/SETUP_MACMINI.md) 참고.

```bash
cp .env.example .env   # ANTHROPIC_API_KEY, WEB_PASSWORD 입력
docker compose up -d --build
```

---

## 응답 흐름

```
사용자 발화 → 전처리 (긴급 키워드 · 전화번호 리드 감지)
  → KURE-v1 임베딩 검색 (인메모리 numpy, <500ms)
    → score ≥ 0.92 (즉답 캐시 ON) → LLM 생략, FAQ 직접 반환 (0원)
    → score ≥ 0.55 → 관련 FAQ top 3~5건 주입 → Claude Haiku (RAG 모드)
    → score < 0.55 → 폴백 안내 또는 Full 모드 LLM 호출
  → JSON 파싱 (reply, priority, emergency)
  → 응답 + 메트릭스 기록 (route, score, 응답시간, 비용)
```

---

## 관리자 페이지 구조

| URL | 기능 |
|-----|------|
| `/admin` | 대시보드 (요약 카드, 리드, 상담 목록, 검색) |
| `/admin/faq` | FAQ 관리 — RAG 인덱스 / 수동 / 크롤링 / 동의어 4탭 |
| `/admin/settings` | 설정 — 챗봇·임계값 / 크롤링 스케줄 / 프롬프트 / API·보안 4탭 |
| `/admin/history/*` | 상담 이력 (메시지/유저/리드/사용량) |
| `/admin/crawl-logs` | 크롤링 실행 로그 (페이지네이션 50건) |
| `/admin/batch-extract` | Q&A 자동 추출 (pending 검토) |
| `/admin/qa-analysis` | 상담 품질 분석 |
| `/admin/sync-prices` | 가격 동기화 (API 단가·환율) |
| `/admin/chat-test` | 내장 채팅 테스트 |

---

## 주요 설정값 (관리자 > 설정)

| 설정 키 | 기본값 | 설명 |
|---------|--------|------|
| `instant_threshold` | 0.92 | 즉답 캐시 유사도 임계값 |
| `rag_threshold` | 0.55 | RAG 모드 진입 임계값 |
| `rag_top_k` | 5 | RAG 검색 상위 K건 |
| `cost_limit_threshold` | 0.55 | 비용 한도 초과 시 즉답 임계값 |
| `history_turns` | 10 | 대화 기억 턴 수 (2~30) |
| `daily_cost_limit_krw` | 0 | 일일 비용 한도 KRW (0=무제한) |
| `cost_limit_cooldown_hours` | 1 | 비용 한도 초과 후 쿨다운 시간 |
| `auto_crawl_enabled` | 0 | 자동 크롤링 ON/OFF |
| `auto_crawl_interval_hours` | — | 크롤링 반복 간격 (시간) |
| `retrieval_mode` | rag | 검색 모드 (rag / full) |
| `active_model` | claude-haiku-4-5 | 사용 LLM 모델 |

---

## 환경변수 (.env)

| 변수 | 필수 | 설명 |
|------|------|------|
| `ANTHROPIC_API_KEY` | ✅ | Anthropic API 키 |
| `WEB_PASSWORD` | ✅ | 관리자 로그인 비밀번호 (최초 설정) |
| `ALERT_WEBHOOK_URL` | — | 잔디/슬랙 알림 웹훅 URL |
| `CT_ACCESS_KEY` | — | 채널톡 API 키 |
| `CT_ACCESS_SECRET` | — | 채널톡 API 시크릿 |
| `CT_WEBHOOK_TOKEN` | — | 채널톡 웹훅 토큰 |
| `CT_BOT_NAME` | — | 채널톡 봇 이름 (기본: 로마드 야간봇) |
| `CT_NIGHT_START` | — | 야간 시작 시각 (기본: 18시) |
| `CT_NIGHT_END` | — | 야간 종료 시각 (기본: 9시) |

---

## 라이선스

비공개

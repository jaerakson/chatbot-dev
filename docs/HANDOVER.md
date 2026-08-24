# 인계 문서 — 로마드(LOMAD) 야간 상담 챗봇

> 작성일: 2026-08-24 / 작성자: Claude (AI) / 버전: 2.5.0
> 이 문서는 프로젝트를 처음 인수하는 개발자를 위한 상세 인계 문서입니다.

---

## 1. 프로젝트 한 줄 요약

**로마드 야간 상담 챗봇**은 하이엔드 수입 가구·오디오·리빙 BNPL 커머스의 야간 자동 상담 챗봇입니다.
카카오 오픈빌더 및 채널톡과 연동하며, RAG(Retrieval-Augmented Generation) + 프롬프트 캐싱으로 비용을 최소화합니다.

---

## 2. 핵심 파일 구조

```
chatbot-dev/
├── app.py                  # 모든 서버 로직 (8150줄, FastAPI)
├── prompt.txt              # Full 모드 시스템 프롬프트 ({FAQ} 플레이스홀더)
├── prompt_rag.txt          # RAG 모드 시스템 프롬프트 (역할·정책만)
├── build_index.py          # FAQ → 임베딩 인덱스 CLI 빌더
├── ingest_kakao.py         # DB 초기화 + FAQ CSV 적재 + 카톡 원문 마스킹 적재
├── start.sh                # 맥미니/개발용 서버 시작 스크립트
├── requirements.txt        # Python 의존성
├── Dockerfile
├── docker-compose.yml
├── .env                    # 시크릿 (git 미추적)
├── chatbot.db              # SQLite DB (git 미추적)
├── data/
│   └── faq.csv             # FAQ 시드 데이터
├── docs/
│   ├── project-reference.md    # DB 스키마 + 관리자 상세 레퍼런스
│   ├── SETUP_MACMINI.md        # 맥미니 파일 복사 설치 가이드
│   ├── HANDOVER.md             # 이 문서
│   └── ai_analysis/            # AI 분석 문서 (날짜별)
├── DEPLOY.md               # Docker + Caddy/nginx 배포 가이드
├── CHANGELOG.md            # 버전별 변경 이력
├── PROGRESS.md             # 세션별 작업 이력 (최신순)
└── CLAUDE.md               # Claude Code AI 에이전트 지침
```

> **app.py 하나에 모든 것이 있습니다.** 서버, RAG 엔진, 관리자 UI, QA 분석 모두 단일 파일입니다.

---

## 3. 아키텍처 개요

### 3.1 응답 흐름

```
카카오/채널톡 메시지
  │
  ▼
[전처리]
  - 긴급 키워드 감지 (이중결제, 파손 등) → 직원 웹훅 알림
  - 전화번호 감지 → leads 테이블 저장
  │
  ▼
[KURE-v1 임베딩 검색] (인메모리 numpy, <500ms)
  │
  ├─ score ≥ 0.92 (즉답 캐시 ON) → FAQ 직접 반환 (LLM 0원)
  │
  ├─ score ≥ 0.55 → 관련 FAQ top 3~5건 주입 → Claude Haiku (RAG 모드, ~₩3)
  │
  └─ score < 0.55 → 폴백 안내 또는 Full 모드 LLM (~₩35)
  │
  ▼
[응답 + 메트릭 기록]
  - route, score, ms, 비용 → messages/usage 테이블
```

### 3.2 인메모리 RAG 인덱스

```python
INDEX = {
    "ids": [],        # FAQ id 리스트
    "questions": [],  # 질문 텍스트
    "answers": [],    # 답변 텍스트
    "sources": [],    # manual / crawl / extracted
    "matrix": None,   # numpy 2D 배열 (N × 1024)
}
```

- 서버 시작 시 `reload_index()` 로 DB에서 임베딩 로드
- FAQ 추가/수정/삭제/승인 시 항상 `reload_index()` 호출
- archived(`_archived_*`) 및 pending 항목 제외

### 3.3 비용 최적화

| 기법 | 절감 효과 |
|------|-----------|
| 즉답 캐시 | LLM 완전 생략 (0원) |
| RAG 검색 | 전체 FAQ 30K→관련 2.5K 토큰 |
| 프롬프트 캐싱 (ephemeral) | 캐시 히트 시 입력 90% 할인 |
| Claude Haiku 4.5 | Sonnet 대비 1/5 비용 |

---

## 4. 주요 글로벌 상태 (app.py)

| 변수 | 타입 | 용도 |
|------|------|------|
| `INDEX` | dict | 인메모리 FAQ 임베딩 인덱스 |
| `_EMBED_LOCK` | threading.Lock | `model.encode()` 직렬화 (thread-safety) |
| `_CRAWL_IN_PROGRESS` | bool | 크롤링 중복 실행 방지 |
| `_AUTO_CRAWL_LAST_TS` | float | 마지막 자동 크롤링 unix timestamp |
| `_QA_STOP_FLAGS` | dict | `batch_id → True` (중지 요청) |
| `_QA_ACTIVE_THREADS` | dict | `batch_id → 스레드` |
| `_QA_RETRY_PROGRESS` | dict | 재분석 진행 상황 |
| `MODEL_CATALOG` | list | 지원 모델 목록 + 단가 |

---

## 5. DB 스키마 요약

> 상세 내용: `docs/project-reference.md`

### 핵심 테이블

| 테이블 | 주요 컬럼 | 용도 |
|--------|-----------|------|
| `faq` | id, question, answer, source, status, embedding | FAQ + 임베딩 |
| `messages` | user_id, role, content, route, search_score, cost | 대화 로그 |
| `usage` | user_id, model, input/output/cache 토큰, cost | 비용 추적 |
| `settings` | key, value | 서버 설정 (key-value) |
| `leads` | user_id, phone, context | 전화번호 리드 |
| `crawl_logs` | run_at, trigger, faq_cnt, embed_cnt, elapsed_sec, status | 크롤링 이력 |
| `synonyms` | word, synonym | 동의어 확장 |
| `qa_analysis` | batch_id, question, counselor_answer, bot_answer, similarity | QA 품질 분석 |
| `qa_analysis_batch` | batch_id, filename, status, pairs_json | 분석 배치 |

### FAQ source 값

| source | 의미 |
|--------|------|
| `manual` | 수동 등록 |
| `crawl` | lomad.co.kr 크롤링 |
| `extracted` | Q&A 자동 추출 (미승인) |
| `_archived_manual` | 수동 삭제된 항목 (RAG 인덱스 보존용) |
| `_archived_crawl` | 크롤링 삭제된 항목 (RAG 인덱스 보존용) |

### FAQ status 값

| status | 의미 |
|--------|------|
| `approved` | RAG/즉답에 사용됨 |
| `pending` | 검토 중 (어떤 경로도 미사용) |

---

## 6. 주요 엔드포인트

### 챗봇 API

| 메서드 | 경로 | 설명 |
|--------|------|------|
| POST | `/skill` | 카카오 오픈빌더 스킬 엔드포인트 |
| POST | `/channeltalk` | 채널톡 웹훅 수신 |
| GET | `/` | 챗봇 테스트 UI |
| GET | `/faq` | 고객용 FAQ 페이지 |
| POST | `/api/chat-name` | 채팅방 이름 설정 |

### 관리자

| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/admin` | 대시보드 |
| GET | `/admin/faq` | FAQ 관리 (4탭) |
| GET | `/admin/settings` | 설정 (4탭 통합) |
| GET | `/admin/history/*` | 상담 이력 |
| GET | `/admin/crawl-logs` | 크롤링 로그 |
| GET | `/admin/crawl-status` | 크롤링 상태 JSON API |
| GET | `/admin/batch-extract` | Q&A 추출 |
| GET | `/admin/qa-analysis` | 품질 분석 |
| GET | `/admin/sync-prices` | 가격 동기화 |
| GET | `/admin/chat-test` | 내장 채팅 테스트 |

### 관리자 → 기존 경로 리다이렉트 (301)

| 기존 경로 | 이동 대상 |
|-----------|-----------|
| `/admin/rag-settings` | `/admin/settings` |
| `/admin/prompt` | `/admin/settings?tab=prompt` |
| `/admin/synonyms/manage` | `/admin/faq?tab=synonyms` |

---

## 7. 설정 키 목록 (settings 테이블)

| 키 | 기본값 | 설명 |
|----|--------|------|
| `system_prompt` | prompt.txt 내용 | Full 모드 프롬프트 |
| `rag_prompt` | prompt_rag.txt 내용 | RAG 모드 프롬프트 |
| `active_model` | claude-haiku-4-5-20251001 | 현재 LLM 모델 |
| `retrieval_mode` | rag | 검색 모드 (rag / full) |
| `instant_cache_enabled` | 1 | 즉답 캐시 ON/OFF |
| `history_turns` | 10 | 대화 기억 턴 수 (2~30) |
| `instant_threshold` | 0.92 | 즉답 캐시 임계값 |
| `rag_threshold` | 0.55 | RAG 진입 임계값 |
| `rag_top_k` | 5 | RAG top-K |
| `cost_limit_threshold` | 0.55 | 비용 한도 즉답 임계값 |
| `daily_cost_limit_krw` | 0 | 일일 비용 한도 (0=무제한) |
| `cost_limit_cooldown_hours` | 1 | 비용 초과 쿨다운 (1~24시간) |
| `auto_crawl_enabled` | 0 | 자동 크롤링 ON/OFF |
| `auto_crawl_offset_hours` | 1 | 크롤링 시작 오프셋 |
| `auto_crawl_interval_hours` | 24 | 크롤링 반복 간격 |
| `usd_to_krw` | 1350 | USD→KRW 환율 |
| `model_prices` | JSON | 모델별 토큰 단가 |
| `web_password` | WEB_PASSWORD .env | 관리자 비밀번호 (해시) |
| `web_password_salt` | 자동 생성 | 비밀번호 salt |

---

## 8. 외부 연동

### 카카오 오픈빌더

- 엔드포인트: `POST /skill`
- 요청 포맷: 카카오 스킬 표준 JSON
- 응답 포맷: `{ "version": "2.0", "template": { "outputs": [...] } }`

### 채널톡

- 엔드포인트: `POST /channeltalk`
- 환경변수: `CT_ACCESS_KEY`, `CT_ACCESS_SECRET`, `CT_WEBHOOK_TOKEN`
- 야간 판단: `CT_NIGHT_START`(18) ~ `CT_NIGHT_END`(9)
- 상담원 답변 후 30분 침묵(`CT_MANAGER_HOLD_SEC = 1800`)

### 직원 알림 웹훅

- 환경변수: `ALERT_WEBHOOK_URL` (잔디/슬랙)
- 트리거: 긴급 키워드(이중결제, 파손 등) / 리드(전화번호) / 중요 표시(priority=2)

---

## 9. 크롤링 동작

### 크롤링 대상 (lomad.co.kr)

- 상품 목록: BEST / NEW / SALE
- 8개 카테고리 (가구, 오디오 등)
- 브랜드별 상품
- 회사 정보 + 할인·이벤트

### 크롤링 데이터 구조

각 상품당: 브랜드, 일시불 가격, 월납입액(12·24·36·48·60개월), 할인율, 상세 링크

### 크롤링 후 처리

1. `faq` 테이블에 source=`crawl` 저장
2. `encode_missing()` 자동 호출 → 임베딩 생성
3. `reload_index()` 호출 → 인메모리 인덱스 갱신
4. `crawl_logs` 테이블에 이력 기록

### 자동 크롤링 스케줄러

- 백그라운드 스레드 (`_auto_crawl_loop`, daemon=True)
- 설정: `auto_crawl_enabled`, `auto_crawl_interval_hours`, `auto_crawl_offset_hours`
- 중복 실행 방지: `_CRAWL_IN_PROGRESS` 플래그

---

## 10. QA 품질 분석 흐름

```
상담 CSV 업로드 (채널톡/카카오 자동 감지)
  → QA 쌍 추출 (고객 질문 + 상담사 답변)
  → 각 쌍에 대해:
      1. 챗봇 answer() 호출 (RAG 검색 포함)
      2. LLM 유사성 판단 (같다/비슷하다/다르다/오류)
  → qa_analysis 테이블 저장
  → 결과 조회: 필터·통계·CSV 다운로드
```

- 병렬 처리: `ThreadPoolExecutor(max_workers=5)`
- 중지/이어가기: `pairs_json` 원본 보존
- 오류 재분석: 개별 또는 일괄
- 비용: 건당 ~$0.0034 (Haiku 4.5)

---

## 11. 보안 구조

| 항목 | 구현 |
|------|------|
| 관리자 인증 | 세션 쿠키 (`session_token`) + DB/env 비밀번호 |
| 비밀번호 저장 | SHA-256 + salt 해싱 (`_hash_password`) |
| 기존 평문 | 로그인 성공 시 자동 해시 마이그레이션 |
| API 키 | `.env` / DB `web_api_key` — 평문 노출 없음 |

---

## 12. 트러블슈팅

| 증상 | 원인 | 해결 |
|------|------|------|
| 기동 후 2분간 응답 없음 | KURE-v1 모델 로드 중 | 정상, healthcheck start_period=120s |
| "database is locked" | 동시 쓰기 충돌 | WAL + busy_timeout=5000 확인 |
| 챗봇 답변 안 됨 | API 키 누락/만료 | `.env`의 `ANTHROPIC_API_KEY` 확인 |
| 임베딩 검색 안 됨 | embedding NULL | 관리자 > 설정 > 임베딩 동기화 |
| 메모리 부족 | KURE-v1 ~2.5GB 상주 | RAM 8GB 권장 |
| 크롤링 안 됨 | lomad.co.kr 구조 변경 | `_do_crawl_inner()` 파싱 로직 점검 |
| 채널톡 이중 응답 | 채널톡 워크플로우 + 우리 봇 동시 응답 | 채널톡 관리자에서 워크플로우 봇 비활성화 |
| meta tensor 오류 | 임베딩 병렬 호출 | `_EMBED_LOCK` 적용 확인 |

---

## 13. 개발 명령어 모음

```bash
# 의존성 설치
pip install -r requirements.txt

# DB 초기화 (최초 1회)
python3 ingest_kakao.py init
python3 ingest_kakao.py faq data/faq.csv

# 임베딩 인덱스 빌드
python3 build_index.py                # 미완료 건만
python3 build_index.py --rebuild      # 전체 재임베딩 (모델 교체 후)
python3 build_index.py --show         # 현재 임베딩 상태 확인

# 개발 서버
python3 -m uvicorn app:app --reload --port 8000

# Docker 배포
docker compose up -d --build

# 로그 확인
docker compose logs -f

# DB 백업 (운영 중에도 안전, WAL 모드)
cp data/chatbot.db data/chatbot.db.bak-$(date +%Y%m%d)
```

---

## 14. 개발 규칙 및 주의사항

### 코드 수정 시

- `app.py` 단일 파일 구조 — 수정 전 대상 함수 위치 파악 필수 (`grep -n "def 함수명"`)
- FAQ 추가·수정·삭제 후 반드시 `reload_index()` 호출 확인
- 임베딩 모델 교체 시 반드시 `build_index.py --rebuild` 실행
- pending FAQ는 RAG/즉답 어떤 경로도 미사용 (승인 후만 적용)

### 비용 주의

- 대량 테스트 전 예상 비용 계산 필수
- QA 품질 분석: 1000건 기준 ~$3.4 발생
- Full 모드는 RAG 모드 대비 10배 이상 비용

### SQLite 동시성

- WAL 모드 + `busy_timeout=5000` 설정
- 동시 40건 처리 지원 (카카오 오픈빌더 기준)
- 쓰기 직렬화: FastAPI 엔드포인트에서 명시적 커밋 사용

### 임베딩 thread-safety

- `model.encode()` 호출은 반드시 `with _EMBED_LOCK:` 내부에서
- `_EMBED_LOCK` 누락 시 meta tensor 에러 발생

---

## 15. 하네스(에이전트 팀) 구조

AI 개발 보조를 위한 Claude Code 에이전트 팀이 구성되어 있습니다.

```
.claude/
  agents/
    architect.md      # 설계·리뷰 에이전트
    implementer.md    # 구현 에이전트
    qa.md             # 테스트·검증 에이전트
    rag-analyst.md    # RAG 파이프라인 분석 에이전트
  skills/
    lomad-orchestrator/
      SKILL.md        # 팀 조율 오케스트레이터
```

복잡한 기능 개발 시 `lomad-orchestrator` 스킬 사용:
- architect → implementer → qa 순서로 파이프라인 실행
- 각 에이전트 결과는 `_workspace_날짜/` 폴더에 저장

---

## 16. 향후 개선 검토 항목

| 항목 | 상태 | 비고 |
|------|------|------|
| dual-path 검색 (원본+확장 양쪽) | 미구현 | 쿼리 확장 한계 보완 |
| 채널톡 이중 메시지 | 채널톡 설정 필요 | 코드 레벨 해결 불가 |
| ko-sroberta 경량 임베딩 모델 | 미검토 | 메모리 부족 환경 대안 |
| 임베딩 모델 업그레이드 | 미검토 | KURE-v1 후속 모델 |
| PostgreSQL 마이그레이션 | 미검토 | 트래픽 급증 시 검토 |

---

## 17. 참고 문서

| 문서 | 내용 |
|------|------|
| [README.md](../README.md) | 프로젝트 개요·빠른 시작 |
| [DEPLOY.md](../DEPLOY.md) | Docker + Caddy/nginx 배포 가이드 |
| [docs/SETUP_MACMINI.md](SETUP_MACMINI.md) | 맥미니 파일 복사 설치 가이드 |
| [docs/project-reference.md](project-reference.md) | DB 스키마·관리자 페이지 상세 레퍼런스 |
| [CHANGELOG.md](../CHANGELOG.md) | 버전별 변경 이력 |
| [PROGRESS.md](../PROGRESS.md) | 세션별 작업 이력 (개발 이어가기용) |

# CLAUDE.md — 로마드(LOMAD) 야간 상담 챗봇

> 공통 규칙(코드 원칙·세션 연속성·문서화·보안)은 `~/.claude/CLAUDE.md`에 있다.
> DB 스키마, 관리자 페이지 구조, 임계값 등 상세 레퍼런스: `docs/project-reference.md`

## 프로젝트 개요

- **프로젝트명**: 로마드(LOMAD) 야간 상담 챗봇
- **한 줄 설명**: 하이엔드 수입 가구·오디오·리빙 BNPL 커머스의 야간 자동 상담 챗봇 (RAG + 프롬프트 캐싱)
- **기술 스택**: Python 3.9 / FastAPI / SQLite(WAL) / Anthropic Claude API / sentence-transformers (KURE-v1)
- **LLM 모델**: Claude Haiku 4.5 (기본, 관리자 페이지에서 변경 가능)
- **임베딩 모델**: nlpai-lab/KURE-v1 (1024차원, 한국어 검색 특화)

### 핵심 디렉터리

```
chatbot-dev/
  app.py              # FastAPI 메인 서버 (~6600줄, 챗봇+관리자+RAG 엔진+QA 분석)
  prompt.txt           # Full 모드용 시스템 프롬프트 ({FAQ} 플레이스홀더 포함)
  prompt_rag.txt       # RAG 모드용 정적 시스템 프롬프트 (역할·정책만, {FAQ} 없음)
  build_index.py       # FAQ 임베딩 인덱스 빌더 (CLI)
  ingest_kakao.py      # DB 초기화 + FAQ CSV 적재 + 카톡 원문 적재 + 마스킹
  data/faq.csv         # FAQ 시드 데이터
  chatbot.db           # SQLite DB (git 미추적)
  .env                 # ANTHROPIC_API_KEY (git 미추적)
```

### 실행 명령어

```bash
pip install -r requirements.txt              # 의존성 설치
python3 ingest_kakao.py init                  # DB 초기화
python3 ingest_kakao.py faq data/faq.csv      # FAQ 적재
python3 build_index.py                        # FAQ 임베딩 빌드 (최초 1회)
python3 -m uvicorn app:app --reload --port 8000  # 개발 서버
python3 build_index.py --rebuild              # 전체 재임베딩 (모델 교체 후)
python3 build_index.py --show                 # 임베딩 상태 확인
```

## 프로젝트 고유 규칙

- **API 비용 주의**: 대량 테스트 전 예상 비용 계산 → 사용자 확인 필수
- **임베딩 모델 교체 시**: 반드시 `build_index.py --rebuild` 실행
- **재기동 시 재인코딩 금지**: `embedding IS NULL`인 FAQ만 경고 출력
- **pending FAQ**: `status='pending'`은 RAG/Full 어느 경로에도 미주입. 승인 후만 사용
- **탭 간 격리**: 삭제해도 RAG 인덱스 미영향. 임베딩 있는 항목은 `_archived_*`로 보관
- **RAG 삭제 = 비파괴**: `embedding=NULL` 처리 (행 보존). 재임베딩으로 복원 가능
- **동시 처리**: `/skill` 핸들러 `run_in_threadpool` 병렬 (동시 40건). SQLite WAL + busy_timeout=5000
- **비용 표시**: 원화 우선 (₩4 ($0.0028)), 환율은 settings `usd_to_krw` 참조
- **대화 기억 턴 수**: settings `history_turns` (기본 10, 범위 2~30). 채팅 메타 라인에 "기억 N턴" 표시
- **일일 비용 한도**: settings `daily_cost_limit_krw` (0=무제한) + `cost_limit_cooldown_hours` (쿨다운). 초과 시 LLM 미호출, FAQ 즉답 또는 안내 메시지. 메타에 누적 비용 + 해제 시간 표시
- **검색 임계값**: settings `instant_threshold`(0.92), `rag_threshold`(0.55), `rag_top_k`(5), `cost_limit_threshold`(0.55). 관리자 설정에서 조절 가능
- **archived FAQ**: `source='_archived_manual'`/`_archived_crawl'`은 RAG 인덱스에서 제외 (`reload_index` 쿼리에 `source NOT LIKE '_archived_%'` 조건)
- **임베딩 모델 thread-safety**: `_EMBED_LOCK`으로 `model.encode()` 직렬화. 병렬 호출 시 meta tensor 에러 방지
- **QA 분석 병렬 처리**: `ThreadPoolExecutor(max_workers=5)` + 백그라운드 스레드. 중지/이어가기 지원. `_QA_STOP_FLAGS`, `_QA_ACTIVE_THREADS`, `_QA_RETRY_PROGRESS` 글로벌 상태 관리
- **batch-extract 3중 중복 체크**: approved INDEX + pending FAQ + 배치 내 중복 (유사도 ≥ 0.9)

## 하네스: 로마드 챗봇

**트리거:** 코드 점검, 리뷰, 분석, 팀 출동 등 개발/운영 관련 작업 요청 시 `lomad-orchestrator` 스킬을 사용하라. 단순 질문은 직접 응답 가능.

**변경 이력:**
| 날짜 | 변경 내용 | 대상 | 사유 |
|------|----------|------|------|
| 2026-08-03 | 초기 구성 | 전체 | 하네스 신규 구축 (architect, rag-analyst, qa 3인 팀) |
| 2026-08-04 | multi-agent-starter 잔여물 제거 | CLAUDE.md, _shared/, _templates/ | 미사용 파일 기반 오케스트레이션 정리 |
| 2026-08-05 | 대화 기억 턴 수, 비용 한도, 토스트 UX, 임계값 설정 | app.py, 문서 | 관리자 설정 확장 |
| 2026-08-06 | 하네스 재구성: claude-main 삭제, implementer 추가 | agents/, orchestrator | 실제 사용 패턴 반영 (architect→implementer→qa 파이프라인) |
| 2026-08-10 | QA 분석 페이지 + CSV 버그 수정 + batch 중복 강화 | app.py | 상담 품질 분석, FAQ CSV 인코딩/에러 처리, 3중 중복 체크 |

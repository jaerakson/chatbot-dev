# Changelog

로마드 야간 상담 챗봇의 주요 변경 이력.
형식: [Keep a Changelog](https://keepachangelog.com/), 버전: [Semantic Versioning](https://semver.org/lang/ko/)

---

## [Unreleased]

---

## [2.5.0] - 2026-08-13

### Added
- **크롤링 탭 실시간 카운트다운**: 다음 크롤링까지 남은 시간을 매초 갱신 ("N시간 M분 S초 후 실행")
- **`GET /admin/crawl-status` JSON API**: `in_progress`, `next_crawl_unix`, `last_result` 반환
- **크롤링 상태 polling**: 30초 주기 (진행 중일 때 5초 fast polling), 완료 시 결과 자동 갱신
- **관리자 페이지 검색 기능**: 대시보드·이력·배치추출 6개 페이지 검색 파라미터 추가
- **패스워드 SHA-256+salt 해싱**: `_hash_password()` / `_verify_password()`, 기존 평문 자동 마이그레이션

### Changed
- 관리자 전면 재구성: `_admin_nav()` 공통 상단 네비, `/admin/settings` 4탭 통합
  - 챗봇 설정 / 크롤링 스케줄 / 프롬프트 / API·보안
- `/admin/rag-settings` → 301 redirect → `/admin/settings`
- `/admin/prompt` → 301 redirect → `/admin/settings?tab=prompt`
- `/admin/synonyms/manage` → 301 redirect → `/admin/faq?tab=synonyms`

### Added (pages)
- `/admin/crawl-logs` 신설: 크롤링 로그 전용 페이지 (페이지네이션 50건, 상태/방식 필터)
- `/admin/faq?tab=synonyms`: 동의어 관리 FAQ 4번째 탭으로 통합

---

## [2.4.0] - 2026-08-10

### Added
- **QA 품질 분석 페이지** (`/admin/qa-analysis`): 상담 이력 기반 Q&A 자동 추출 + 품질 점수
- **batch-extract 3중 중복 체크**: approved INDEX + pending FAQ + 배치 내 유사도 ≥ 0.9
- **ThreadPoolExecutor 병렬 QA 분석** (max_workers=5): 중지/이어가기, `_QA_STOP_FLAGS`, `_QA_RETRY_PROGRESS`

### Fixed
- FAQ CSV 인코딩/에러 처리 버그 수정
- RAG 인덱스 검색 기능 + 검색/페이징 버그 4건

---

## [2.3.0] - 2026-08-05

### Added
- **채널톡 연동 개선**: URL 링크 자동 변환, 야간 시간대 로직 수정
- **쿼리 확장(동의어 기반)**: 검색 품질 향상
- **좋아요 크롤링**: 인기 콘텐츠 우선 수집
- **이력 필터링**: 상담 이력 페이지 날짜/유형 필터

### Changed
- **대화 기억 턴 수** `history_turns` 설정 추가 (기본 10, 범위 2~30)
- **일일 비용 한도** `daily_cost_limit_krw` + `cost_limit_cooldown_hours` 설정
- **토스트 UX**: 관리자 저장 피드백 토스트 메시지
- **검색 임계값** 관리자 설정에서 조절 가능 (`instant_threshold`, `rag_threshold`, `rag_top_k`)

---

## [2.2.0] - 2026-08-03

### Added
- **자동 크롤링 스케줄러**: 백그라운드 스레드, `_CRAWL_IN_PROGRESS`, `_AUTO_CRAWL_LAST_TS`
- **`_do_crawl_inner()` / `_run_crawl_job()` 분리**: 수동/자동 공통 경로
- **임베딩 thread-safety**: `_EMBED_LOCK`으로 `model.encode()` 직렬화
- **SQLite WAL + busy_timeout=5000**: 동시 40건 처리 지원
- **하네스 구축**: architect / implementer / qa 에이전트 팀

---

## [2.1.0] - 이전

### Added
- FastAPI 기반 챗봇 서버 (`/skill` 카카오 오픈빌더 엔드포인트)
- RAG 파이프라인: KURE-v1 임베딩 + 코사인 유사도 검색
- Full / RAG / 즉시답변 3-tier 모드 자동 전환
- 관리자 페이지 기본 구성 (FAQ CRUD, 상담 이력, 비용 현황)
- Docker Compose 배포 + Caddy HTTPS 지원
- 카카오 원문 적재 (`ingest_kakao.py`), FAQ 시드 CSV (`data/faq.csv`)

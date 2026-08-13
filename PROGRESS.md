# PROGRESS.md

## 2026-08-13 (작업 PC: 집) — admin nav 통일 + 채팅테스트 내장 + 버그수정

- 브랜치: main
- 완료:
  1. **admin nav 통일** (`_admin_nav`): 대시보드·FAQ 관리·챗봇 설정·품질 분석·채팅 테스트 5개 항목, 우측 로그아웃 링크
  2. **채팅 테스트 admin 내장** (`GET /admin/chat-test`): 외부 `/` 링크 대신 admin 레이아웃 안에서 동작
  3. **루트 리다이렉트** `GET /` → `/admin` (302), 기존 채팅 UI는 `/chat`으로 이동
  4. **새 상담 이름 표시**: `updateNameLabel()` + sessionStorage 캐시 → 페이지 재진입 시에도 이름 유지
  5. **로그아웃** `GET /logout`: 쿠키 삭제 후 `/login` 리다이렉트, `_AUTH_SKIP` 등록
  6. **`/?id=xxx` 링크 전수 수정** (대시보드·메시지·유저·리드·사용량 등 8곳):
     - "채팅하기" → `/admin/chat-test?id=xxx`
     - user_id 텍스트 링크 → `/admin/user?id=xxx`
  7. **재판매 FAQ 추가** (id=17890): "완납 전 소유권 회사→판매 불가, 완납 후 가능" + 임베딩 완료
- 현재 상태: 구문 OK, 임베딩 완료, 커밋 완료
- 다음 할 일: 서버 재시작 → 인덱스 리로드 확인, "사가지고 팔 수 있어?" 재테스트
- 막힌 점/주의: 서버 재시작 전까지는 신규 FAQ가 RAG에 미반영
- 관련 파일: app.py, chatbot.db(faq id=17890 추가)
- 푸시 여부: 원격 미연결 (로컬 커밋 완료)

## 2026-08-13 (작업 PC: 집) — 크롤링 실시간 카운트다운 + 문서 정비

- 브랜치: main
- 완료:
  1. `_get_next_crawl_unix()` 헬퍼 추가 (unix timestamp 반환, L3360)
  2. `GET /admin/crawl-status` JSON API 신설 (in_progress, next_crawl_unix, last_result)
  3. 크롤링 탭 HTML 동적화: `id` 속성 부여 + JS setInterval 카운트다운 (매초 갱신)
  4. 30초 주기 polling, 진행 중 5초 fast polling, 완료 시 결과 자동 갱신
  5. README.md 전면 재작성 (멀티에이전트 스타터 내용 → 로마드 챗봇 프로젝트)
  6. CHANGELOG.md 프로젝트 실제 이력으로 재작성
- 현재 상태: 커밋 완료 (faadfb9), 문서 업데이트 후 push 예정
- 다음 할 일: 브라우저에서 카운트다운 동작 확인 + `/admin/crawl-status` 응답 확인
- 푸시 여부: 원격 미연결 (로컬 커밋만 완료, 원격 연결 후 push 예정)
- 관련 파일: app.py, README.md, CHANGELOG.md

## 2026-08-13 (작업 PC: 집) — admin 페이징/검색 + 패스워드 해싱

- 브랜치: main
- 완료:
  1. **패스워드 SHA-256+salt 해싱** (Critical 보안)
     - `_hash_password()`, `_verify_password()`, `_is_hashed_password()` 헬퍼 추가
     - `login_submit()`: 해시/평문 양쪽 지원 + 평문 로그인 시 자동 해시 마이그레이션
     - `admin_save_password()`: 새 패스워드 해시 저장, salt를 `web_password_salt` key에 분리 저장
     - 추가 import: `hmac`, `quote_plus`
  2. **6개 admin 페이지 검색 기능 추가**
     - `/admin` 대시보드 — `csearch` 파라미터, 상담목록 user_id/chat_name 필터링
     - `/admin/history/messages` — `search` 파라미터, user_id/content 검색
     - `/admin/history/users` — `search` 파라미터, user_id/chat_name 검색
     - `/admin/history/leads` — `search` 파라미터, user_id/phone/context 검색
     - `/admin/history/usage` — `search` 파라미터, user_id 검색 (요약 테이블은 전체 유지)
     - `/admin/batch-extract/pending` — `search` 파라미터, question/answer 검색
  3. `_search_form()` 공통 검색 폼 헬퍼 추가
  - QA: 21 PASS / 0 FAIL / 1 SKIP (서버 테스트 수동 skip)
- 현재 상태: 구현+검증 완료, 구문 OK
- 다음 할 일: 브라우저에서 검색 동작 확인 + 패스워드 변경 후 재로그인 테스트
- 푸시 여부: 미완료
- 관련 파일: app.py, _workspace/qa_report.md

## 2026-08-13 (작업 PC: 집) — 관리자 페이지 전면 재구성

- 브랜치: main
- 완료: **관리자 페이지 전면 재구성** (app.py 단일 파일)
  - `_admin_nav(active)` 헬퍼 함수 추가 — 모든 admin 페이지 공통 상단 네비
  - `/admin`, `/admin/faq`, `/admin/qa-analysis` 상단에 nav 주입
  - `/admin/faq` — 동의어 4번째 탭 추가 (`?tab=synonyms` or `#synonyms`)
    - 동의어 빌드/추가/삭제/저장 JS 함수 통합
  - `/admin/settings` 신설 — 4탭 통합 페이지 (chatbot/crawl/prompt/api)
    - 챗봇설정: 검색모드, 비용한도, 채널톡시간, 모델, 임계값, 인덱스
    - 크롤링: 스케줄, 수동실행, 최근 로그 3건 + 전체로그 링크
    - 프롬프트: FULL/RAG 모드 textarea (기존 /admin/prompt 통합)
    - API·보안: API키 관리 + 패스워드 변경 (신규)
  - `/admin/rag-settings` → 301 → `/admin/settings`
  - `/admin/prompt` → 301 → `/admin/settings?tab=prompt`
  - `/admin/synonyms/manage` → 301 → `/admin/faq?tab=synonyms`
  - `/admin/crawl-logs` 신설 — 크롤링 로그 전용 페이지 (페이지네이션 50건)
  - `POST /admin/settings/save-password` 신설 — 패스워드 변경
  - `login_submit()` — DB 우선(`web_password` setting), fallback `.env WEB_PASSWORD`
  - 모든 `redirect_with_msg` URL `/admin/rag-settings` → `/admin/settings?tab=*` 교체
- 현재 상태: 구현 완료, 문법 검사 통과 (OK)
- 다음 할 일: 브라우저에서 4탭 렌더링 확인, 301 redirect 확인, 패스워드 변경 테스트
- 푸시 여부: 미완료
- 관련 파일: app.py

## 2026-08-13 (작업 PC: 집)

- 브랜치: main
- 완료: **자동 크롤링 스케줄러** 구현 (app.py)
  - `import asyncio` 추가
  - 전역 변수: `_CRAWL_IN_PROGRESS`, `_AUTO_CRAWL_LAST_TS`
  - `_do_crawl_inner()` 추출 (기존 700줄 admin_faq_crawl_run 내부 로직)
  - `_run_crawl_job()` 래퍼 (try/finally로 _CRAWL_IN_PROGRESS 보장)
  - `admin_faq_crawl_run()` 단순화 (`asyncio.to_thread` 기반, 중복 방지)
  - `encode_missing()` thread-safety: `with _EMBED_LOCK:` 적용
  - `_get_auto_crawl_start_hour()` + `_auto_crawl_loop()` 스케줄러
  - startup에 `threading.Thread(target=_auto_crawl_loop, daemon=True)` 기동
  - `/admin/rag-settings` UI: 자동 크롤링 섹션 추가 (ON/OFF, offset, interval)
  - `POST /admin/settings/save-auto-crawl` 엔드포인트
  - settings 키: `auto_crawl_enabled`, `auto_crawl_offset_hours`, `auto_crawl_interval_hours`, `auto_crawl_last_result`
- 현재 상태: 구현 완료, 검증 완료
  - 문법 검사 통과 (SYNTAX OK)
  - 서버 기동 확인 (HTTP 303)
  - `POST /admin/settings/save-auto-crawl` 동작 확인
  - DB 저장 확인: auto_crawl_enabled=1, offset=1, interval=2
  - `/admin/rag-settings` UI에 자동 크롤링 섹션 4건 렌더링 확인
- 추가 구현: **크롤링 실행 로그 UI** (crawl_logs 테이블 + 크롤링 탭 이력 표시)
  - `crawl_logs` 테이블 신설 (run_at, trigger, faq_cnt, embed_cnt, rag_cnt, elapsed_sec, status, error_msg)
  - `ensure_crawl_logs_table()` startup에서 자동 생성
  - `_do_crawl_inner(trigger)` 파라미터 추가 + 성공/실패 로그 INSERT
  - 수동/자동 크롤링 에러 시 error_msg 로그 기록
  - 크롤링 탭 UI: `<details>` 접기/펼치기로 최근 20건 표시 (시각, 방식배지, FAQ/임베딩/RAG건수, 소요시간, 상태)
  - RAG 반영 건수: `reload_index()` 직후 `len(INDEX["ids"])` 캡처
- 검증: crawl_logs 테이블 생성 확인, UI 렌더링 확인
- 다음 할 일: 수동 크롤링 1회 실행 후 이력 테이블에 기록 확인
- 관련 파일: app.py (L72-73, L226, L2283, L2986-3050, L3590-3595, L3714-3737, L3873-3893)
- 푸시 여부: 미푸시

## 2026-08-11 (작업 PC: 집)

### 채널톡 봇 응답 개선: prefix 롤백 + extra_system 인프라 추가

- 브랜치: main
- 완료:
  - **야간봇 prefix 롤백**: 이전 세션에서 `_ct_handle()`에 추가한 🌙 첫 메시지 안내 prefix 제거
  - **`extra_system` 인프라 추가**: `_call_llm(extra_system=None)` + `answer(extra_system=None)` 파라미터 확장
    - `extra_system`이 있으면 `system_blocks + [텍스트블록]` (원본 리스트 변경 없이 새 리스트)
    - 캐시 미적용 블록으로 추가 (비용 최소화)
  - **연락처 CTA 억제 시도 → 최종 롤백**:
    - 채널톡 UI에서 고객 연락처를 수집하지만, **웹훅 메시지에는 연락처 데이터가 포함되지 않음**
    - 따라서 봇이 연락처를 요청하는 기존 프롬프트 동작이 채널톡에서도 적절함
    - `_ct_handle()`은 단순히 `answer()` 호출 후 `ct_send()` — 기존 동작 유지
- 현재 상태: 구현 완료, 미커밋
- 다음 할 일: 커밋 + 푸시
- 막힌 점/주의:
  - 채널톡 이중 메시지 문제(채널톡 워크플로우 봇 + 우리 봇 동시 응답)는 채널톡 설정(수동)으로 해소 필요 — 코드 레벨 해결 불가
  - `extra_system` 인프라는 남겨둠 — 향후 채널별 시스템 프롬프트 커스터마이징 시 재활용 가능
- 관련 파일: app.py (L703, L736, L1013)
- 푸시 여부: 미푸시

---

## 2026-08-10 20:00 (작업 PC: 집)

### 상담 품질 분석 페이지 + CSV 버그 수정 + batch 중복 강화 + archived 제외
- 브랜치: main
- 완료:
  - **상담 품질 분석 (`/admin/qa-analysis`)**: 상담사 답변 vs 챗봇 답변 비교 분석 페이지 신규 구현
    - CSV 업로드 → QA 쌍 추출 → 챗봇 답변 생성 → LLM 유사성 판단 (같다/비슷하다/다르다/오류)
    - 백그라운드 병렬 처리 (ThreadPoolExecutor 5), 진행바 (JS polling 5초)
    - 중지/이어가기 (pairs_json 원본 보존)
    - 오류 건 개별/일괄 재분석 (백그라운드 + 진행바)
    - 결과 조회: 필터 5종, 통계 카드, 색상 코딩, CSV 다운로드, 배치 삭제
  - **FAQ CSV 업로드 500 에러 수정**: 3개 핸들러(upload/upload-append/rag-upload)에 인코딩 폴백(utf-8-sig→cp949), KeyError 방지(row.get), 전체 try/except 래핑, status 마이그레이션 추가
  - **batch-extract 3중 중복 체크**: approved INDEX + pending FAQ + 배치 내 중복 (유사도 ≥ 0.9), 경로별 중복 건수 표시
  - **archived FAQ RAG 제외**: `reload_index()` + rag_rows + 동기화 검증 + CSV 내보내기 + 인덱스 초기화 — 6곳에 `source NOT LIKE '_archived_%'` 조건 추가
  - **중복 FAQ 4건 삭제**: DB에서 중복 질문 정리
  - **임베딩 모델 thread-safety**: `_EMBED_LOCK`으로 `model.encode()` 직렬화
  - **임베딩 모델 startup 로드**: `get_embed_model()` startup 시 미리 호출 (첫 요청 10초 지연 제거)
- 현재 상태: 구현 + QA 완료, 미커밋
- 다음 할 일: 커밋 + 실서비스 테스트
- 관련 파일: app.py (+1472줄), CLAUDE.md, docs/project-reference.md
- 푸시 여부: 미푸시

---

## 2026-08-07 17:30 (작업 PC: 집)

### 쿼리 확장(방식 B) 구현 + 이력 필터링
- 브랜치: feat/query-expansion
- 완료:
  - **쿼리 확장**: `search_faq()`에 동의어 테이블 기반 쿼리 확장 추가 (방식 A+B 병행 = 방식 C)
    - 예: "앰프 추천해줘" → "앰프 추천해줘 오디오" (동의어 테이블에서 앰프→오디오 매칭)
    - DB 커넥션 try-finally 패턴 + ORDER BY keyword 적용
  - **이력 필터링**: `answer()`에서 RAG 히트 시 이전 "정보 없음" 패턴 답변 제거
    - 동일 질문 반복 시 LLM이 실패 답변 패턴을 학습하는 문제 해결
    - `_fail_patterns` 5개 키워드로 assistant 메시지 필터링
  - **좋아요 크롤링**: `fetch_likes()` + 좋아요 기반 패턴 FAQ (전체/카테고리/브랜드 TOP) — 이전 세션에서 이미 구현 완료 확인
  - **QA 검증**: 7개 항목 PASS, 이슈 4건 (HIGH/CRITICAL 없음)
  - **실측 검증**: "앰프 추천해줘" 원본 0.7169 → 확장 0.7606 (+0.04), 이력 필터링 후 정상 답변 확인
- 현재 상태: 구현 + QA 완료, 미커밋
- 다음 할 일: 커밋 + main 머지 또는 PR
- 막힌 점/주의:
  - LLM이 FAQ 답변 내 상품 구성과 사용자 질문 키워드 불일치 시 "정보 없음"으로 판단하는 한계 존재 (쿼리 확장의 문제 아님, FAQ 상품 구성 이슈)
  - 향후 개선: dual-path 검색 (원본+확장 양쪽 검색 후 높은 쪽 채택) 검토
- 관련 파일: app.py, prompt_rag.txt, docs/ai_analysis/20260807_동의어_방식_비교_검토.md
- 푸시 여부: 미푸시

---

## 2026-08-05 18:30 (작업 PC: 집)

### RAG 임계값 관리자 설정 + 비용 한도 고도화
- 브랜치: main
- 완료:
  - 하드코딩 임계값 4개를 관리자 설정으로 이동 (즉답 0.92, 지식주입 0.55, top_k 5, 비용한도즉답 0.55)
  - `/admin/rag-settings`에 "검색 임계값 설정" 섹션 추가 (4개 input + 용도/범위 안내)
  - 비용 한도 초과 시 메시지 간소화 + 해제 남은 시간 표시
  - 한도 초과 FAQ 즉답 임계값을 RAG_THRESHOLD에서 독립 분리
  - Python 3.9 호환성 버그 수정 (`int | None` → `top_k=None`)
  - 일일 한도 입력 step=100 → step=1 (자유 입력)
  - 하네스 팀: architect 설계 → implementer 구현 → qa PASS → 런타임 PASS
- 현재 상태: 완료
- 관련 파일: app.py
- 푸시 여부: 미푸시

---

## 2026-08-05 18:00 (작업 PC: 집)

### 사용자별 LLM 비용 한도 + 누적 비용 표시
- 브랜치: main
- 완료:
  - 관리자 설정에서 비용 한도(원화) + 쿨다운 시간(1~24시간) 설정
  - 한도 초과 시: RAG score≥0.92이면 FAQ 즉답, 아니면 고정 안내 메시지 (LLM 0원)
  - 쿨다운 방식: "최근 N시간" 비용 기준, 시간 경과로 자동 해제
  - 채팅 메타에 누적 비용 항상 표시 (한도 있으면 "누적 ₩14/₩500 (3%)", 없으면 "누적 ₩14")
  - 한도초과 시 빨강 라벨 표시
  - 0 토큰 usage 기록 (차단 횟수 추적용)
  - 하네스 팀: architect 설계 → implementer 구현 → qa 검증 PASS → 런타임 PASS
- 현재 상태: 완료
- 관련 파일: app.py, CLAUDE.md, docs/project-reference.md
- 푸시 여부: 미푸시

---

## 2026-08-05 16:00 (작업 PC: 집)

### 관리자 페이지 저장/변경 토스트 피드백 UX
- 브랜치: main
- 완료:
  - 모든 관리자 POST(59개) 엔드포인트에 토스트 알림 적용
  - `toast_html()` + `redirect_with_msg()` 공통 헬퍼 추가
  - 13개 GET 관리자 페이지에 토스트 CSS/JS 삽입
  - URL 파라미터 방식 (POST→303 패턴 유지, AJAX 전환 불필요)
  - 성공(초록)/에러(빨강)/정보(파랑) 3색 구분
  - import 순서 버그 수정 (qa 발견 → 수정 → 재검증 PASS)
- 현재 상태: 완료
- 관련 파일: app.py
- 푸시 여부: 미푸시

### 대화 기억 턴 수 설정 + 메타 표시 + 첫 기억 미리보기
- 완료:
  - `HISTORY_TURNS` → settings DB 이동, 관리자 설정에서 조절 (2~30)
  - 채팅 메타 라인에 "기억 N턴 '첫메시지...'" 표시
  - 서버 사이드 입력 검증 + 방어 코드

---

## 2026-08-05 14:20 (작업 PC: 집)

### 대화 기억 턴 수 설정 기능 + 메타데이터 표시
- 브랜치: main
- 완료:
  - `HISTORY_TURNS=10` 하드코딩 → settings DB 이동, 관리자 설정 페이지에서 조절 가능 (2~30)
  - 채팅 응답 메타 라인에 "기억 N턴" 표시 추가
  - 서버 사이드 입력 검증 (int 변환 + 범위 클램핑 + 예외 처리)
  - 하네스 팀 검수: architect 리뷰 (WARNING 2건 수정) + qa 검증 (FAIL 1건 수정)
  - multi-agent-starter 잔여물 정리 (`_shared/`, `_templates/`, CLAUDE.md 상반부 삭제)
- 현재 상태: 완료
- 다음 할 일: 없음 (사용자 지시 대기)
- 관련 파일: app.py, CLAUDE.md, docs/project-reference.md
- 푸시 여부: 미푸시

---

## 2026-08-03 18:30 (작업 PC: 집)

### 3. FAQ 관리 전체 구조 개선 (대규모)
- 브랜치: main
- 완료:
  - **RAG 인덱스 보호 (_archived 구조)**
    - 관리 탭 삭제 시 임베딩 있는 항목은 `_archived_manual`/`_archived_crawl`로 보관 (RAG 유지)
    - 어떤 탭에서 몇 번 삭제해도 RAG 인덱스 영향 없음
    - `_archived` 항목은 관리 탭에 안 보이지만 RAG 검색에 사용됨
  - **RAG 인덱스 삭제 비파괴화**
    - rag-delete, rag-delete-selected, rag-delete-all → `UPDATE SET embedding=NULL` (행 보존)
    - UI 라벨: "삭제"→"제거"/"인덱스 초기화" + "FAQ 원본 보존" 안내
  - **source 라벨 3분류**: 수동(파랑)/크롤링(초록)/추출(보라) — RAG 인덱스 탭 + 검색 테스트
  - **이관 기능 재설계**
    - extracted → "수동 FAQ로 이관" / "크롤링 FAQ로 이관" (중복 질문 스킵, `_normalize_q`)
    - 선택 이관: FAQ 이관 / 크롤링 이관 분리 버튼
    - 복원: _archived_manual → "FAQ 복원" / _archived_crawl → "크롤링 복원" (소스별 분리)
  - **크롤링 후 자동 임베딩**: crawl-run → encode_missing() 자동 호출
  - **재크롤링 중복 제거**: 보관본과 동일 질문 자동 삭제
  - **approve-all source 변환 통일**: 개별/선택/일괄 승인 모두 extracted→manual
  - **edit-approve source 변환 추가**
  - **리다이렉트 탭 일관성**: 모든 엔드포인트가 작업한 탭으로 정확히 복귀 (#manual/#crawl/#rag)
  - **전체 RAG 등록 버튼**: 전체 FAQ 탭에서 미임베딩 건 일괄 임베딩 (0건이면 비활성)
  - **Q&A 추출 페이지 개선**
    - pending 있을 때 "전체 FAQ 등록"/"전체 삭제" 버튼 표시
    - pending 페이지: 체크박스 + 선택 승인/삭제 버튼
  - **manual 개별 삭제 source 필터**: `AND source='manual'` 추가
- 현재 상태: 완료, 전체 테스트 9개 시나리오 + QA 에이전트 ALL PASS
- 다음 할 일: git 저장소 설정 + 커밋
- 관련 파일: `app.py`, `CLAUDE.md`, `PROGRESS.md`
- 푸시 여부: git 미초기화 상태

## 2026-08-03 (작업 PC: 집)

### 1. FAQ 탭 선택 삭제 + 전체 삭제 기능 추가
- 브랜치: main
- 완료:
  - 엔드포인트 3개 추가: `POST /admin/faq/manual-delete-selected`, `POST /admin/faq/manual-delete-all`, `POST /admin/faq/crawl-delete-selected`
  - UI: 수동 FAQ 탭 / 크롤링 FAQ 탭에 체크박스 선택 삭제, 전체 삭제 버튼 추가
  - JS: `submitFormWithChecked` 공통 함수로 dual-form 체크박스 처리
  - 개별 삭제 후 `reload_index()` 호출 추가, `crawl-delete-all`에도 `reload_index()` 추가
- 현재 상태: 완료 (이후 #3에서 삭제 로직 개선됨)
- 관련 파일: `app.py`

### 2. CSV 추가 올리기 기능 추가
- 브랜치: main
- 완료:
  - 엔드포인트 추가: `POST /admin/faq/upload-append`
  - 동작: 기존 FAQ 유지, 질문 텍스트 동일 시 스킵 (중복 방지)
  - UI: "CSV 올리기 (교체)" + "CSV 추가 올리기" 버튼 분리
- 현재 상태: 완료
- 관련 파일: `app.py`

- 푸시 여부: git 미초기화 상태

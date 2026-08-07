# PROGRESS.md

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

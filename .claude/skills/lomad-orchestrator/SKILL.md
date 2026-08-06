---
name: lomad-orchestrator
description: "로마드(LOMAD) 야간 상담 챗봇 프로젝트의 에이전트 팀을 조율하는 오케스트레이터. 코드 점검, 아키텍처 리뷰, RAG 분석, 품질 검증, 기능 개발, 버그 수정, 프롬프트 튜닝 등 모든 개발/운영 작업 시 사용. 후속 작업: 결과 수정, 부분 재실행, 업데이트, 보완, 다시 점검, 이전 결과 개선 요청 시에도 반드시 이 스킬을 사용. '하네스 출동', '팀 출동', '점검해줘', '리뷰해줘', '분석해줘' 등의 표현에도 트리거."
---

# LOMAD Chatbot Orchestrator

로마드 챗봇 프로젝트의 에이전트 팀을 조율하여 개발/점검/운영 작업을 수행하는 통합 스킬.

## 실행 모드: 에이전트 팀

## 에이전트 구성

| 팀원 | 역할 | 초점 | 출력 |
|------|------|------|------|
| architect | 아키텍처/설계 전문가 | 코드 구조, DB, API, 보안, 기능 기획 | `_workspace/architect_report.md` |
| implementer | 구현 전문가 | 코드 작성/수정, UI, 버그 수정 | app.py 직접 수정 |
| qa | 품질 검증 전문가 | 코드 품질, 엣지 케이스, UI/UX, 런타임 테스트 | `_workspace/qa_report.md` |
| rag-analyst | RAG 파이프라인 전문가 (필요 시) | 임베딩, 검색, 프롬프트, 비용 | `_workspace/rag_report.md` |

## 프로젝트 컨텍스트

- **메인 코드**: `app.py` (~4500줄, FastAPI 서버 + 관리자 UI + RAG 엔진)
- **프롬프트**: `prompt.txt` (Full 모드), `prompt_rag.txt` (RAG 모드)
- **DB**: `chatbot.db` (SQLite WAL) — faq, messages, usage, leads, settings 테이블
- **임베딩**: KURE-v1 (1024차원), 인메모리 numpy 검색
- **CLI 도구**: `build_index.py`, `ingest_kakao.py`, `ask_test.py`
- **CLAUDE.md**: 프로젝트 규칙 및 아키텍처 문서

## 워크플로우

### Phase 0: 컨텍스트 확인

1. `_workspace/` 존재 여부 확인
2. 실행 모드 결정:
   - `_workspace/` 미존재 → **초기 실행**. Phase 1 진행
   - `_workspace/` 존재 + 부분 수정 요청 → **부분 재실행**. 해당 에이전트만 재호출
   - `_workspace/` 존재 + 새 작업 → **새 실행**. `_workspace/`를 `_workspace_{날짜}/`로 이동 후 Phase 1

### Phase 1: 작업 분석

1. 사용자 요청 분석 — 점검/개발/수정/분석 중 어떤 유형인지 파악
2. `_workspace/` 생성
3. 작업 유형별 팀원 할당 결정:
   - **전체 점검**: architect + qa 병렬 투입 (rag-analyst는 RAG 관련 시에만)
   - **기능 개발**: architect(설계) → implementer(구현) → qa(검증)
   - **RAG 관련**: rag-analyst 중심 + qa 지원
   - **버그 수정**: architect(조사) 또는 qa(재현) → implementer(수정) → qa(검증)

### Phase 2: 팀 구성

TeamCreate로 팀을 구성한다. 모든 팀원은 `model: "opus"` 사용.

팀원 프롬프트에 반드시 포함할 정보:
- 프로젝트 루트 경로
- 분석 대상 파일 목록
- CLAUDE.md 참조 지시
- 해당 에이전트 정의 파일(`.claude/agents/{name}.md`) 읽기 지시
- 산출물 저장 경로

### Phase 3: 병렬 분석/작업

팀원들이 자체 조율하며 작업 수행:

**팀원 간 통신 규칙:**
- architect → implementer: 설계 보고서 전달
- architect → qa: 보안/구조 이슈 공유
- implementer → qa: 구현 완료 후 검증 요청
- qa → implementer: 버그 발견 시 수정 요청
- 모든 팀원: 작업 완료 시 리더에게 보고

**산출물 저장:**
| 팀원 | 출력 경로 |
|------|----------|
| architect | `_workspace/architect_report.md` |
| implementer | app.py 직접 수정 (변경 요약을 리더에게 보고) |
| qa | `_workspace/qa_report.md` |
| rag-analyst | `_workspace/rag_report.md` |

### Phase 4: 통합 보고

1. 각 팀원의 보고서를 읽어 통합
2. 발견 사항을 심각도별로 정렬:
   - **Critical**: 즉시 수정 필요 (보안 취약점, 데이터 손실 위험, 동작 오류)
   - **Warning**: 개선 권장 (성능, 유지보수성, 잠재 위험)
   - **Info**: 참고 사항 (코드 스타일, 소소한 개선)
3. 통합 보고서를 `_workspace/final_report.md`에 저장
4. 사용자에게 핵심 발견 사항 요약 보고

## 에러 핸들링

- 팀원 응답 없음: 30초 대기 후 해당 팀원 없이 진행, 보고서에 누락 명시
- 상충 의견: 양쪽 근거를 병기하고 사용자에게 판단 요청
- 파일 읽기 실패: 해당 영역을 "미분석"으로 표기

## 테스트 시나리오

### 정상 흐름: 기능 개발
1. 사용자: "비용 한도 기능 추가해줘"
2. architect 설계 → implementer 구현 → qa 검증
3. FAIL 발견 시 → implementer 재수정 → qa 재검증
4. 통합 보고서 → 사용자에게 요약

### 정상 흐름: 버그 수정
1. 사용자: "검색 페이징 버그 수정해줘"
2. architect 전수 조사 → implementer 수정 → qa 검증
3. 통합 보고서 → 사용자에게 요약

### 에러 흐름: 부분 실패
1. implementer가 구문 오류 생성
2. qa가 FAIL 보고 → implementer 재수정
3. 통합 보고서에 "재수정 1회" 표기

# 로마드(LOMAD) 챗봇 — 프로젝트 레퍼런스

> CLAUDE.md에서 분리된 상세 레퍼런스. 필요할 때 참조용으로 읽는다.

---

## 아키텍처

### 응답 흐름 (RAG 모드)

```
사용자 발화 → 전처리 (긴급 키워드 · 전화번호 리드 감지)
  → KURE-v1 임베딩 검색 (인메모리 numpy, <500ms)
    → score ≥ 0.92 + 단독 질문 → 즉답 캐시 (LLM 생략, 0원)
    → score ≥ 0.55 → 관련 FAQ top 3~5건 주입 → Claude Haiku (프롬프트 캐싱)
    → score < 0.55 → 폴백 ("확인 후 안내") → Claude Haiku
  → JSON 파싱 (reply, priority, emergency)
  → 응답 + 메트릭스 기록 (route, score, 응답시간, 비용)
```

### 검색 모드 (settings: retrieval_mode)

| 모드 | 동작 | 비용 (호출당) |
|------|------|------------|
| `rag` (기본) | 임베딩 검색 → 관련 FAQ만 주입 | ~₩3 |
| `full` | 전체 FAQ를 프롬프트에 주입 (기존 방식) | ~₩35 |

### 비용 최적화 스택

| 기술 | 효과 |
|------|------|
| 프롬프트 캐싱 (ephemeral) | 입력 토큰 90% 할인 (캐시 히트 시) |
| RAG 검색 | 30K tok → ~2.5K tok (관련 FAQ만 주입) |
| 즉답 캐시 | LLM 호출 생략 (score ≥ 0.92, 0원) |
| Haiku 4.5 | Sonnet 대비 1/5 비용 |

---

## DB 스키마

### faq
| 컬럼 | 타입 | 설명 |
|------|------|------|
| id | INTEGER PK | |
| question | TEXT | 질문 |
| answer | TEXT | 답변 |
| active | INTEGER | 1=사용, 0=미사용 |
| source | TEXT | manual / crawl / extracted / _archived_manual / _archived_crawl |
| status | TEXT | approved / pending (pending은 응답에 미사용) |
| embedding | BLOB | KURE-v1 벡터 (float32, 1024차원) |

### messages
| 컬럼 | 타입 | 설명 |
|------|------|------|
| id, user_id, role, content, priority, created_at | | 기본 대화 로그 |
| route | TEXT | instant / rag / full / fallback / emergency / error |
| search_score | REAL | 임베딩 검색 1위 점수 |
| search_hits | INTEGER | 임계값 이상 검색 결과 수 |
| search_ms, llm_ms, total_ms | INTEGER | 응답 시간 (밀리초) |

### usage
| 컬럼 | 타입 | 설명 |
|------|------|------|
| id, user_id, model, input_tokens, output_tokens, created_at | | 기본 |
| cache_write_tokens | INTEGER | 프롬프트 캐시 쓰기 토큰 |
| cache_read_tokens | INTEGER | 프롬프트 캐시 읽기 토큰 |

### settings (key-value)
주요 키: `system_prompt`, `rag_prompt`, `active_model`, `retrieval_mode`, `instant_cache_enabled`, `history_turns` (대화 기억 턴 수, 기본 10, 범위 2~30), `daily_cost_limit_krw` (일일 비용 한도, 원화, 0=무제한), `cost_limit_cooldown_hours` (쿨다운 시간, 1~24, 기본 1), `instant_threshold` (즉답 캐시, 기본 0.92), `rag_threshold` (지식 주입, 기본 0.55), `rag_top_k` (검색 최대 건수, 기본 5), `cost_limit_threshold` (비용 한도 즉답, 기본 0.55), `crawl_faq_enabled`, `model_prices` (JSON), `usd_to_krw`, `last_crawl_time`, `last_crawl_stats`, `chat_name:<user_id>` (채팅방 이름)

### qa_analysis
| 컬럼 | 타입 | 설명 |
|------|------|------|
| id | INTEGER PK | |
| batch_id | TEXT | 배치 ID (qa_analysis_batch 참조) |
| channel | TEXT | kakao / channeltalk |
| customer_name | TEXT | 고객명 (마스킹) |
| question | TEXT | 고객 질문 |
| counselor_answer | TEXT | 상담사 답변 |
| bot_answer | TEXT | 챗봇 답변 |
| similarity | TEXT | same / similar / different / error |
| similarity_reason | TEXT | LLM 판단 근거 |
| search_score | REAL | RAG 검색 유사도 |
| route | TEXT | rag / instant / fallback / error |
| cost_usd | REAL | 건당 비용 |

### qa_analysis_batch
| 컬럼 | 타입 | 설명 |
|------|------|------|
| batch_id | TEXT PK | UUID 12자리 |
| filename | TEXT | 업로드 CSV 파일명 |
| channel | TEXT | 자동 감지된 채널 |
| total_pairs | INTEGER | 추출된 QA 쌍 수 |
| processed | INTEGER | 처리 완료 건수 |
| status | TEXT | pending / running / done / stopped / error |
| stats_json | TEXT | 완료 통계 JSON |
| pairs_json | TEXT | 원본 QA 쌍 (이어가기용) |
| retry_total | INTEGER | 재분석 대상 건수 |
| retry_processed | INTEGER | 재분석 완료 건수 |

### leads, raw_messages
리드(전화번호 수집), 카톡 원문 저장.

---

## 관리자 페이지 구조

### 대시보드 (`/admin`)
- 요약 카드: 질문 수, 고객 수, 리드 수, 중요 표시, LLM 호출, 토큰, 비용 (모두 클릭 → 상세)
- 리드 테이블 + 상담 목록 (고객별 비용 포함, 페이징, 방 이름 표시 + 편집)
- 링크: FAQ 관리 / 프롬프트 / 가격 동기화 / RAG 설정 / Q&A 추출 / 품질 분석

### FAQ 관리 (`/admin/faq`) — 3탭 구조
- **RAG 인덱스 탭**: 임베딩 완료되어 검색에 사용되는 FAQ 목록 (source 무관)
  - source 라벨 3분류: 수동(파랑) / 크롤링(초록) / 추출(보라)
  - 인덱스 초기화 (embedding=NULL, FAQ 원본 보존)
  - 선택/전체 제거 (embedding=NULL)
  - 검색 테스트, RAG CSV 다운로드/업로드
  - 이관 버튼: extracted → 수동 FAQ / 크롤링 FAQ (중복 질문 스킵)
  - 복원 버튼: _archived_manual → 전체 FAQ / _archived_crawl → 크롤링 FAQ (소스별 분리)
  - 전체 RAG 등록: 미임베딩 FAQ 일괄 임베딩
- **전체 FAQ 탭**: 수동 등록 FAQ (source='manual')
  - 추가, 수정, 삭제, 검색, 필터, CSV 내려받기/올리기(교체/추가)
  - 전체 RAG 등록 (미임베딩 건수 표시, 0건이면 비활성)
  - 삭제 시 임베딩 있는 항목은 _archived_manual로 보관 (RAG 유지)
- **크롤링 FAQ 탭**: lomad.co.kr 크롤링 FAQ (source='crawl')
  - 크롤링 실행 (자동 임베딩 포함), ON/OFF 토글, FAQ이전(→수동), 전체 삭제
  - 삭제 시 임베딩 있는 항목은 _archived_crawl로 보관 (RAG 유지)
  - 재크롤링 시 보관본과 동일 질문은 자동 중복 제거
  - 크롤링 대상: BEST/NEW/SALE + 8개 카테고리 + 브랜드 + 회사정보 + 할인/이벤트
  - 각 상품: 브랜드, 일시불 가격, 월납입액(12~60개월), 할인율, 상세 링크

### 프롬프트 관리 (`/admin/prompt`)
- 시스템 프롬프트 편집 (DB + prompt.txt 동기화)
- 모델 선택 (Haiku 4.5 / Sonnet 4.5 / Sonnet 5) + 모델별 예상 비용 카드

### RAG 설정 (`/admin/rag-settings`)
- 검색 모드: RAG / Full 전환
- 즉답 캐시 ON/OFF
- 대화 기억 턴 수 (2~30, 기본 10) — 채팅 시 LLM에 전달할 최근 대화 수
- 일일 비용 한도 (원화, 0=무제한) + 쿨다운 시간 (1~24시간) — 초과 시 FAQ 즉답 또는 안내 메시지
- 검색 임계값 설정: 즉답 캐시(0.92), 지식 주입(0.55), Top-K(5), 비용 한도 즉답(0.55) — 각각 독립 조절
- 인덱스 상태 (건수, 임계값)
- FAQ 전체 재임베딩 버튼
- 임베딩 동기화 버튼 (미완료 건만)

### 가격 동기화 (`/admin/sync-prices`)
- Anthropic 단가 조회 (LLM 파싱 → diff → 관리자 확인 후 적용)
- 환율 조회 (무료 API → 확인 후 적용)
- 수동 입력 폼 (폴백)

### Q&A 추출 (`/admin/batch-extract`)
- 상담 원본 CSV 업로드 (카카오/채널톡 자동 감지)
- AI Q&A 추출 → 3중 중복 필터(≥0.9: approved INDEX + pending FAQ + 배치 내) → pending 등록
- pending 검토: 개별 승인/수정후승인/삭제 + 선택 승인/삭제 + 일괄 승인/삭제
- 승인 시 extracted→manual 자동 변환 (개별/선택/일괄 모두 통일)
- 추출 메인 페이지에서 바로 "전체 FAQ 등록" / "전체 삭제" 가능

### 품질 분석 (`/admin/qa-analysis`)
- 상담사 답변 vs 챗봇 답변 비교 분석
- CSV 업로드 (채널톡/카카오 자동 감지) → QA 쌍 추출 → 챗봇 답변 생성 → LLM 유사성 판단
- 유사성 3단계: 같다(same) / 비슷하다(similar) / 다르다(different) + 오류(error)
- **백그라운드 병렬 처리**: ThreadPoolExecutor(5) — 1000건 기준 ~7분 (기존 ~50분)
- **진행률 바**: JS polling (5초 간격), 실시간 건수/퍼센트 업데이트
- **중지/이어가기**: pairs_json 원본 보존 → 미처리 건부터 재개
- **오류 재분석**: 개별 1건 재분석 + 오류 전체 일괄 재분석 (백그라운드 + 진행바)
- **결과 조회**: 필터(전체/같다/비슷하다/다르다/오류), 통계 카드, 색상 코딩, CSV 다운로드
- **배치 삭제**: running 상태 제외, confirm 포함
- 비용: 건당 ~$0.0034 (Haiku 4.5), 예상 비용 JS 사전 표시

### 히스토리 상세 (`/admin/history/*`)
- 전체 메시지, 상담 고객, 리드, 중요 표시, LLM 사용량 — 각각 상세 + 삭제 + 페이징 + CSV
- 고객별 사용량 상세 (호출수, 토큰, 비용 카드 + 채팅 보기)

### 공통 UX
- 모든 관리자 페이지에 **토스트 알림** 적용 — 저장/변경/삭제 시 3초간 결과 메시지 표시
  - 성공: 초록, 에러: 빨강, 정보: 파랑
  - URL 파라미터 방식 (`?msg=...&msg_type=success`), `history.replaceState`로 자동 정리
  - 헬퍼: `toast_html()` (CSS/JS), `redirect_with_msg()` (리다이렉트+메시지)

### 고객용 페이지
- `/` — 채팅 테스트 UI (타이핑 인디케이터, 링크 활성화, 응답 메트릭스 표시 (기억 턴 수 포함), 방 이름 지정)
- `/faq` — 고객용 FAQ 페이지 (아코디언, 검색)

---

## 임계값 설정

| 용도 | 값 | 위치 |
|------|---|------|
| 즉답 캐시 | ≥ 0.92 | app.py `INSTANT_THRESHOLD` |
| 지식 주입 | ≥ 0.55 | app.py `RAG_THRESHOLD` |
| 중복 필터 (Q&A 추출) | ≥ 0.9 | batch-extract 로직 |
| 검색 결과 최대 | 5건 | app.py `RAG_TOP_K` |

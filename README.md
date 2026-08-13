# 로마드(LOMAD) 야간 상담 챗봇

하이엔드 수입 가구·오디오·리빙 BNPL 커머스의 야간 자동 상담 챗봇.
RAG + 프롬프트 캐싱 기반으로 카카오 오픈빌더와 연동되어 운영됩니다.

---

## 기술 스택

| 항목 | 내용 |
|------|------|
| 언어 | Python 3.9 |
| 웹 프레임워크 | FastAPI |
| DB | SQLite (WAL 모드) |
| LLM | Anthropic Claude (기본: Haiku 4.5, 관리자에서 변경 가능) |
| 임베딩 | nlpai-lab/KURE-v1 (1024차원, 한국어 특화) |
| 배포 | Docker Compose |

---

## 주요 기능

- **RAG 기반 FAQ 검색**: 유사도 임계값 기반 즉시답변 / RAG / Full 모드 자동 전환
- **카카오 오픈빌더 연동**: `/skill` 엔드포인트, 야간 시간대 자동 감지
- **자동 크롤링 스케줄러**: lomad.co.kr FAQ 자동 수집 + 임베딩, 반복 간격 설정 가능
- **쿼리 확장**: 동의어 기반 검색 품질 향상
- **QA 품질 분석**: 상담 이력 기반 자동 Q&A 추출 + 품질 점수화
- **관리자 페이지**: FAQ 관리(수동/크롤링/RAG/동의어), 설정(챗봇/크롤링/프롬프트/API), 상담이력, 크롤링로그
- **비용 관리**: 일일 비용 한도(KRW), 쿨다운, 실시간 비용 표시
- **보안**: SHA-256+salt 패스워드 해싱, API 키 관리

---

## 디렉터리 구조

```
chatbot-dev/
  app.py              # FastAPI 메인 서버 (챗봇 + 관리자 + RAG 엔진 + QA 분석)
  prompt.txt          # Full 모드 시스템 프롬프트 ({FAQ} 플레이스홀더)
  prompt_rag.txt      # RAG 모드 시스템 프롬프트
  build_index.py      # FAQ 임베딩 인덱스 빌더 (CLI)
  ingest_kakao.py     # DB 초기화 + FAQ CSV 적재 + 카톡 원문 적재
  data/faq.csv        # FAQ 시드 데이터
  chatbot.db          # SQLite DB (git 미추적)
  .env                # ANTHROPIC_API_KEY 등 (git 미추적)
  Dockerfile
  docker-compose.yml
  DEPLOY.md           # 배포 가이드 (Docker, Caddy/nginx, 카카오 연동)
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

- 챗봇: `http://localhost:8000/`
- 관리자: `http://localhost:8000/admin`

---

## 배포

Docker Compose 기반 배포는 [DEPLOY.md](./DEPLOY.md) 참고.

```bash
cp .env.example .env   # ANTHROPIC_API_KEY 입력
docker compose up -d --build
```

---

## 관리자 페이지 구조

| URL | 기능 |
|-----|------|
| `/admin` | 대시보드 (최근 상담, 비용 현황) |
| `/admin/faq` | FAQ 관리 — 수동/크롤링/RAG/동의어 4탭 |
| `/admin/settings` | 설정 — 챗봇/크롤링/프롬프트/API·보안 4탭 |
| `/admin/history/*` | 상담 이력 (메시지/유저/리드/사용량) |
| `/admin/crawl-logs` | 크롤링 실행 로그 (전체, 페이지네이션) |
| `/admin/batch-extract` | Q&A 자동 추출 (pending 검토) |
| `/admin/qa-analysis` | 상담 품질 분석 |
| `/admin/sync-prices` | 가격 동기화 |

---

## 주요 설정값 (관리자 > 설정)

| 설정 | 기본값 | 설명 |
|------|--------|------|
| `instant_threshold` | 0.92 | 즉시 답변 유사도 임계값 |
| `rag_threshold` | 0.55 | RAG 모드 진입 임계값 |
| `rag_top_k` | 5 | RAG 검색 상위 K건 |
| `history_turns` | 10 | 대화 기억 턴 수 (2~30) |
| `daily_cost_limit_krw` | 0 | 일일 비용 한도 KRW (0=무제한) |
| `auto_crawl_enabled` | 0 | 자동 크롤링 ON/OFF |

---

## 라이선스

비공개 — 로마드 내부 운영용.

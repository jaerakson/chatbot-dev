# -*- coding: utf-8 -*-
"""로마드(LOMAD) 야간 상담 챗봇 — 로컬 테스트 서버.

실행:
  1) 이 폴더에 .env 파일을 만들고 한 줄 입력:  ANTHROPIC_API_KEY=sk-ant-...
  2) python3 -m uvicorn app:app --reload --port 8000

테스트:
  브라우저: http://localhost:8000  (채팅 화면)
  curl -X POST http://localhost:8000/skill -H "Content-Type: application/json" \
       -d '{"userRequest":{"utterance":"BNPL이 뭐예요?","user":{"id":"test-1"}}}'

/skill 엔드포인트는 카카오 오픈빌더 스킬과 동일한 JSON 형식을 사용하므로,
나중에 ngrok으로 노출해 오픈빌더에 등록하면 코드 수정 없이 실제 카톡에 연결된다.
"""
import asyncio
import datetime
import json
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import anthropic
import hashlib
import hmac
import numpy as np
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse, JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

# .env 파일에서 환경변수 로드 (app.py와 같은 폴더의 .env)
load_dotenv()
if not os.environ.get("ANTHROPIC_API_KEY"):
    print("[정보] ANTHROPIC_API_KEY가 .env에 없습니다. DB 암호화 저장 키를 사용합니다.")

# Fernet 암호화 초기화 — DB에 저장되는 API 키 암호화용
_FERNET_KEY = os.environ.get("FERNET_KEY", "")
if not _FERNET_KEY:
    _FERNET_KEY = Fernet.generate_key().decode()
    print(f"[경고] FERNET_KEY가 없습니다. .env에 아래 줄을 추가하세요:\nFERNET_KEY={_FERNET_KEY}")
_fernet = Fernet(_FERNET_KEY.encode() if isinstance(_FERNET_KEY, str) else _FERNET_KEY)

def encrypt_value(val: str) -> str:
    return _fernet.encrypt(val.encode()).decode()

def decrypt_value(val: str) -> str:
    return _fernet.decrypt(val.encode()).decode()

DB = os.environ.get("DB_PATH", "chatbot.db")
HISTORY_TURNS_DEFAULT = 10  # 유저별로 기억할 최근 대화 수 (기본값, 관리자 설정에서 변경 가능)
_DEFAULT_USD_TO_KRW = 1400

# 기본 모델 카탈로그 (DB에 값이 없을 때 시드용)
MODEL_CATALOG = [
    ("Haiku 4.5 (빠름/저렴)",   "claude-haiku-4-5-20251001", 0.80,  4.0,  "속도 우선, FAQ 즉답에 적합"),
    ("Sonnet 4.5 (균형)",       "claude-sonnet-4-5-20250514", 3.0, 15.0, "품질·속도 균형"),
    ("Sonnet 5 (고품질)",       "claude-sonnet-5",            3.0, 15.0, "높은 품질, 복잡한 상담에 적합"),
]
_DEFAULT_PRICES = {m[1]: (m[2], m[3]) for m in MODEL_CATALOG}
DEFAULT_MODEL = "claude-haiku-4-5-20251001"

# ── QA 분석 백그라운드 상태 ──
_QA_STOP_FLAGS = {}        # batch_id -> True면 중지 요청
_QA_ACTIVE_THREADS = {}    # batch_id -> 실행 중 스레드
_QA_RETRY_PROGRESS = {}    # batch_id -> {"total": N, "done": M} (재분석 진행)
_QA_LOCK = threading.Lock()  # 위 dict들에 대한 동시 접근 보호
_EMBED_LOCK = threading.Lock()  # 임베딩 모델 동시 접근 보호
_CRAWL_IN_PROGRESS = False      # 크롤링 중복 실행 방지
_AUTO_CRAWL_LAST_TS = 0.0       # 마지막 자동 크롤링 unix timestamp

def get_usd_to_krw() -> float:
    """DB에서 환율을 읽는다. 없으면 기본값."""
    con = db()
    row = con.execute("SELECT value FROM settings WHERE key='usd_to_krw'").fetchone()
    con.close()
    return float(row[0]) if row else _DEFAULT_USD_TO_KRW


def get_active_model() -> str:
    """DB settings에서 선택된 모델을 읽는다. 없으면 기본값."""
    con = db()
    row = con.execute("SELECT value FROM settings WHERE key='active_model'").fetchone()
    con.close()
    return row[0] if row else DEFAULT_MODEL

def get_model_prices(model_id: str):
    """DB settings에서 모델 단가를 읽는다. 없으면 기본값."""
    con = db()
    row = con.execute("SELECT value FROM settings WHERE key='model_prices'").fetchone()
    con.close()
    if row:
        try:
            prices = json.loads(row[0])
            if model_id in prices:
                return tuple(prices[model_id])
        except (json.JSONDecodeError, TypeError):
            pass
    return _DEFAULT_PRICES.get(model_id, _DEFAULT_PRICES[DEFAULT_MODEL])

def calc_cost(model: str, in_tok: int, out_tok: int, cache_write: int = 0, cache_read: int = 0) -> float:
    """캐시 토큰을 반영한 정확한 비용(USD) 계산."""
    pin, pout = get_model_prices(model)
    return (
        in_tok / 1_000_000 * pin
        + cache_write / 1_000_000 * pin * 1.25  # 캐시 쓰기 25% 할증
        + cache_read / 1_000_000 * pin * 0.1     # 캐시 읽기 90% 할인
        + out_tok / 1_000_000 * pout
    )

app = FastAPI(title="로마드 야간 상담 챗봇 (로컬)")

# ── 웹 접근 인증 ──────────────────────────────────────────────────
import secrets as _secrets
WEB_PASSWORD    = os.environ.get("WEB_PASSWORD", "")
_SESSION_TOKEN  = _secrets.token_hex(32)   # 서버 재시작 시 갱신
_SESSION_COOKIE = "lomad_auth"
_AUTH_SKIP      = {"/login", "/logout", "/channeltalk", "/skill"}

class _AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if not WEB_PASSWORD:
            return await call_next(request)
        if request.url.path in _AUTH_SKIP:
            return await call_next(request)
        if request.cookies.get(_SESSION_COOKIE) == _SESSION_TOKEN:
            return await call_next(request)
        return RedirectResponse(f"/login?next={request.url.path}", status_code=303)

app.add_middleware(_AuthMiddleware)


@app.get("/login")
async def login_page(next: str = "/"):
    return HTMLResponse(f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>로마드 — 로그인</title>
<style>
 *{{box-sizing:border-box;margin:0;padding:0}}
 body{{font-family:sans-serif;background:#b2c7da;display:flex;align-items:center;justify-content:center;min-height:100vh}}
 .card{{background:#fff;border-radius:12px;padding:40px 36px;width:320px;box-shadow:0 4px 20px rgba(0,0,0,.15)}}
 h2{{color:#1f3a5f;margin-bottom:24px;font-size:20px;text-align:center}}
 input{{width:100%;padding:10px 12px;border:1px solid #bbb;border-radius:6px;font-size:15px;margin-bottom:16px}}
 button{{width:100%;padding:11px;background:#1f3a5f;color:#fff;border:none;border-radius:6px;font-size:15px;cursor:pointer}}
 .err{{color:#c0392b;font-size:13px;margin-bottom:12px;text-align:center}}
</style></head><body>
<div class="card">
 <h2>🔒 로마드 관리</h2>
 <form method="post" action="/login">
  <input type="hidden" name="next" value="{next}">
  <input type="password" name="password" placeholder="비밀번호" autofocus autocomplete="current-password">
  <button type="submit">로그인</button>
 </form>
</div>
</body></html>""")


@app.post("/login")
async def login_submit(request: Request):
    form = await request.form()
    pwd      = form.get("password", "")
    next_url = form.get("next") or "/"
    if not next_url.startswith("/"):
        next_url = "/"
    stored_pw = get_setting("web_password") or WEB_PASSWORD
    salt = get_setting("web_password_salt") or ""
    authenticated = False
    if _is_hashed_password(stored_pw) and salt:
        authenticated = _verify_password(pwd, stored_pw, salt)
    else:
        authenticated = (pwd == stored_pw)
        if authenticated and stored_pw:
            new_hash, new_salt = _hash_password(pwd)
            set_setting("web_password", new_hash)
            set_setting("web_password_salt", new_salt)
    if authenticated:
        resp = RedirectResponse(next_url, status_code=303)
        resp.set_cookie(_SESSION_COOKIE, _SESSION_TOKEN,
                        max_age=86400 * 7, httponly=True, samesite="lax")
        return resp
    return HTMLResponse(f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>로마드 — 로그인</title>
<style>
 *{{box-sizing:border-box;margin:0;padding:0}}
 body{{font-family:sans-serif;background:#b2c7da;display:flex;align-items:center;justify-content:center;min-height:100vh}}
 .card{{background:#fff;border-radius:12px;padding:40px 36px;width:320px;box-shadow:0 4px 20px rgba(0,0,0,.15)}}
 h2{{color:#1f3a5f;margin-bottom:24px;font-size:20px;text-align:center}}
 input{{width:100%;padding:10px 12px;border:1px solid #bbb;border-radius:6px;font-size:15px;margin-bottom:16px}}
 button{{width:100%;padding:11px;background:#1f3a5f;color:#fff;border:none;border-radius:6px;font-size:15px;cursor:pointer}}
 .err{{color:#c0392b;font-size:13px;margin-bottom:12px;text-align:center}}
</style></head><body>
<div class="card">
 <h2>🔒 로마드 관리</h2>
 <p class="err">비밀번호가 틀렸습니다.</p>
 <form method="post" action="/login">
  <input type="hidden" name="next" value="{next_url}">
  <input type="password" name="password" placeholder="비밀번호" autofocus autocomplete="current-password">
  <button type="submit">로그인</button>
 </form>
</div>
</body></html>""", status_code=401)


@app.get("/logout")
async def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(_SESSION_COOKIE)
    return resp


@app.on_event("startup")
async def startup_load_index():
    """서버 기동 시 FAG 임베딩 인덱스 + 임베딩 모델 로드."""
    reload_index()
    get_embed_model()  # 임베딩 모델 미리 로드 (첫 요청 지연 방지)
    # .env의 ANTHROPIC_API_KEY가 있고 DB에 아직 없으면 자동 이전
    env_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if env_key and not get_setting("anthropic_api_key_enc"):
        set_setting("anthropic_api_key_enc", encrypt_value(env_key))
        print("[정보] ANTHROPIC_API_KEY를 DB에 암호화 저장했습니다. .env에서 제거해도 됩니다.")
    # 임베딩 없는 FAQ가 있으면 경고
    con = db()
    try:
        missing = con.execute(
            "SELECT COUNT(*) FROM faq WHERE active=1 AND embedding IS NULL"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        missing = 0
    # usage 테이블 retrieval_mode 컬럼 마이그레이션
    try:
        con.execute("SELECT retrieval_mode FROM usage LIMIT 1")
    except sqlite3.OperationalError:
        try:
            con.execute("ALTER TABLE usage ADD COLUMN retrieval_mode TEXT")
            con.commit()
            print("[DB] usage 테이블에 retrieval_mode 컬럼 추가 완료")
        except sqlite3.OperationalError:
            pass
    con.close()
    if missing:
        print(f"[경고] 임베딩 미완료 FAQ {missing}건 — python3 build_index.py 실행 필요")
    ensure_crawl_logs_table()
    # DB에 저장된 마지막 크롤링 타임스탬프 복원 (재시작 후에도 스케줄 유지)
    try:
        _db_ts = get_setting("auto_crawl_last_ts") or ""
        if _db_ts:
            global _AUTO_CRAWL_LAST_TS
            _AUTO_CRAWL_LAST_TS = float(_db_ts)
    except (ValueError, TypeError):
        pass
    threading.Thread(target=_auto_crawl_loop, daemon=True, name="auto-crawl").start()


@app.on_event("startup")
async def _cleanup_stale_qa_batches():
    """서버 재시작 시 running 상태로 남은 QA 분석 배치를 stopped으로 변경."""
    try:
        con = db()
        con.execute(
            "UPDATE qa_analysis_batch SET status='stopped' WHERE status='running'"
        )
        con.commit()
        con.close()
    except Exception:
        pass


def get_api_key() -> str:
    """DB 우선(복호화), 없으면 환경변수 fallback."""
    enc = get_setting("anthropic_api_key_enc")
    if enc:
        try:
            return decrypt_value(enc)
        except Exception:
            pass
    return os.environ.get("ANTHROPIC_API_KEY", "")


_client = None
_client_key_hash = ""

def get_client():
    """Claude 클라이언트 — 키 변경 감지 시 재생성, 같으면 캐시 재사용."""
    global _client, _client_key_hash
    key = get_api_key()
    key_hash = hashlib.sha256(key.encode()).hexdigest()[:16]
    if _client is None or _client_key_hash != key_hash:
        _client = anthropic.Anthropic(api_key=key, timeout=30.0)
        _client_key_hash = key_hash
    return _client

PHONE_RE = re.compile(r"01[016789][-\s.]?\d{3,4}[-\s.]?\d{4}")
EMERGENCY_WORDS = ["이중 결제", "이중결제", "결제 오류", "파손", "깨져", "부서져", "법적 조치", "소비자원", "고소", "신고"]
EMERGENCY_REPLY = (
    "불편을 드려 정말 죄송합니다. 해당 건은 긴급 확인이 필요한 사항입니다.\n"
    "담당자에게 즉시 전달하여 영업시간 시작과 동시에 연락드리겠습니다.\n"
    "연락받으실 전화번호를 남겨주시면 더 빠르게 처리해 드릴 수 있습니다."
)
COST_LIMIT_REPLY = (
    "자세한 상담이 필요하시면 연락처를 남겨주시면 "
    "영업시간에 세일즈매니저가 바로 연락드리겠습니다."
)

# ── DB 헬퍼 ──────────────────────────────────────────────────────
def db():
    con = sqlite3.connect(DB)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    return con

def auto_backup(reason: str = "") -> str:
    """파괴적 작업 전 DB 자동 백업. 백업 파일명 반환."""
    import shutil
    from datetime import datetime
    backup_dir = os.path.join(os.path.dirname(DB) or ".", "backups")
    os.makedirs(backup_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_name = f"chatbot-{ts}.db"
    backup_path = os.path.join(backup_dir, backup_name)
    shutil.copy2(DB, backup_path)
    tag = f" ({reason})" if reason else ""
    print(f"[자동 백업{tag}] {backup_path}")
    return backup_name

# ── RAG 엔진 ─────────────────────────────────────────────────────
EMBED_MODEL_NAME = "nlpai-lab/KURE-v1"
INSTANT_THRESHOLD = 0.92   # 즉답 캐시 임계값
RAG_THRESHOLD = 0.55       # 지식 주입 임계값
RAG_TOP_K = 5              # 검색 결과 최대 건수

def get_instant_threshold() -> float:
    return float(get_setting("instant_threshold", str(INSTANT_THRESHOLD)))

def get_rag_threshold() -> float:
    return float(get_setting("rag_threshold", str(RAG_THRESHOLD)))

def get_rag_top_k() -> int:
    return int(get_setting("rag_top_k", str(RAG_TOP_K)))

def get_cost_limit_threshold() -> float:
    return float(get_setting("cost_limit_threshold", str(RAG_THRESHOLD)))

_embed_model = None
INDEX = {"ids": [], "questions": [], "answers": [], "sources": [], "matrix": None}

def get_embed_model():
    """임베딩 모델 지연 로드 — 서버 기동 시 1회."""
    global _embed_model
    if _embed_model is None:
        t0 = time.time()
        print(f"[RAG] 임베딩 모델 로드 시작: {EMBED_MODEL_NAME}")
        from sentence_transformers import SentenceTransformer
        _embed_model = SentenceTransformer(EMBED_MODEL_NAME)
        print(f"[RAG] 임베딩 모델 로드 완료: {time.time() - t0:.1f}초")
    return _embed_model

def reload_index():
    """DB에서 임베딩이 있는 active FAQ를 인메모리 인덱스에 로드."""
    con = db()
    try:
        rows = con.execute(
            "SELECT id, question, answer, source, embedding FROM faq "
            "WHERE active=1 AND (status='approved' OR status IS NULL) AND embedding IS NOT NULL "
            "AND source NOT LIKE '_archived_%'"
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    con.close()

    if not rows:
        INDEX["ids"], INDEX["questions"], INDEX["answers"], INDEX["sources"] = [], [], [], []
        INDEX["matrix"] = None
        print("[RAG] 인덱스: 0건 (임베딩 없음)")
        return

    INDEX["ids"] = [r[0] for r in rows]
    INDEX["questions"] = [r[1] for r in rows]
    INDEX["answers"] = [r[2] for r in rows]
    INDEX["sources"] = [r[3] for r in rows]
    INDEX["matrix"] = np.vstack([
        np.frombuffer(r[4], dtype=np.float32) for r in rows
    ])
    print(f"[RAG] 인덱스 로드: {len(rows)}건 ({INDEX['matrix'].shape})")

def encode_missing() -> tuple:
    """embedding IS NULL인 active FAQ를 배치 인코딩. (처리 건수, 소요 초) 반환."""
    con = db()
    try:
        rows = con.execute(
            "SELECT id, question FROM faq WHERE active=1 AND embedding IS NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        con.close()
        return 0, 0.0
    con.close()
    if not rows:
        return 0, 0.0
    t0 = time.time()
    model = get_embed_model()
    texts = [f"passage: {q}" for _, q in rows]
    with _EMBED_LOCK:
        vecs = model.encode(texts, normalize_embeddings=True, batch_size=32)
    con = db()
    for (fid, _), v in zip(rows, vecs):
        con.execute("UPDATE faq SET embedding=? WHERE id=?", (v.astype(np.float32).tobytes(), fid))
    con.commit()
    con.close()
    elapsed = time.time() - t0
    print(f"[RAG/encode_missing] {len(rows)}건 임베딩 · {elapsed:.1f}초")
    return len(rows), elapsed

def embed_single(question: str) -> bytes:
    """단일 FAQ 질문을 임베딩 → bytes 반환."""
    model = get_embed_model()
    vec = model.encode([f"passage: {question}"], normalize_embeddings=True)[0]
    return vec.astype(np.float32).tobytes()

def search_faq(utterance: str, top_k=None):
    """발화를 임베딩 검색 → [(score, faq_id, question, answer, source), ...] 반환."""
    _rag_threshold = get_rag_threshold()
    if top_k is None:
        top_k = get_rag_top_k()
    if INDEX["matrix"] is None or len(INDEX["ids"]) == 0:
        return []

    # ── 쿼리 확장: 동의어 테이블에서 카테고리명 추가 ──
    expanded = utterance
    try:
        con = db()
        try:
            syn_rows = con.execute("SELECT keyword, synonyms FROM synonyms ORDER BY keyword").fetchall()
        finally:
            con.close()
        for keyword, synonyms in syn_rows:
            for syn in synonyms.split():
                if syn in utterance:
                    expanded = f"{utterance} {keyword}"
                    break
            if expanded != utterance:
                break
    except Exception:
        pass  # 동의어 테이블 없어도 정상 동작

    model = get_embed_model()
    with _EMBED_LOCK:
        q_vec = model.encode([f"query: {expanded}"], normalize_embeddings=True)[0]
    scores = INDEX["matrix"] @ q_vec  # 코사인 유사도
    top_idx = np.argsort(scores)[::-1][:top_k]
    results = []
    for i in top_idx:
        s = float(scores[i])
        if s < _rag_threshold * 0.5:  # 너무 낮은 건 제외
            break
        results.append((
            s, INDEX["ids"][i], INDEX["questions"][i],
            INDEX["answers"][i], INDEX["sources"][i],
        ))
    return results

def get_setting(key: str, default: str = "") -> str:
    con = db()
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    con.close()
    return row[0] if row else default

def set_setting(key: str, value: str):
    con = db()
    con.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, datetime('now','localtime')) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value),
    )
    con.commit()
    con.close()

PER_PAGE = 20  # 페이지당 항목 수

# ── 토스트 알림 공통 컴포넌트 ──────────────────────────────────────
def toast_html():
    """모든 관리자 페이지 </body> 앞에 삽입할 토스트 CSS + JS."""
    return """
<style>
.toast-container{position:fixed;top:24px;right:24px;z-index:9999;display:flex;flex-direction:column;gap:8px}
.toast{padding:12px 20px;border-radius:8px;color:#fff;font-size:14px;font-weight:500;
  box-shadow:0 4px 12px rgba(0,0,0,.15);opacity:0;transform:translateX(100%);
  transition:all .3s ease}
.toast.show{opacity:1;transform:translateX(0)}
.toast.hide{opacity:0;transform:translateX(100%)}
.toast-success{background:#27ae60}
.toast-error{background:#c0392b}
.toast-info{background:#2980b9}
</style>
<div class="toast-container" id="toastContainer"></div>
<script>
(function(){
  var params=new URLSearchParams(location.search);
  var msg=params.get('msg');
  var msgType=params.get('msg_type')||'success';
  if(msg){
    params.delete('msg'); params.delete('msg_type');
    var clean=location.pathname+(params.toString()?'?'+params.toString():'')+location.hash;
    history.replaceState(null,'',clean);
    showToast(decodeURIComponent(msg), msgType);
  }
})();
function showToast(text, type){
  type=type||'success';
  var el=document.createElement('div');
  el.className='toast toast-'+type;
  el.textContent=text;
  document.getElementById('toastContainer').appendChild(el);
  requestAnimationFrame(function(){el.classList.add('show')});
  setTimeout(function(){
    el.classList.add('hide');
    setTimeout(function(){el.remove()},300);
  },3000);
}
</script>"""

from urllib.parse import urlencode, urlparse, parse_qs, urlunparse, quote, quote_plus

def redirect_with_msg(url: str, msg: str, msg_type: str = "success") -> RedirectResponse:
    """리다이렉트 URL에 토스트 메시지 파라미터를 추가."""
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    params["msg"] = [msg]
    params["msg_type"] = [msg_type]
    fragment = parsed.fragment
    new_query = urlencode(params, doseq=True)
    new_url = urlunparse(parsed._replace(query=new_query, fragment=fragment))
    return RedirectResponse(new_url, status_code=303)

def _hash_password(password: str, salt: str = None):
    """패스워드를 SHA-256+salt로 해싱. (hash_hex, salt_hex) 반환."""
    if salt is None:
        salt = _secrets.token_hex(16)
    h = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
    return h, salt

def _verify_password(password: str, stored_hash: str, salt: str) -> bool:
    """입력 패스워드가 저장된 해시와 일치하는지 검증 (타이밍 공격 방지)."""
    h = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
    return hmac.compare_digest(h, stored_hash)

def _is_hashed_password(value: str) -> bool:
    """64자 소문자 hex이면 해시된 것으로 간주 (SHA-256 출력)."""
    if not value or len(value) != 64:
        return False
    return all(c in '0123456789abcdef' for c in value.lower())

def paginate(items, page, per_page=PER_PAGE, base_url="", param_name="page", url_hash=""):
    """리스트를 페이징하고 네비게이션 HTML을 반환"""
    total = len(items)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    start = (page - 1) * per_page
    paged = items[start:start + per_page]

    if total_pages <= 1:
        return paged, ""

    sep = "&" if "?" in base_url else "?"
    nav_parts = []
    if page > 1:
        nav_parts.append(f'<a href="{base_url}{sep}{param_name}={page-1}{url_hash}">&laquo; 이전</a>')
    for p in range(1, total_pages + 1):
        if abs(p - page) <= 3 or p == 1 or p == total_pages:
            if p == page:
                nav_parts.append(f'<b style="padding:4px 8px;background:#1f3a5f;color:#fff;border-radius:4px">{p}</b>')
            else:
                nav_parts.append(f'<a href="{base_url}{sep}{param_name}={p}{url_hash}" style="padding:4px 8px">{p}</a>')
        elif nav_parts and nav_parts[-1] != "...":
            nav_parts.append("...")
    if page < total_pages:
        nav_parts.append(f'<a href="{base_url}{sep}{param_name}={page+1}{url_hash}">다음 &raquo;</a>')

    nav_html = (
        f'<div style="text-align:center;margin:16px 0;font-size:13px">'
        f'<span style="color:#888;margin-right:12px">{total}건 중 {start+1}~{min(start+per_page, total)}</span>'
        f'{" ".join(nav_parts)}</div>'
    )
    return paged, nav_html

def _admin_nav(active: str = "") -> str:
    """모든 admin 페이지 상단 공통 네비게이션 HTML."""
    items = [
        ("dashboard", "/admin",            "대시보드"),
        ("faq",       "/admin/faq",        "FAQ 관리"),
        ("settings",  "/admin/settings",   "챗봇 설정"),
        ("analysis",  "/admin/qa-analysis","품질 분석"),
        ("chat",      "/admin/chat-test",  "채팅 테스트"),
    ]
    links = ""
    for key, url, label in items:
        if active == key:
            style = "font-weight:bold;color:#1f3a5f;text-decoration:none;margin-right:16px"
        elif key == "chat":
            style = "color:#2456a6;text-decoration:none;margin-right:16px;opacity:0.7"
        else:
            style = "color:#2456a6;text-decoration:none;margin-right:16px"
        links += f'<a href="{url}" style="{style}">{label}</a>'
    logout_link = '<a href="/logout" style="color:#c0392b;text-decoration:none;font-size:12px">로그아웃</a>'
    return (
        f'<div style="border-bottom:2px solid #dde3e9;padding:10px 0;margin-bottom:20px;'
        f'display:flex;justify-content:space-between;align-items:center">'
        f'<div>{links}</div><div>{logout_link}</div></div>'
    )

def _search_form(action_url: str, q: str, placeholder: str = "검색어 입력", param_name: str = "search") -> str:
    esc_q = _html.escape(q)
    reset = f'<a href="{action_url}" style="padding:6px 10px;color:#666;font-size:13px;text-decoration:none">초기화</a>' if q else ''
    return (
        f'<form method="get" action="{action_url}" style="display:inline-flex;gap:6px;margin-bottom:12px;align-items:center">'
        f'<input type="text" name="{param_name}" value="{esc_q}" placeholder="{placeholder}"'
        f' style="padding:6px 10px;border:1px solid #bbb;border-radius:5px;font-size:13px;width:220px">'
        f'<button type="submit" style="padding:6px 14px;background:#1f3a5f;color:#fff;border:none;border-radius:5px;cursor:pointer;font-size:13px">검색</button>'
        f'{reset}</form>'
    )

def load_faq_text() -> str:
    con = db()
    try:
        manual = con.execute(
            "SELECT question, answer FROM faq WHERE active=1 AND (status='approved' OR status IS NULL) AND source='manual'"
        ).fetchall()
        # 크롤링 FAQ on/off 확인
        crawl_on = con.execute(
            "SELECT value FROM settings WHERE key='crawl_faq_enabled'"
        ).fetchone()
        crawl_enabled = crawl_on and crawl_on[0] == "1"
        crawl = con.execute(
            "SELECT question, answer FROM faq WHERE active=1 AND (status='approved' OR status IS NULL) AND source='crawl'"
        ).fetchall() if crawl_enabled else []
    except sqlite3.OperationalError:
        manual = con.execute("SELECT question, answer FROM faq").fetchall()
        crawl = []
    con.close()
    parts = []
    if manual:
        parts.append("\n".join(f"Q: {q}\nA: {a}\n" for q, a in manual))
    if crawl:
        parts.append("## 참고 정보 (홈페이지)\n아래는 홈페이지에서 수집한 참고 정보입니다. 위 표준답변에 해당 내용이 없을 때만 활용하세요.\n")
        parts.append("\n".join(f"Q: {q}\nA: {a}\n" for q, a in crawl))
    return "\n".join(parts)

def get_history(user_id: str):
    try:
        history_turns = max(2, min(30, int(get_setting("history_turns", str(HISTORY_TURNS_DEFAULT)))))
    except (ValueError, TypeError):
        history_turns = HISTORY_TURNS_DEFAULT
    con = db()
    rows = con.execute(
        "SELECT role, content FROM messages WHERE user_id=? ORDER BY id DESC LIMIT ?",
        (user_id, history_turns),
    ).fetchall()
    con.close()
    return [{"role": r, "content": c} for r, c in reversed(rows)]

def save_message(user_id: str, role: str, content: str, priority: str = None,
                  route: str = None, search_score: float = None, search_hits: int = None,
                  search_ms: int = None, llm_ms: int = None, total_ms: int = None):
    con = db()
    con.execute(
        "INSERT INTO messages (user_id, role, content, priority, route, search_score, search_hits, search_ms, llm_ms, total_ms) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (user_id, role, content, priority, route, search_score, search_hits, search_ms, llm_ms, total_ms),
    )
    con.commit()
    con.close()

def save_usage(user_id: str, model: str, in_tok: int, out_tok: int,
               cache_write: int = 0, cache_read: int = 0, retrieval_mode: str = None):
    con = db()
    con.execute(
        """CREATE TABLE IF NOT EXISTS usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, model TEXT,
            input_tokens INTEGER, output_tokens INTEGER,
            cache_write_tokens INTEGER DEFAULT 0, cache_read_tokens INTEGER DEFAULT 0,
            retrieval_mode TEXT,
            created_at TEXT DEFAULT (datetime('now','localtime')))"""
    )
    con.execute("CREATE INDEX IF NOT EXISTS idx_usage_user_date ON usage(user_id, created_at)")
    # 캐시 컬럼이 없는 구버전 테이블 호환
    try:
        con.execute("SELECT cache_write_tokens FROM usage LIMIT 1")
    except sqlite3.OperationalError:
        con.execute("ALTER TABLE usage ADD COLUMN cache_write_tokens INTEGER DEFAULT 0")
        con.execute("ALTER TABLE usage ADD COLUMN cache_read_tokens INTEGER DEFAULT 0")
        con.commit()
    # retrieval_mode 컬럼이 없는 구버전 테이블 호환
    try:
        con.execute("SELECT retrieval_mode FROM usage LIMIT 1")
    except sqlite3.OperationalError:
        con.execute("ALTER TABLE usage ADD COLUMN retrieval_mode TEXT")
        con.commit()
    con.execute(
        "INSERT INTO usage (user_id, model, input_tokens, output_tokens, cache_write_tokens, cache_read_tokens, retrieval_mode) VALUES (?,?,?,?,?,?,?)",
        (user_id, model, in_tok, out_tok, cache_write, cache_read, retrieval_mode),
    )
    con.commit()
    con.close()

def _cost_limit_boundary() -> str:
    """현재 시각에서 쿨다운 시간만큼 뺀 경계 시각을 반환."""
    try:
        hours = max(1, min(24, int(get_setting("cost_limit_cooldown_hours", "1"))))
    except (ValueError, TypeError):
        hours = 1
    boundary = datetime.datetime.now() - datetime.timedelta(hours=hours)
    return boundary.strftime("%Y-%m-%d %H:%M:%S")

def get_user_daily_cost(user_id: str) -> float:
    """user_id의 최근 N시간 누적 비용(USD)을 반환한다. 쿨다운 시간 기준."""
    boundary = _cost_limit_boundary()
    con = db()
    rows = con.execute(
        "SELECT model, SUM(input_tokens), SUM(output_tokens),"
        " COALESCE(SUM(cache_write_tokens),0), COALESCE(SUM(cache_read_tokens),0)"
        " FROM usage WHERE user_id=? AND created_at >= ? GROUP BY model",
        (user_id, boundary),
    ).fetchall()
    con.close()
    total = 0.0
    for model, in_t, out_t, cw, cr in rows:
        total += calc_cost(model, in_t or 0, out_t or 0, cw, cr)
    return total

def get_cost_limit_remaining_min(user_id: str) -> int:
    """한도 초과 시 가장 오래된 usage가 쿨다운 윈도우를 벗어나기까지 남은 분."""
    try:
        hours = max(1, min(24, int(get_setting("cost_limit_cooldown_hours", "1"))))
    except (ValueError, TypeError):
        hours = 1
    boundary = _cost_limit_boundary()
    con = db()
    row = con.execute(
        "SELECT MIN(created_at) FROM usage WHERE user_id=? AND created_at >= ?",
        (user_id, boundary),
    ).fetchone()
    con.close()
    if not row or not row[0]:
        return hours * 60
    earliest = datetime.datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
    expire_at = earliest + datetime.timedelta(hours=hours)
    remaining = (expire_at - datetime.datetime.now()).total_seconds() / 60
    return max(1, int(remaining))

def save_lead(user_id: str, phone: str, context: str):
    con = db()
    con.execute(
        "INSERT INTO leads (user_id, phone, context) VALUES (?,?,?)",
        (user_id, phone, context),
    )
    con.commit()
    con.close()

def notify_staff(kind: str, user_id: str, detail: str):
    """ALERT_WEBHOOK_URL 설정 시 웹훅 POST(잔디/슬랙 겸용), 미설정 시 콘솔 출력."""
    msg = f"[{kind}] user={user_id}\n{detail}"
    print(f"\n{'='*50}\n{msg}\n{'='*50}\n")
    webhook_url = os.environ.get("ALERT_WEBHOOK_URL")
    if webhook_url:
        import urllib.request as _ur
        try:
            # 슬랙/잔디 겸용 JSON: 슬랙은 "text", 잔디는 "body"
            payload = json.dumps({"text": msg, "body": msg}).encode("utf-8")
            req = _ur.Request(webhook_url, data=payload,
                              headers={"Content-Type": "application/json"})
            _ur.urlopen(req, timeout=5)
        except Exception as e:
            print(f"[웹훅 오류] {e}")

# ── 핵심 응답 로직 ───────────────────────────────────────────────
_DEFAULT_PROMPT = open("prompt.txt", encoding="utf-8").read()
_RAG_PROMPT = open("prompt_rag.txt", encoding="utf-8").read() if os.path.exists("prompt_rag.txt") else _DEFAULT_PROMPT

def load_system_prompt() -> str:
    """DB settings에서 시스템 프롬프트를 읽는다. full 모드용 ({FAQ} 포함 버전)."""
    con = db()
    con.execute(
        "CREATE TABLE IF NOT EXISTS settings "
        "(key TEXT PRIMARY KEY, value TEXT NOT NULL, "
        "updated_at TEXT DEFAULT (datetime('now','localtime')))"
    )
    row = con.execute("SELECT value FROM settings WHERE key='system_prompt'").fetchone()
    if row:
        con.close()
        return row[0]
    con.execute("INSERT INTO settings (key, value) VALUES ('system_prompt', ?)", (_DEFAULT_PROMPT,))
    con.commit()
    con.close()
    return _DEFAULT_PROMPT

def ensure_synonyms_table():
    """synonyms 테이블이 없으면 자동 생성 (구버전 DB 호환)."""
    con = db()
    con.execute(
        "CREATE TABLE IF NOT EXISTS synonyms ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "keyword TEXT NOT NULL UNIQUE, "
        "synonyms TEXT NOT NULL, "
        "updated_at TEXT DEFAULT (datetime('now','localtime')))"
    )
    con.commit()
    con.close()

def ensure_crawl_logs_table():
    """crawl_logs 테이블이 없으면 생성."""
    con = db()
    con.execute("""CREATE TABLE IF NOT EXISTS crawl_logs (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        run_at      TEXT NOT NULL,
        trigger     TEXT NOT NULL DEFAULT 'manual',
        faq_cnt     INTEGER DEFAULT 0,
        embed_cnt   INTEGER DEFAULT 0,
        rag_cnt     INTEGER DEFAULT 0,
        elapsed_sec REAL DEFAULT 0,
        status      TEXT NOT NULL DEFAULT 'success',
        error_msg   TEXT
    )""")
    con.commit()
    con.close()

def load_rag_prompt() -> str:
    """RAG 모드용 정적 프롬프트 (역할·정책만, {FAQ} 없음)."""
    con = db()
    row = con.execute("SELECT value FROM settings WHERE key='rag_prompt'").fetchone()
    if row:
        con.close()
        return row[0]
    # 최초: prompt_rag.txt 시드
    con.execute(
        "INSERT OR IGNORE INTO settings (key, value) VALUES ('rag_prompt', ?)",
        (_RAG_PROMPT,),
    )
    con.commit()
    con.close()
    return _RAG_PROMPT

def _call_llm(active_model, system_blocks, messages, user_id, retrieval_mode=None, extra_system=None):
    """Claude API 호출 + usage 저장. (resp, raw_text, llm_ms) 반환."""
    if extra_system:
        system_blocks = system_blocks + [{"type": "text", "text": extra_system}]
    t0 = time.time()
    resp = get_client().messages.create(
        model=active_model, max_tokens=1024,
        system=system_blocks,
        messages=messages,
    )
    llm_ms = int((time.time() - t0) * 1000)
    text_blocks = [b.text for b in resp.content if getattr(b, "type", None) == "text"]
    if not text_blocks:
        raise ValueError(f"응답에 텍스트 블록이 없습니다: {[getattr(b, 'type', '?') for b in resp.content]}")
    raw = text_blocks[0].strip()
    save_usage(user_id, active_model,
        resp.usage.input_tokens, resp.usage.output_tokens,
        getattr(resp.usage, "cache_creation_input_tokens", 0),
        getattr(resp.usage, "cache_read_input_tokens", 0),
        retrieval_mode=retrieval_mode)
    return resp, raw, llm_ms

def _parse_llm_json(raw):
    """LLM JSON 응답 파싱 → (reply, priority, emergency)."""
    reply, priority, emergency = raw, "low", False
    try:
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        data = json.loads(m.group()) if m else {}
        reply = data.get("reply", raw)
        priority = data.get("priority", "low")
        emergency = bool(data.get("emergency", False))
    except (json.JSONDecodeError, AttributeError):
        pass
    return reply, priority, emergency

def answer(user_id: str, utterance: str, mode_override: str = None, extra_system: str = None) -> dict:
    """챗봇 응답 생성. dict 반환: {"reply", "route", "search_score", "search_hits", "search_ms", "llm_ms", "total_ms", "retrieval_mode"}"""
    t_start = time.time()
    route = "full"
    search_score, search_hits, search_ms, llm_ms = 0.0, 0, 0, 0
    history_turns = int(get_setting("history_turns", str(HISTORY_TURNS_DEFAULT)))
    history_preview = ""

    # ① 긴급 감지 1차
    if any(w in utterance for w in EMERGENCY_WORDS):
        notify_staff("긴급", user_id, f"긴급 에스컬레이션: {utterance}")
        total_ms = int((time.time() - t_start) * 1000)
        save_message(user_id, "user", utterance)
        save_message(user_id, "assistant", EMERGENCY_REPLY, "high",
                     route="emergency", total_ms=total_ms)
        return {"reply": EMERGENCY_REPLY, "route": "emergency", "search_score": 0,
                "search_hits": 0, "search_ms": 0, "llm_ms": 0, "total_ms": total_ms, "cost_usd": 0,
                "cost_daily_krw": 0.0, "cost_limit_krw": 0,
                "retrieval_mode": "emergency", "history_turns": history_turns, "history_preview": history_preview}

    # ② 전화번호 감지
    phone_match = PHONE_RE.search(utterance)
    if phone_match:
        save_lead(user_id, phone_match.group(), utterance)
        notify_staff("리드", user_id, f"전화번호 남김: {phone_match.group()}\n내용: {utterance}")

    # ③ 비용 한도 체크
    cost_limit_krw = int(get_setting("daily_cost_limit_krw", "0"))
    daily_cost_usd = get_user_daily_cost(user_id)
    daily_cost_krw = daily_cost_usd * get_usd_to_krw()

    if cost_limit_krw > 0 and daily_cost_krw >= cost_limit_krw:
            # 한도 초과 — RAG 즉답 시도
            cost_remaining_min = get_cost_limit_remaining_min(user_id)
            search_score_cl, search_ms_cl = 0.0, 0
            if INDEX["matrix"] is not None:
                t_search = time.time()
                results = search_faq(utterance)
                search_ms_cl = int((time.time() - t_search) * 1000)
                search_score_cl = results[0][0] if results else 0.0

                if search_score_cl >= get_cost_limit_threshold() and results:
                    reply = results[0][3]
                    route = "cost_limit_instant"
                    total_ms = int((time.time() - t_start) * 1000)
                    save_message(user_id, "user", utterance)
                    save_message(user_id, "assistant", reply, "low",
                                 route=route, search_score=search_score_cl,
                                 search_hits=1, search_ms=search_ms_cl,
                                 llm_ms=0, total_ms=total_ms)
                    save_usage(user_id, "cost-limit-instant", 0, 0,
                               retrieval_mode="cost_limit")
                    return {"reply": reply, "route": route,
                            "search_score": search_score_cl,
                            "search_hits": 1, "search_ms": search_ms_cl,
                            "llm_ms": 0, "total_ms": total_ms,
                            "cost_usd": 0,
                            "cost_daily_krw": daily_cost_krw,
                            "cost_limit_krw": cost_limit_krw,
                            "cost_remaining_min": cost_remaining_min,
                            "retrieval_mode": "cost_limit",
                            "history_turns": history_turns,
                            "history_preview": history_preview}

            # 즉답 불가 — 고정 안내 메시지 반환
            route = "cost_limit"
            total_ms = int((time.time() - t_start) * 1000)
            save_message(user_id, "user", utterance)
            save_message(user_id, "assistant", COST_LIMIT_REPLY, "low",
                         route=route, search_ms=search_ms_cl,
                         llm_ms=0, total_ms=total_ms)
            save_usage(user_id, "cost-limit", 0, 0,
                       retrieval_mode="cost_limit")
            return {"reply": COST_LIMIT_REPLY, "route": route,
                    "search_score": search_score_cl,
                    "search_hits": 0, "search_ms": search_ms_cl,
                    "llm_ms": 0, "total_ms": total_ms,
                    "cost_usd": 0,
                    "cost_daily_krw": daily_cost_krw,
                    "cost_limit_krw": cost_limit_krw,
                    "cost_remaining_min": cost_remaining_min,
                    "retrieval_mode": "cost_limit",
                    "history_turns": history_turns,
                    "history_preview": history_preview}

    retrieval_mode = mode_override or get_setting("retrieval_mode", "rag")
    instant_enabled = get_setting("instant_cache_enabled", "1") == "1"
    active_model = get_active_model()
    history = get_history(user_id)
    history_preview = history[0]["content"][:10] + "..." if history else ""
    messages = history + [{"role": "user", "content": utterance}]

    # ── RAG 모드 ──
    if retrieval_mode == "rag" and INDEX["matrix"] is not None:
        # 검색
        t_search = time.time()
        results = search_faq(utterance)
        search_ms = int((time.time() - t_search) * 1000)
        search_score = results[0][0] if results else 0.0
        _instant_th = get_instant_threshold()
        _rag_th = get_rag_threshold()
        _rag_top_k = get_rag_top_k()
        hits_above = [(s, fid, q, a, src) for s, fid, q, a, src in results if s >= _rag_th]
        search_hits = len(hits_above)

        # ⓪ 즉답 캐시: score ≥ 0.92 + 단독 질문(이력 없음) + instant on
        if (instant_enabled and search_score >= _instant_th
                and len(history) == 0 and results):
            reply = results[0][3]  # FAQ answer 원문
            route = "instant"
            total_ms = int((time.time() - t_start) * 1000)
            save_message(user_id, "user", utterance)
            save_message(user_id, "assistant", reply, "low",
                         route=route, search_score=search_score, search_hits=1,
                         search_ms=search_ms, llm_ms=0, total_ms=total_ms)
            # usage 0원 기록
            save_usage(user_id, "instant-cache", 0, 0, retrieval_mode=retrieval_mode)
            print(f"[RAG/즉답] score={search_score:.3f} q='{utterance[:30]}' → 즉답")
            return {"reply": reply, "route": route, "search_score": search_score,
                    "search_hits": 1, "search_ms": search_ms, "llm_ms": 0, "total_ms": total_ms, "cost_usd": 0,
                    "cost_daily_krw": daily_cost_krw, "cost_limit_krw": cost_limit_krw,
                    "retrieval_mode": retrieval_mode, "history_turns": history_turns, "history_preview": history_preview}

        # ① 지식 주입: top-k 중 threshold 이상인 것
        if hits_above:
            route = "rag"
            knowledge_lines = []
            for s, fid, q, a, src in hits_above[:_rag_top_k]:
                tag = "[수동]" if src == "manual" else "[크롤링]"
                knowledge_lines.append(f"{tag} Q: {q}\nA: {a}\n(유사도: {s:.2f})")
            knowledge_text = "\n\n".join(knowledge_lines)

            # 프롬프트 블록: 정적(캐시) + 지식(비캐시)
            static_prompt = load_rag_prompt()
            system_blocks = [
                {"type": "text", "text": static_prompt, "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": f"## 참고 지식 ({len(hits_above)}건)\n\n{knowledge_text}"},
            ]
        else:
            # ② 폴백: 지식 없이 호출
            route = "fallback"
            static_prompt = load_rag_prompt()
            system_blocks = [
                {"type": "text", "text": static_prompt, "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": "## 참고 지식\n해당 질문과 관련된 FAQ가 없습니다. "
                 "\"해당 내용은 확인 후 안내드리겠습니다\"로 답하고 연락처를 요청하세요."},
            ]
    else:
        # ── FULL 모드 (기존 전체 FAQ 주입) ──
        route = "full"
        system_text = load_system_prompt().replace("{FAQ}", load_faq_text())
        system_blocks = [
            {"type": "text", "text": system_text, "cache_control": {"type": "ephemeral"}},
        ]

    # RAG 히트가 있을 때, 이력 내 "정보 없음" 패턴 답변 제거 (LLM 반복 방지)
    if route == "rag" and len(messages) > 1:
        _fail_patterns = ("확인할 수 없습니다", "확인이 어렵", "정보는 현재", "FAQ에 없", "안내가 어렵")
        cleaned = []
        for msg in messages:
            if msg["role"] == "assistant" and any(p in msg["content"] for p in _fail_patterns):
                continue  # 실패 답변 제거
            cleaned.append(msg)
        messages = cleaned

    # Claude 호출
    cost_usd = 0.0
    try:
        resp, raw, llm_ms = _call_llm(active_model, system_blocks, messages, user_id, retrieval_mode=retrieval_mode, extra_system=extra_system)
        cost_usd = calc_cost(
            active_model, resp.usage.input_tokens, resp.usage.output_tokens,
            getattr(resp.usage, "cache_creation_input_tokens", 0),
            getattr(resp.usage, "cache_read_input_tokens", 0))
    except Exception as e:
        print(f"[오류] Claude API 호출 실패: {type(e).__name__}: {e}")
        if phone_match:
            reply = "연락처 확인했습니다. 영업시간에 세일즈매니저가 바로 연락드리겠습니다. 감사합니다."
        else:
            reply = "죄송합니다, 지금 상담 응답이 지연되고 있어요. 연락처를 남겨주시면 영업시간에 바로 안내드리겠습니다."
        total_ms = int((time.time() - t_start) * 1000)
        save_message(user_id, "user", utterance)
        save_message(user_id, "assistant", reply, "high" if phone_match else "low",
                     route="error", total_ms=total_ms)
        return {"reply": reply, "route": "error", "search_score": search_score,
                "search_hits": search_hits, "search_ms": search_ms, "llm_ms": 0, "total_ms": total_ms, "cost_usd": 0,
                "cost_daily_krw": daily_cost_krw, "cost_limit_krw": cost_limit_krw,
                "retrieval_mode": retrieval_mode, "history_turns": history_turns, "history_preview": history_preview}

    reply, priority, emergency = _parse_llm_json(raw)

    # 긴급 판단
    if emergency:
        notify_staff("긴급(문맥)", user_id, f"긴급 에스컬레이션: {utterance}")
        total_ms = int((time.time() - t_start) * 1000)
        save_message(user_id, "user", utterance)
        save_message(user_id, "assistant", EMERGENCY_REPLY, "high",
                     route="emergency", search_score=search_score, search_hits=search_hits,
                     search_ms=search_ms, llm_ms=llm_ms, total_ms=total_ms)
        return {"reply": EMERGENCY_REPLY, "route": "emergency", "search_score": search_score,
                "search_hits": search_hits, "search_ms": search_ms, "llm_ms": llm_ms, "total_ms": total_ms, "cost_usd": cost_usd,
                "cost_daily_krw": daily_cost_krw, "cost_limit_krw": cost_limit_krw,
                "retrieval_mode": retrieval_mode, "history_turns": history_turns, "history_preview": history_preview}

    if priority == "high" and not phone_match:
        notify_staff("중요", user_id, f"질문: {utterance}\n봇 답변: {reply}")

    total_ms = int((time.time() - t_start) * 1000)
    save_message(user_id, "user", utterance)
    save_message(user_id, "assistant", reply, priority,
                 route=route, search_score=search_score, search_hits=search_hits,
                 search_ms=search_ms, llm_ms=llm_ms, total_ms=total_ms)
    return {"reply": reply, "route": route, "search_score": search_score,
            "search_hits": search_hits, "search_ms": search_ms, "llm_ms": llm_ms, "total_ms": total_ms, "cost_usd": cost_usd,
            "cost_daily_krw": daily_cost_krw, "cost_limit_krw": cost_limit_krw,
            "retrieval_mode": retrieval_mode, "history_turns": history_turns, "history_preview": history_preview}

# ── 카카오 스킬 엔드포인트 (오픈빌더와 동일 형식) ────────────────
@app.post("/skill")
async def skill(request: Request):
    from starlette.concurrency import run_in_threadpool
    body = await request.json()
    utterance = body["userRequest"]["utterance"]
    user_id = body["userRequest"]["user"]["id"]
    mode_override = body.get("_extra", {}).get("retrieval_mode")
    result = await run_in_threadpool(answer, user_id, utterance, mode_override)
    # 카카오 오픈빌더 응답 형식(v2.0)
    return {
        "version": "2.0",
        "template": {"outputs": [{"simpleText": {"text": result["reply"]}}]},
        "_meta": {**{k: v for k, v in result.items() if k != "reply"}, "usd_to_krw": get_usd_to_krw()},
    }

# ── 채널톡 연동 ──────────────────────────────────────────────────
_CT_KST = datetime.timezone(datetime.timedelta(hours=9))

CT_ACCESS_KEY    = os.environ.get("CT_ACCESS_KEY", "")
CT_ACCESS_SECRET = os.environ.get("CT_ACCESS_SECRET", "")
CT_WEBHOOK_TOKEN = os.environ.get("CT_WEBHOOK_TOKEN", "")
CT_BOT_NAME      = os.environ.get("CT_BOT_NAME", "로마드 야간봇")
CT_NIGHT_START   = int(os.environ.get("CT_NIGHT_START", "18"))
CT_NIGHT_END     = int(os.environ.get("CT_NIGHT_END", "9"))

# Phase 3: 상담원 개입 감지
_ct_manager_active: dict = {}   # chat_id → 마지막 상담원 메시지 시각
CT_MANAGER_HOLD_SEC = 30 * 60   # 상담원 답변 후 30분간 봇 침묵

# Phase 4: 중복 이벤트 방지
_ct_seen: dict = {}             # message id → 수신 시각


def ct_is_night() -> bool:
    """봇 응답 시간대 여부. DB 설정 우선, 없으면 환경변수 기본값.
    - start < end : 당일 내 구간 (예: 11~12시 → AND 조건)
    - start > end : 자정을 넘는 구간 (예: 18~9시 → OR 조건)
    """
    h = datetime.datetime.now(tz=_CT_KST).hour
    night_start = int(get_setting("ct_night_start", str(CT_NIGHT_START)))
    night_end   = int(get_setting("ct_night_end",   str(CT_NIGHT_END)))
    if night_start < night_end:
        return night_start <= h < night_end   # 당일 구간
    return h >= night_start or h < night_end  # 자정 넘는 구간


def _ct_linkify(text: str) -> str:
    """채널톡 text 블록용: 평문 URL → 마크다운 링크 변환 (클릭 가능하게)"""
    # (https://...) → [링크 보기](https://...)
    text = re.sub(r'\((https?://[^\s)]+)\)', r'[링크 보기](\1)', text)
    # 나머지 bare URL (괄호·대괄호 뒤가 아닌 것) → [url](url)
    text = re.sub(r'(?<![(\[])(https?://[^\s)]+)', r'[\1](\1)', text)
    return text

def ct_send(chat_id: str, text: str):
    """채널톡 상담방에 봇 이름으로 메시지 전송 (Open API)"""
    import urllib.request as _ur, urllib.parse as _up
    url = (f"https://api.channel.io/open/v5/user-chats/{chat_id}/messages"
           f"?botName={_up.quote(CT_BOT_NAME)}")
    payload = json.dumps({"blocks": [{"type": "text", "value": _ct_linkify(text)}]}).encode()
    req = _ur.Request(url, data=payload, method="POST", headers={
        "Content-Type": "application/json",
        "x-access-key": CT_ACCESS_KEY,
        "x-access-secret": CT_ACCESS_SECRET,
    })
    try:
        _ur.urlopen(req, timeout=10)
    except Exception as e:
        print(f"[채널톡 전송 오류] chat={chat_id}: {e}")


def _ct_handle(chat_id: str, text: str):
    """백그라운드: RAG 응답 생성 후 채널톡으로 전송"""
    result = answer(f"ct_{chat_id}", text)
    ct_send(chat_id, result["reply"])


@app.post("/channeltalk")
async def channeltalk_webhook(request: Request, background_tasks: BackgroundTasks):
    body = await request.json()
    # [디버그] 웹훅 페이로드 로깅 (필드명 검증 후 제거 예정)
    print(f"[채널톡 웹훅] {json.dumps(body, ensure_ascii=False)[:500]}")

    # 1) 웹훅 토큰 검증 (쿼리파라미터로 전달됨)
    if CT_WEBHOOK_TOKEN and request.query_params.get("token") != CT_WEBHOOK_TOKEN:
        return JSONResponse({"error": "invalid token"}, status_code=403)

    entity = body.get("entity", {})

    # Phase 3: 상담원 메시지 감지 → 침묵 타이머 갱신
    # 채널톡은 event="push"로 모든 이벤트를 전송, chatType으로 유저챗만 필터
    if entity.get("chatType") != "userChat":
        return {"ok": True}
    ptype = entity.get("personType")
    if ptype == "manager":
        _ct_manager_active[entity.get("chatId", "")] = time.time()
        return {"ok": True}
    if ptype != "user":
        return {"ok": True}

    text    = (entity.get("plainText") or "").strip()
    chat_id = entity.get("chatId")
    if not text or not chat_id:
        return {"ok": True}

    # Phase 4: 중복 이벤트 방지
    msg_id = entity.get("id", "")
    now = time.time()
    if msg_id:
        if msg_id in _ct_seen:
            return {"ok": True}
        _ct_seen[msg_id] = now
        for k in [k for k, t in list(_ct_seen.items()) if now - t > 3600]:
            _ct_seen.pop(k, None)

    # 2) 야간에만 응답
    if not ct_is_night():
        return {"ok": True}

    # Phase 3: 상담원 응대 중이면 침묵
    last = _ct_manager_active.get(chat_id, 0)
    if now - last < CT_MANAGER_HOLD_SEC:
        return {"ok": True}

    # Phase 2: 고객 이름/전화번호 저장
    ct_user = body.get("refers", {}).get("user") or {}
    user_name = ct_user.get("name", "")
    if user_name and not get_chat_name(f"ct_{chat_id}"):
        set_setting(f"chat_name:ct_{chat_id}", f"[채널톡] {user_name}")

    # 채널톡 연락처 폼에서 수집된 전화번호 → 리드 저장
    ct_phone_raw = (ct_user.get("mobileNumber") or ct_user.get("phoneNumber") or
                    ct_user.get("phone") or "")
    ct_phone = PHONE_RE.search(ct_phone_raw.replace("-", "").replace(" ", ""))
    if not ct_phone:
        ct_phone = PHONE_RE.search(ct_phone_raw)
    if ct_phone:
        phone_str = ct_phone.group()
        con = db()
        already = con.execute(
            "SELECT 1 FROM leads WHERE user_id=? AND phone=?",
            (f"ct_{chat_id}", phone_str)
        ).fetchone()
        con.close()
        if not already:
            save_lead(f"ct_{chat_id}", phone_str, f"[채널톡] {user_name}")
            notify_staff("리드", f"ct_{chat_id}",
                         f"채널톡 연락처 수집: {phone_str} ({user_name})")

    # 3) 즉시 200 반환, LLM 호출은 백그라운드
    background_tasks.add_task(_ct_handle, chat_id, text)
    return {"ok": True}

# ── 특정 사용자의 대화 이력 (채팅화면 복원용) ────────────────────
@app.get("/history")
async def history(id: str):
    con = db()
    rows = con.execute(
        "SELECT role, content FROM messages WHERE user_id=? ORDER BY id", (id,)
    ).fetchall()
    con.close()
    return [{"role": r, "content": c} for r, c in rows]

# ── 채팅방 이름 API ──────────────────────────────────────────────
@app.post("/api/chat-name")
async def api_chat_name_set(request: Request):
    body = await request.json()
    uid = body.get("user_id", "").strip()
    name = body.get("name", "").strip()
    if uid and name:
        set_setting(f"chat_name:{uid}", name)
    return JSONResponse({"ok": True})


@app.get("/api/chat-name")
async def api_chat_name_get(request: Request):
    id = request.query_params.get("id", "")
    if not id:
        return JSONResponse({"name": None})
    name = get_setting(f"chat_name:{id}", "")
    return JSONResponse({"name": name or None})


def get_chat_name(user_id: str) -> str:
    """user_id의 방 이름을 반환. 없으면 빈 문자열."""
    return get_setting(f"chat_name:{user_id}", "")


# ── 루트: 관리자 페이지로 리다이렉트 ──────────────────────────────
@app.get("/")
async def home():
    return RedirectResponse(url="/admin", status_code=302)


# ── 브라우저 테스트용 미니 채팅 화면 (레거시, /admin/chat-test 사용 권장) ──
@app.get("/chat", response_class=HTMLResponse)
async def home_chat():
    current_mode = get_setting("retrieval_mode", "rag")
    rag_sel = "selected" if current_mode == "rag" else ""
    full_sel = "selected" if current_mode == "full" else ""
    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>로마드 야간 상담 테스트</title>
<style>
 body{{font-family:sans-serif;max-width:520px;margin:20px auto;background:#b2c7da}}
 #log{{background:#b2c7da;padding:10px;min-height:400px}}
 .u,.b{{max-width:75%;padding:10px 14px;border-radius:14px;margin:6px 0;white-space:pre-wrap;line-height:1.6;word-break:break-word}}
 .u{{background:#fee500;margin-left:auto;width:fit-content}}
 .b{{background:#fff;width:fit-content;box-shadow:0 1px 2px rgba(0,0,0,0.08)}}
 .typing{{background:#fff;width:fit-content;padding:12px 18px;border-radius:14px;box-shadow:0 1px 2px rgba(0,0,0,0.08)}}
 .typing span{{display:inline-block;width:8px;height:8px;background:#999;border-radius:50%;
   animation:bounce .6s infinite alternate;margin:0 2px}}
 .typing span:nth-child(2){{animation-delay:.2s}}
 .typing span:nth-child(3){{animation-delay:.4s}}
 @keyframes bounce{{0%{{opacity:.3;transform:translateY(0)}}100%{{opacity:1;transform:translateY(-5px)}}}}
 form{{display:flex;gap:6px}} input{{flex:1;padding:10px;border-radius:8px;border:1px solid #999}}
 button{{padding:10px 16px;border:none;border-radius:8px;background:#391b1b;color:#fff}}
 .newbtn{{background:#1f3a5f;font-size:12px;padding:6px 12px}}
</style></head><body>
<div style="display:flex;justify-content:space-between;align-items:center">
 <h3 style="margin:6px 0">로마드(LOMAD) 야간 상담 (로컬 테스트)</h3>
 <div style="display:flex;gap:6px;align-items:center">
  <select id="modeSelect" style="padding:5px 8px;border-radius:6px;border:1px solid #999;font-size:12px;background:#fff">
   <option value="rag" {rag_sel}>RAG</option>
   <option value="full" {full_sel}>FULL</option>
  </select>
  <button class="newbtn" onclick="newChat()">+ 새 상담 시작</button>
 </div>
</div>
<p style="font-size:12px;color:#555;margin-top:-4px">이 탭에서는 대화가 유지됩니다. 다른 고객으로 테스트하려면 "새 상담 시작"을 누르세요.</p>
<div id="log"></div>
<form onsubmit="send(event)"><input id="msg" placeholder="질문을 입력하세요" autofocus>
<button>전송</button></form>
<p style="text-align:center"><a href="/faq">FAQ &rarr;</a> &nbsp;·&nbsp; <a href="/admin">관리자 &rarr;</a></p>
<script>
const log=document.getElementById('log');
const urlId=new URLSearchParams(location.search).get('id');
let userId=urlId||sessionStorage.getItem('chatUserId');
if(!userId){{userId='test-'+Date.now()+'-'+Math.random().toString(36).slice(2,7);}}
sessionStorage.setItem('chatUserId',userId);
function linkify(text){{
 var escaped=text.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
 return escaped.replace(/(https?:\/\/[^\s<\)\]]+)/g,'<a href="$1" target="_blank" style="color:#2456a6">$1</a>');}}
function bubble(cls,text){{log.insertAdjacentHTML('beforeend','<div class="'+cls+'"></div>');
 if(cls==='b'){{log.lastChild.innerHTML=linkify(text);}}
 else{{log.lastChild.textContent=text;}}
 log.lastChild.scrollIntoView();}}
async function loadHistory(){{
 const r=await fetch('/history?id='+encodeURIComponent(userId));
 const rows=await r.json();
 log.innerHTML='';
 rows.forEach(m=>bubble(m.role==='user'?'u':'b',m.content));}}
function newChat(){{
 var name=prompt('상담방 이름을 입력하세요 (빈칸이면 자동 생성)');
 if(name===null)return;
 userId='test-'+Date.now()+'-'+Math.random().toString(36).slice(2,7);
 sessionStorage.setItem('chatUserId',userId); log.innerHTML='';
 if(name.trim()){{fetch('/api/chat-name',{{method:'POST',headers:{{'Content-Type':'application/json'}},
  body:JSON.stringify({{user_id:userId,name:name.trim()}})}});}}}}
function showTyping(){{
 log.insertAdjacentHTML('beforeend','<div class="typing" id="typingDots"><span></span><span></span><span></span></div>');
 document.getElementById('typingDots').scrollIntoView();}}
function hideTyping(){{var el=document.getElementById('typingDots');if(el)el.remove();}}
async function send(e){{e.preventDefault();
 const t=document.getElementById('msg').value.trim(); if(!t)return;
 document.getElementById('msg').value='';
 document.getElementById('msg').disabled=true;
 bubble('u',t);
 showTyping();
 try{{
  const r=await fetch('/skill',{{method:'POST',headers:{{'Content-Type':'application/json'}},
    body:JSON.stringify({{userRequest:{{utterance:t,user:{{id:userId}}}},_extra:{{retrieval_mode:document.getElementById('modeSelect').value}}}})}});
  const d=await r.json();
  hideTyping();
  bubble('b',d.template.outputs[0].simpleText.text);
  if(d._meta){{var m=d._meta;var info='route='+m.route;if(m.retrieval_mode)info+=' · mode='+m.retrieval_mode;
   if(m.history_turns){{var ht='기억 '+m.history_turns+'턴';if(m.history_preview)ht+=' "'+m.history_preview+'"';info+=' · '+ht;}}
   if(m.search_ms)info+=' · 검색 '+m.search_ms+'ms';
   if(m.search_score)info+=' · score='+m.search_score.toFixed(2);
   if(m.llm_ms)info+=' · LLM '+m.llm_ms+'ms';
   info+=' · 총 '+m.total_ms+'ms';
   if(m.cost_usd!==undefined){{var rate=m.usd_to_krw||1430;var krw=Math.round(m.cost_usd*rate);info+=' · ₩'+krw+' ($'+m.cost_usd.toFixed(4)+')';}}
   if(m.cost_daily_krw!==undefined){{var dkrw=Math.round(m.cost_daily_krw);if(m.cost_limit_krw && m.cost_limit_krw>0){{var lkrw=m.cost_limit_krw;var pct=Math.round(dkrw/lkrw*100);var color=pct>=100?'#e74c3c':pct>=80?'#e67e22':'#27ae60';var label=pct>=100?'한도초과 ':'';var remain='';if(pct>=100 && m.cost_remaining_min){{var rm=m.cost_remaining_min;remain=rm>=60?' 해제 '+(rm/60|0)+'시간'+(rm%60?rm%60+'분':'')+'후':' 해제 '+rm+'분후';}}info+=' · <span style="color:'+color+'">'+label+'누적 ₩'+dkrw.toLocaleString()+'/₩'+lkrw.toLocaleString()+' ('+pct+'%)'+remain+'</span>';}}else{{info+=' · 누적 ₩'+dkrw.toLocaleString();}}}}
   log.insertAdjacentHTML('beforeend','<div style="font-size:10px;color:#999;margin:-4px 0 6px 0">'+info+'</div>');}}
 }}catch(err){{hideTyping();bubble('b','응답을 받지 못했습니다. 잠시 후 다시 시도해 주세요.');}}
 document.getElementById('msg').disabled=false;
 document.getElementById('msg').focus();}}
loadHistory();
</script></body></html>"""

# ── 고객용 FAQ 페이지 ─────────────────────────────────────────────
import html as _html


@app.get("/faq", response_class=HTMLResponse)
async def public_faq():
    con = db()
    try:
        rows = con.execute(
            "SELECT question, answer FROM faq WHERE active=1 AND (status='approved' OR status IS NULL) AND source='manual' ORDER BY id"
        ).fetchall()
    except sqlite3.OperationalError:
        rows = con.execute("SELECT question, answer FROM faq ORDER BY id").fetchall()
    con.close()

    def esc(x):
        return _html.escape(str(x if x is not None else ""))

    faq_items = "".join(
        f'<div class="faq-item">'
        f'<div class="faq-q" onclick="this.parentElement.classList.toggle(\'open\')">'
        f'<span class="faq-arrow">&#9654;</span> {esc(q)}</div>'
        f'<div class="faq-a">{esc(a)}</div></div>'
        for q, a in rows
    ) or '<p style="color:#888">등록된 FAQ가 없습니다.</p>'

    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>자주 묻는 질문 — 로마드(LOMAD)</title>
<style>
 body{{font-family:sans-serif;max-width:700px;margin:0 auto;padding:20px 16px;color:#222;background:#f9fafb}}
 h2{{color:#1f3a5f;text-align:center;margin-bottom:4px}}
 .subtitle{{text-align:center;color:#666;font-size:14px;margin-bottom:20px}}
 .search{{width:100%;padding:12px 16px;border:1px solid #ccc;border-radius:8px;font-size:15px;
   box-sizing:border-box;margin-bottom:16px}}
 .faq-item{{background:#fff;border:1px solid #e8ecf0;border-radius:8px;margin-bottom:8px;overflow:hidden}}
 .faq-q{{padding:14px 16px;cursor:pointer;font-weight:bold;font-size:14px;color:#1f3a5f;
   display:flex;align-items:center;gap:8px}}
 .faq-q:hover{{background:#f0f4f8}}
 .faq-arrow{{font-size:10px;transition:transform .2s;color:#999}}
 .faq-item.open .faq-arrow{{transform:rotate(90deg)}}
 .faq-a{{padding:0 16px;max-height:0;overflow:hidden;transition:max-height .3s,padding .3s;
   font-size:14px;line-height:1.7;color:#444;white-space:pre-wrap}}
 .faq-item.open .faq-a{{max-height:500px;padding:0 16px 14px}}
 .chat-link{{display:block;text-align:center;margin:24px 0;padding:14px;background:#1f3a5f;
   color:#fff;border-radius:8px;text-decoration:none;font-size:15px}}
 .chat-link:hover{{background:#2a4f7a}}
 .footer{{text-align:center;font-size:12px;color:#999;margin-top:20px}}
</style></head><body>
<h2>자주 묻는 질문</h2>
<p class="subtitle">궁금하신 내용을 검색하거나 질문을 클릭해 주세요</p>
<input type="text" class="search" id="faqSearch" placeholder="검색어를 입력하세요..." oninput="filterFaq()">
<div id="faqList">
{faq_items}
</div>
<a class="chat-link" href="/chat">찾는 내용이 없으신가요? 채팅 상담하기</a>
<div class="footer">로마드(LOMAD) 고객센터 02-523-0615 | 평일 10:00~18:00</div>
<script>
function filterFaq(){{
 var keyword=document.getElementById('faqSearch').value.toLowerCase();
 document.querySelectorAll('.faq-item').forEach(function(el){{
  var text=el.textContent.toLowerCase();
  el.style.display=(!keyword||text.indexOf(keyword)>=0)?'':'none';
 }});
}}
</script>
</body></html>"""


# ── 관리자 페이지: 상담 내역 조회 ────────────────────────────────

import csv
import io

from fastapi import Form, Query, UploadFile, File


@app.get("/admin/faq", response_class=HTMLResponse)
async def admin_faq(page: int = Query(1), cpage: int = Query(1), rpage: int = Query(1), rsearch: str = Query(""), msearch: str = Query(""), csearch: str = Query(""), tab: str = Query("")):
    con = db()
    # active/source 컬럼 자동 추가 (구버전 DB 호환)
    try:
        con.execute("SELECT active, source FROM faq LIMIT 1")
    except sqlite3.OperationalError:
        try:
            con.execute("ALTER TABLE faq ADD COLUMN active INTEGER DEFAULT 1")
        except sqlite3.OperationalError:
            pass
        try:
            con.execute("ALTER TABLE faq ADD COLUMN source TEXT DEFAULT 'manual'")
        except sqlite3.OperationalError:
            pass
        try:
            con.execute("ALTER TABLE faq ADD COLUMN status TEXT DEFAULT 'approved'")
        except sqlite3.OperationalError:
            pass
        con.commit()
    manual_rows = con.execute(
        "SELECT id, question, answer, active FROM faq WHERE source='manual' ORDER BY id"
    ).fetchall()
    total_manual_cnt = len(manual_rows)
    if msearch.strip():
        _ms = msearch.strip().lower()
        manual_rows = [r for r in manual_rows if _ms in (r[1] or '').lower() or _ms in (r[2] or '').lower()]
    crawl_rows = con.execute(
        "SELECT id, question, answer, active FROM faq WHERE source='crawl' ORDER BY id"
    ).fetchall()
    total_crawl_cnt = len(crawl_rows)
    if csearch.strip():
        _cs = csearch.strip().lower()
        crawl_rows = [r for r in crawl_rows if _cs in (r[1] or '').lower() or _cs in (r[2] or '').lower()]
    crawl_on = con.execute(
        "SELECT value FROM settings WHERE key='crawl_faq_enabled'"
    ).fetchone()
    crawl_enabled = crawl_on and crawl_on[0] == "1"
    crawl_time_row = con.execute(
        "SELECT value, updated_at FROM settings WHERE key='last_crawl_time'"
    ).fetchone()
    crawl_stats_row = con.execute(
        "SELECT value FROM settings WHERE key='last_crawl_stats'"
    ).fetchone()
    crawl_emb_row = con.execute(
        "SELECT value, updated_at FROM settings WHERE key='last_crawl_embed_time'"
    ).fetchone()
    crawl_no_emb = 0
    manual_no_emb = 0
    pending_cnt = 0
    total_no_emb = 0
    rag_extracted = 0
    rag_archived_manual = 0
    rag_archived_crawl = 0
    try:
        crawl_no_emb = con.execute(
            "SELECT COUNT(*) FROM faq WHERE source='crawl' AND active=1 AND embedding IS NULL"
        ).fetchone()[0]
        manual_no_emb = con.execute(
            "SELECT COUNT(*) FROM faq WHERE source='manual' AND active=1 AND embedding IS NULL"
        ).fetchone()[0]
        pending_cnt = con.execute(
            "SELECT COUNT(*) FROM faq WHERE status='pending'"
        ).fetchone()[0]
        total_no_emb = con.execute(
            "SELECT COUNT(*) FROM faq WHERE active=1 AND (status='approved' OR status IS NULL) AND embedding IS NULL"
        ).fetchone()[0]
        rag_extracted = con.execute(
            "SELECT COUNT(*) FROM faq WHERE active=1 AND (status='approved' OR status IS NULL) "
            "AND embedding IS NOT NULL AND source='extracted'"
        ).fetchone()[0]
        rag_archived_manual = con.execute(
            "SELECT COUNT(*) FROM faq WHERE active=1 AND (status='approved' OR status IS NULL) "
            "AND embedding IS NOT NULL AND source='_archived_manual'"
        ).fetchone()[0]
        rag_archived_crawl = con.execute(
            "SELECT COUNT(*) FROM faq WHERE active=1 AND (status='approved' OR status IS NULL) "
            "AND embedding IS NOT NULL AND source='_archived_crawl'"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        pass
    # RAG 인덱스 데이터 (임베딩 완료 FAQ)
    try:
        rag_rows = con.execute(
            "SELECT id, source, question, answer FROM faq "
            "WHERE active=1 AND (status='approved' OR status IS NULL) AND embedding IS NOT NULL "
            "AND source NOT LIKE '_archived_%%' "
            "ORDER BY id"
        ).fetchall()
    except sqlite3.OperationalError:
        rag_rows = []
    try:
        crawl_log_rows = con.execute(
            "SELECT run_at, trigger, faq_cnt, embed_cnt, rag_cnt, elapsed_sec, status, error_msg "
            "FROM crawl_logs ORDER BY id DESC LIMIT 20"
        ).fetchall()
    except Exception:
        crawl_log_rows = []
    con.close()
    # RAG 검색 필터링
    if rsearch.strip():
        _rs = rsearch.strip().lower()
        rag_rows = [r for r in rag_rows if _rs in str(r[2]).lower() or _rs in str(r[3]).lower()]
    crawl_stats = crawl_stats_row[0] if crawl_stats_row else ""
    crawl_emb_info = ""
    if crawl_emb_row:
        crawl_emb_info = f"마지막 임베딩: {crawl_emb_row[1] or crawl_emb_row[0]}"
    crawl_needs_embed = crawl_no_emb > 0
    manual_needs_embed = manual_no_emb > 0

    # 현재 검색 모드
    retrieval_mode = get_setting("retrieval_mode", "rag")

    # RAG 적용 최종 시점 (source별)
    crawl_rag_at = (get_setting("last_crawl_time") or "")[:16]  # "2026-08-13 14:44"
    faq_rag_at = (get_setting("last_faq_embed_at") or "")[:16]

    # 크롤링 시간 정보
    if crawl_time_row:
        from datetime import datetime
        crawl_dt = crawl_time_row[1] or crawl_time_row[0]
        try:
            ct = datetime.strptime(crawl_dt, "%Y-%m-%d %H:%M:%S")
            elapsed = datetime.now() - ct
            days = elapsed.days
            hours, remainder = divmod(elapsed.seconds, 3600)
            mins = remainder // 60
            if days > 0:
                elapsed_str = f"{days}일 {hours}시간 전"
            elif hours > 0:
                elapsed_str = f"{hours}시간 {mins}분 전"
            else:
                elapsed_str = f"{mins}분 전"
            crawl_info = f"마지막 크롤링: {crawl_dt} ({elapsed_str})"
        except ValueError:
            crawl_info = f"마지막 크롤링: {crawl_dt}"
    else:
        crawl_info = "아직 크롤링한 적 없음"

    # 크롤링 로그 HTML 생성
    _crawl_log_html = ""
    for _row in crawl_log_rows:
        _rat, _trg, _fc, _ec, _rc, _el, _st, _em = _row
        _trg_badge = (
            '<span style="background:#3498db;color:#fff;padding:1px 5px;border-radius:3px;font-size:11px">수동</span>'
            if _trg == "manual" else
            '<span style="background:#95a5a6;color:#fff;padding:1px 5px;border-radius:3px;font-size:11px">자동</span>'
        )
        _st_html = (
            '<span style="color:#27ae60">완료</span>'
            if _st == "success" else
            '<span style="color:#c0392b" title="' + _html.escape(str(_em or "")) + '">실패</span>'
        )
        _crawl_log_html += (
            '<tr>'
            '<td style="padding:2px 6px">' + (_rat or "")[:16] + '</td>'
            '<td style="padding:2px 6px">' + _trg_badge + '</td>'
            '<td style="padding:2px 6px;text-align:right">' + (str(_fc) if _fc else "-") + '</td>'
            '<td style="padding:2px 6px;text-align:right">' + (str(_ec) if _ec else "-") + '</td>'
            '<td style="padding:2px 6px;text-align:right">' + (str(_rc) if _rc else "-") + '</td>'
            '<td style="padding:2px 6px;text-align:right">' + (f"{_el:.1f}초" if _el else "-") + '</td>'
            '<td style="padding:2px 6px">' + _st_html + '</td>'
            '</tr>'
        )

    rows = manual_rows
    active_cnt = sum(1 for r in rows if r[3])
    inactive_cnt = len(rows) - active_cnt
    crawl_active = sum(1 for r in crawl_rows if r[3])
    crawl_inactive = len(crawl_rows) - crawl_active

    def _crawl_tr(fid, q, a, act):
        esc_q = _html.escape(str(q))
        esc_a = _html.escape(str(a))
        cls = "crawlrow inactive" if not act else "crawlrow"
        status = "사용" if act else "미사용"
        btn_cls = "off" if act else "on"
        btn_txt = "미사용" if act else "사용"
        return (
            f'<tr data-active="{act}" class="{cls}">'
            f"<td><input type='checkbox' name='faq_ids' value='{fid}' class='crawl-chk'></td>"
            f"<td>{fid}</td><td>{status}</td>"
            f"<td>{esc_q}</td><td>{esc_a}</td>"
            f"<td style='white-space:nowrap'>"
            f"<button class='edt' onclick='openEdit({fid},this)'>수정</button>"
            f"<form method='post' action='/admin/faq/to-manual' style='margin:0;display:inline'>"
            f"<input type='hidden' name='faq_id' value='{fid}'>"
            f"<button class='mvbtn'>FAQ이전</button></form> "
            f"<form method='post' action='/admin/faq/toggle' style='margin:0;display:inline'>"
            f"<input type='hidden' name='faq_id' value='{fid}'>"
            f"<button class='{btn_cls}'>{btn_txt}</button></form> "
            f"<form method='post' action='/admin/faq/delete' style='margin:0;display:inline'"
            " onsubmit=\"return confirm('삭제할까요?')\">"
            f"<input type='hidden' name='faq_id' value='{fid}'>"
            f"<button class='del'>삭제</button></form></td></tr>"
        )

    # 크롤링 FAQ는 cpage 파라미터로 페이징 (수동 FAQ page와 독립)
    def _crawl_paginate(items, cur_page):
        total = len(items)
        total_pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
        cur_page = max(1, min(cur_page, total_pages))
        start = (cur_page - 1) * PER_PAGE
        paged = items[start:start + PER_PAGE]
        if total_pages <= 1:
            return paged, ""
        _crs = f'&rsearch={quote(rsearch.strip())}' if rsearch.strip() else ''
        _css_cp = f'&csearch={quote(csearch.strip())}' if csearch.strip() else ''
        _mss_cp = f'&msearch={quote(msearch.strip())}' if msearch.strip() else ''
        nav_parts = []
        if cur_page > 1:
            nav_parts.append(f'<a href="/admin/faq?page={page}&cpage={cur_page-1}&rpage={rpage}{_crs}{_mss_cp}{_css_cp}#crawl">&laquo; 이전</a>')
        for p in range(1, total_pages + 1):
            if abs(p - cur_page) <= 3 or p == 1 or p == total_pages:
                if p == cur_page:
                    nav_parts.append(f'<b style="padding:4px 8px;background:#1f3a5f;color:#fff;border-radius:4px">{p}</b>')
                else:
                    nav_parts.append(f'<a href="/admin/faq?page={page}&cpage={p}&rpage={rpage}{_crs}{_mss_cp}{_css_cp}#crawl" style="padding:4px 8px">{p}</a>')
            elif nav_parts and nav_parts[-1] != "...":
                nav_parts.append("...")
        if cur_page < total_pages:
            nav_parts.append(f'<a href="/admin/faq?page={page}&cpage={cur_page+1}&rpage={rpage}{_crs}{_mss_cp}{_css_cp}#crawl">다음 &raquo;</a>')
        nav_html = (
            f'<div style="text-align:center;margin:16px 0;font-size:13px">'
            f'<span style="color:#888;margin-right:12px">{total}건 중 {start+1}~{min(start+PER_PAGE, total)}</span>'
            f'{" ".join(nav_parts)}</div>'
        )
        return paged, nav_html

    paged_crawl, crawl_nav = _crawl_paginate(crawl_rows, cpage)
    crawl_table_rows = "".join(
        _crawl_tr(fid, q, a, act) for fid, q, a, act in paged_crawl
    ) or "<tr><td colspan=7 style='color:#888'>크롤링 FAQ가 없습니다.</td></tr>"

    def esc(x):
        return _html.escape(str(x if x is not None else ""))

    _mrs = f'&rsearch={quote(rsearch.strip())}' if rsearch.strip() else ''
    _mss = f'&msearch={quote(msearch.strip())}' if msearch.strip() else ''
    _css = f'&csearch={quote(csearch.strip())}' if csearch.strip() else ''
    paged_manual, manual_nav = paginate(rows, page, base_url=f"/admin/faq?cpage={cpage}&rpage={rpage}{_mrs}{_mss}{_css}", url_hash="#manual")

    def _manual_tr(fid, q, a, act):
        status = "사용" if act else "미사용"
        btn_cls = "off" if act else "on"
        btn_txt = "미사용" if act else "사용"
        cls = "faqrow inactive" if not act else "faqrow"
        return (
            f'<tr data-active="{act}" class="{cls}">'
            f"<td><input type='checkbox' name='faq_ids' value='{fid}' class='manual-chk'></td>"
            f"<td>{fid}</td><td>{status}</td>"
            f"<td>{esc(q)}</td><td>{esc(a)}</td>"
            f"<td style='white-space:nowrap'>"
            f"<form method='post' action='/admin/faq/toggle' style='margin:0;display:inline'>"
            f"<input type='hidden' name='faq_id' value='{fid}'>"
            f"<button class='{btn_cls}'>{btn_txt}</button></form>"
            f"<button class='edt' onclick='openEdit({fid},this)'>수정</button>"
            f"<form method='post' action='/admin/faq/delete' style='margin:0;display:inline'"
            " onsubmit=\"return confirm('이 FAQ를 삭제할까요?')\">"
            f"<input type='hidden' name='faq_id' value='{fid}'>"
            f"<button class='del'>삭제</button></form></td></tr>"
        )

    faq_rows = "".join(
        _manual_tr(fid, q, a, act) for fid, q, a, act in paged_manual
    ) or "<tr><td colspan=7 style='color:#888'>등록된 FAQ가 없습니다.</td></tr>"

    # RAG 인덱스 탭 페이징
    def _rag_paginate(items, cur_page):
        total = len(items)
        total_pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
        cur_page = max(1, min(cur_page, total_pages))
        start = (cur_page - 1) * PER_PAGE
        paged = items[start:start + PER_PAGE]
        if total_pages <= 1:
            return paged, ""
        _rp = (f'&rsearch={quote(rsearch.strip())}' if rsearch.strip() else '') + \
              (f'&msearch={quote(msearch.strip())}' if msearch.strip() else '') + \
              (f'&csearch={quote(csearch.strip())}' if csearch.strip() else '')
        nav_parts = []
        if cur_page > 1:
            nav_parts.append(f'<a href="/admin/faq?page={page}&cpage={cpage}&rpage={cur_page-1}{_rp}#rag">&laquo; 이전</a>')
        for p in range(1, total_pages + 1):
            if abs(p - cur_page) <= 3 or p == 1 or p == total_pages:
                if p == cur_page:
                    nav_parts.append(f'<b style="padding:4px 8px;background:#1f3a5f;color:#fff;border-radius:4px">{p}</b>')
                else:
                    nav_parts.append(f'<a href="/admin/faq?page={page}&cpage={cpage}&rpage={p}{_rp}#rag" style="padding:4px 8px">{p}</a>')
            elif nav_parts and nav_parts[-1] != "...":
                nav_parts.append("...")
        if cur_page < total_pages:
            nav_parts.append(f'<a href="/admin/faq?page={page}&cpage={cpage}&rpage={cur_page+1}{_rp}#rag">다음 &raquo;</a>')
        nav_html = (
            f'<div style="text-align:center;margin:16px 0;font-size:13px">'
            f'<span style="color:#888;margin-right:12px">{total}건 중 {start+1}~{min(start+PER_PAGE, total)}</span>'
            f'{" ".join(nav_parts)}</div>'
        )
        return paged, nav_html

    paged_rag, rag_nav = _rag_paginate(rag_rows, rpage)

    _SRC_MAP = {"manual": ("수동", "#2980b9"), "crawl": ("크롤링", "#27ae60"), "extracted": ("추출", "#8e44ad"), "_archived_manual": ("수동", "#2980b9"), "_archived_crawl": ("크롤링", "#27ae60")}

    def _rag_tr(fid, src, q, a):
        src_label, src_color = _SRC_MAP.get(src, ("기타", "#888"))
        answer_short = esc(a)[:80] + ("..." if len(str(a)) > 80 else "")
        return (
            f'<tr>'
            f"<td><input type='checkbox' name='faq_ids' value='{fid}' class='rag-chk' form='ragSelForm'></td>"
            f"<td>{fid}</td>"
            f'<td><span style="color:{src_color};font-weight:bold;font-size:12px">{src_label}</span></td>'
            f"<td>{esc(q)}</td><td data-full='{esc(a).replace(chr(39), '&#39;')}'>{answer_short}</td>"
            f"<td style='white-space:nowrap'>"
            f"<button class='edt' onclick='openRagEdit({fid},this)'>수정</button>"
            f"<form method='post' action='/admin/faq/rag-delete' style='margin:0;display:inline'"
            " onsubmit=\"return confirm('인덱스에서 제거할까요? (FAQ 원본 보존)')\">"
            f"<input type='hidden' name='faq_id' value='{fid}'>"
            f"<button class='del'>제거</button></form></td></tr>"
        )

    rag_table_rows = "".join(
        _rag_tr(fid, src, q, a) for fid, src, q, a in paged_rag
    ) or "<tr><td colspan=6 style='color:#888'>임베딩된 FAQ가 없습니다.</td></tr>"

    # 동의어 데이터 로드 (synonyms 탭)
    ensure_synonyms_table()
    _syn_con = db()
    syn_list = _syn_con.execute("SELECT keyword, synonyms, updated_at FROM synonyms ORDER BY keyword").fetchall()
    _syn_con.close()
    syn_rows_html = ''.join(
        f'<tr data-kw="{kw}"><td style="padding:6px 8px;font-weight:bold">{kw}</td>'
        f'<td style="padding:6px 8px"><input type="text" value="{syn}" style="width:100%;padding:4px 8px;border:1px solid #ccc;border-radius:4px;font-size:13px" data-syn-input></td>'
        f'<td style="padding:6px 8px;white-space:nowrap"><button class="edt" style="padding:4px 10px;font-size:12px" onclick="saveSynonym(this)">저장</button> '
        f'<button class="del" style="padding:4px 10px;font-size:12px" onclick="deleteSynonym(this)">삭제</button></td></tr>'
        for kw, syn, _ in syn_list
    ) if syn_list else '<tr><td colspan="3" style="padding:12px;color:#888;text-align:center">등록된 동의어가 없습니다. "동의어 빌드"를 실행해보세요.</td></tr>'

    # 기본 탭 결정
    if tab == "synonyms":
        default_tab = "synonyms"
    elif csearch.strip():
        default_tab = "crawl"
    elif rsearch.strip():
        default_tab = "rag"
    elif msearch.strip():
        default_tab = "manual"
    else:
        default_tab = "rag" if retrieval_mode == "rag" else "manual"
    mode_badge = ('[RAG 모드] ' if retrieval_mode == "rag" else '[FULL 모드] ')
    mode_badge_color = "#2980b9" if retrieval_mode == "rag" else "#e67e22"

    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>FAQ 관리 — 로마드(LOMAD)</title>
<style>
 body{{font-family:sans-serif;max-width:1000px;margin:24px auto;padding:0 16px;color:#222}}
 h2,h3{{color:#1f3a5f}} a{{color:#2456a6;text-decoration:none}}
 table{{border-collapse:collapse;width:100%;margin:8px 0 28px;font-size:13px}}
 th,td{{border:1px solid #dde3e9;padding:7px 9px;text-align:left;vertical-align:top}}
 th{{background:#1f3a5f;color:#fff}} tr:nth-child(even) td{{background:#f7f9fb}}
 .inactive td{{color:#999;background:#f8f8f8 !important}}
 .del{{background:#c0392b;color:#fff;border:none;border-radius:5px;padding:5px 10px;cursor:pointer}}
 .edt{{background:#2980b9;color:#fff;border:none;border-radius:5px;padding:5px 10px;cursor:pointer;margin:0 4px}}
 .on{{background:#27ae60;color:#fff;border:none;border-radius:5px;padding:5px 10px;cursor:pointer}}
 .off{{background:#95a5a6;color:#fff;border:none;border-radius:5px;padding:5px 10px;cursor:pointer}}
 .add{{background:#1f3a5f;color:#fff;border:none;border-radius:6px;padding:10px 18px;cursor:pointer}}
 input[type=text],textarea{{width:100%;padding:8px;border:1px solid #bbb;border-radius:6px;font-size:13px;box-sizing:border-box}}
 .field{{margin:8px 0}} label{{font-size:13px;font-weight:bold;color:#33475b}}
 .toolbar{{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:12px 0}}
 .toolbar select,.toolbar input{{padding:7px 10px;border:1px solid #bbb;border-radius:6px;font-size:13px}}
 .toolbar input{{flex:1;min-width:150px}}
 .csvbtn{{background:#2c3e50;color:#fff;border:none;border-radius:6px;padding:8px 14px;cursor:pointer;font-size:13px}}
 .mvbtn{{background:#8e44ad;color:#fff;border:none;border-radius:5px;padding:5px 10px;cursor:pointer;margin-right:2px}}
 .tab-bar{{display:flex;gap:0;border-bottom:2px solid #1f3a5f;margin:16px 0 0}}
 .tab-btn{{padding:10px 20px;border:1px solid #dde3e9;border-bottom:none;border-radius:8px 8px 0 0;
   background:#f0f2f5;color:#555;cursor:pointer;font-size:14px;font-weight:bold;margin-right:2px}}
 .tab-btn.active{{background:#1f3a5f;color:#fff;border-color:#1f3a5f}}
 .tab-btn:hover:not(.active){{background:#dde3e9}}
 .tab-content{{display:none;padding:16px 0}}
 .tab-content.active{{display:block}}
 .mode-badge{{display:inline-block;padding:4px 12px;border-radius:12px;font-weight:bold;font-size:13px;color:#fff;margin-left:8px}}
 .search-test-box{{background:#f7f9fb;border:1px solid #dde3e9;border-radius:8px;padding:16px;margin:12px 0}}
 .search-test-box input{{flex:1}} .search-test-box button{{white-space:nowrap}}
 #searchResults table th{{background:#2c3e50}}
</style></head><body>
<h2>FAQ 관리 <span class="mode-badge" style="background:{mode_badge_color}">{mode_badge}</span></h2>
{_admin_nav('faq')}
{'<div style="background:#fff3cd;border:1px solid #ffc107;border-radius:8px;padding:12px 16px;margin:12px 0">'
 f'승인 대기 <b>{pending_cnt}건</b>이 있습니다. '
 f'<a href="/admin/batch-extract/pending" style="color:#856404;font-weight:bold">검토하기 &rarr;</a>'
 '</div>' if pending_cnt > 0 else ''}
<p>여기서 추가·수정·삭제한 표준답변은 <b>서버 재시작 없이 바로</b> 챗봇 답변에 반영됩니다.</p>

<div class="tab-bar">
 <div class="tab-btn{' active' if default_tab=='rag' else ''}" onclick="switchTab('rag')">RAG 인덱스 ({len(rag_rows)})</div>
 <div class="tab-btn{' active' if default_tab=='manual' else ''}" onclick="switchTab('manual')">전체 FAQ ({len(rows)})</div>
 <div class="tab-btn{' active' if default_tab=='crawl' else ''}" onclick="switchTab('crawl')">크롤링 FAQ ({total_crawl_cnt}{"→" + str(len(crawl_rows)) + "건" if csearch.strip() else ""})</div>
 <div class="tab-btn{' active' if default_tab=='synonyms' else ''}" onclick="switchTab('synonyms')">동의어</div>
</div>

<!-- RAG 인덱스 탭 -->
<div id="tab-rag" class="tab-content{' active' if default_tab=='rag' else ''}">
{'<div style="background:#e8f4fd;border:1px solid #bee5eb;border-radius:8px;padding:12px 16px;margin:12px 0;color:#0c5460">'
 'RAG 모드로 전환하면 이 인덱스가 사용됩니다. 현재는 FULL 모드입니다.'
 '</div>' if retrieval_mode != 'rag' else ''}
<p>임베딩 완료되어 RAG 검색에 사용되는 FAQ 목록입니다. (active + approved + 임베딩 완료)</p>
<div style="background:#f0f4ff;border:1px solid #c5d5f5;border-radius:6px;padding:8px 14px;margin:8px 0;font-size:13px;color:#333;display:flex;gap:24px;align-items:center">
 <b>RAG 적용 최종 시점</b>
 <span><span style="color:#27ae60;font-weight:bold">크롤링</span> {crawl_rag_at or "기록 없음"}</span>
 <span><span style="color:#2980b9;font-weight:bold">FAQ</span> {faq_rag_at or "기록 없음"}</span>
</div>

<div class="toolbar">
 <a href="/admin/faq/rag-csv" class="csvbtn">RAG CSV 다운로드</a>
 <button class="csvbtn" onclick="document.getElementById('ragCsvFile').click()">RAG CSV 업로드</button>
 <form id="ragCsvForm" method="post" action="/admin/faq/rag-upload" enctype="multipart/form-data" style="display:none">
  <input type="file" id="ragCsvFile" name="file" accept=".csv" onchange="document.getElementById('ragCsvForm').submit()">
 </form>
 <form method="post" action="/admin/faq/embed-selected" style="display:none" id="ragMigrateForm">
  <input type="hidden" name="faq_ids" value="migrate">
 </form>
 <form method="post" action="/admin/sync-embeddings"
  onsubmit="this.querySelector('button').textContent='마이그레이션 중...';this.querySelector('button').disabled=true;return true;">
  <button class="csvbtn" style="background:{'#27ae60' if total_no_emb > 0 else '#999'}"
   {'disabled' if total_no_emb == 0 else ''}>미임베딩 FAQ 마이그레이션 ({total_no_emb}건)</button>
 </form>
 <form method="post" action="/admin/faq/rag-delete-all"
  onsubmit="return confirm('RAG 인덱스를 초기화할까요?\\n임베딩만 제거되며 FAQ 원본은 보존됩니다.\\n재임베딩으로 복원 가능합니다.')">
  <button class="del">인덱스 초기화</button>
 </form>
 {'<form method="post" action="/admin/faq/rag-migrate" style="display:inline">'
  '<input type="hidden" name="target" value="manual">'
  '<button type="submit" class="csvbtn" style="background:#2980b9;color:#fff"'
  " onclick=" + chr(34) + "return confirm(" + chr(39) + "추출 FAQ " + str(rag_extracted) + "건을 수동 FAQ로 이관할까요?" + chr(10) + "(동일 질문은 스킵)" + chr(39) + ")" + chr(34) + ">"
  "수동 FAQ로 이관 (" + str(rag_extracted) + "건)</button></form> "
  '<form method="post" action="/admin/faq/rag-migrate" style="display:inline">'
  '<input type="hidden" name="target" value="crawl">'
  '<button type="submit" class="csvbtn" style="background:#27ae60;color:#fff"'
  " onclick=" + chr(34) + "return confirm(" + chr(39) + "추출 FAQ " + str(rag_extracted) + "건을 크롤링 FAQ로 이관할까요?" + chr(10) + "(동일 질문은 스킵)" + chr(39) + ")" + chr(34) + ">"
  "크롤링 FAQ로 이관 (" + str(rag_extracted) + "건)</button></form>"
  if rag_extracted > 0 else ''}
 {'<form method="post" action="/admin/faq/rag-restore" style="display:inline">'
  '<input type="hidden" name="target" value="manual">'
  '<button type="submit" class="csvbtn" style="background:#2980b9;color:#fff"'
  " onclick=" + chr(34) + "return confirm(" + chr(39) + "보관된 FAQ " + str(rag_archived_manual) + "건을 전체 FAQ로 복원할까요?" + chr(39) + ")" + chr(34) + ">"
  "FAQ 복원 (" + str(rag_archived_manual) + "건)</button></form> "
  if rag_archived_manual > 0 else ''}
 {'<form method="post" action="/admin/faq/rag-restore" style="display:inline">'
  '<input type="hidden" name="target" value="crawl">'
  '<button type="submit" class="csvbtn" style="background:#27ae60;color:#fff"'
  " onclick=" + chr(34) + "return confirm(" + chr(39) + "보관된 크롤링 " + str(rag_archived_crawl) + "건을 크롤링 FAQ로 복원할까요?" + chr(39) + ")" + chr(34) + ">"
  "크롤링 복원 (" + str(rag_archived_crawl) + "건)</button></form>"
  if rag_archived_crawl > 0 else ''}
</div>

<form id='ragSelForm' method='post' action='/admin/faq/rag-delete-selected'
 onsubmit="return confirm('선택한 항목을 인덱스에서 제거할까요?\\nFAQ 원본은 보존됩니다.')"></form>
<form id='ragMigrateManualForm' method='post' action='/admin/faq/rag-migrate-selected'>
 <input type='hidden' name='target' value='manual'>
</form>
<form id='ragMigrateCrawlForm' method='post' action='/admin/faq/rag-migrate-selected'>
 <input type='hidden' name='target' value='crawl'>
</form>
<div style="display:flex;gap:8px;margin-bottom:8px;align-items:center">
 <button class='del' id='ragSelBtn' style="display:none;padding:6px 14px"
  onclick="document.getElementById('ragSelForm').submit()">선택 제거 (<span id='ragCnt'>0</span>건)</button>
 <button id='ragToFaqBtn' style="display:none;padding:6px 14px;background:#2980b9;color:#fff;border:none;border-radius:5px;cursor:pointer"
  onclick="submitMigrate('manual')">FAQ 이관 (<span id='ragToFaqCnt'>0</span>건)</button>
 <button id='ragToCrawlBtn' style="display:none;padding:6px 14px;background:#27ae60;color:#fff;border:none;border-radius:5px;cursor:pointer"
  onclick="submitMigrate('crawl')">크롤링 이관 (<span id='ragToCrawlCnt'>0</span>건)</button>
</div>

<div class="search-test-box">
 <h4 style="margin:0 0 8px;color:#1f3a5f">검색 테스트</h4>
 <div style="display:flex;gap:8px;align-items:center">
  <input type="text" id="searchTestInput" placeholder="질문을 입력하세요 (예: 배송은 얼마나 걸려요?)"
   onkeydown="if(event.key==='Enter')runSearchTest()">
  <button class="csvbtn" style="background:#2980b9" onclick="runSearchTest()">검색</button>
 </div>
 <div id="searchResults" style="margin-top:12px"></div>
</div>

<form method="get" action="/admin/faq" style="margin:12px 0;display:flex;gap:8px">
 <input type="hidden" name="rpage" value="1">
 <input type="text" name="rsearch" value="{_html.escape(rsearch)}" placeholder="FAQ 검색 (질문/답변)" style="flex:1;padding:8px 12px;border:1px solid #bbb;border-radius:6px;font-size:14px">
 <button class="btn" style="padding:8px 16px">검색</button>
 {'<a href="/admin/faq#rag" class="btn" style="padding:8px 16px;background:#888;text-decoration:none;display:inline-block">초기화</a>' if rsearch.strip() else ''}
</form>
{rag_nav}
<table><tr><th><input type='checkbox' id='ragAll'></th><th>#</th><th>source</th><th>질문</th><th>답변 (앞 80자)</th><th></th></tr>
{rag_table_rows}
</table>
{rag_nav}
</div>

<!-- 전체 FAQ 탭 -->
<div id="tab-manual" class="tab-content{' active' if default_tab=='manual' else ''}">
<h3>표준답변 목록 {"<b style='color:#2980b9'>" + str(len(rows)) + "건 검색됨</b> / " if msearch.strip() else ""}수동 {total_manual_cnt}개 · 대기 {pending_cnt}개</h3>
<div class="toolbar">
 <select id="filterStatus" onchange="filterFaq()">
  <option value="all">전체</option>
  <option value="1">사용</option>
  <option value="0">미사용</option>
 </select>
 <form method="get" action="/admin/faq" style="margin:0;display:flex;gap:4px;align-items:center">
  <input type="hidden" name="page" value="1">
  <input type="hidden" name="cpage" value="{cpage}">
  <input type="hidden" name="rpage" value="{rpage}">
  {'<input type="hidden" name="rsearch" value="' + _html.escape(rsearch) + '">' if rsearch.strip() else ''}
  {'<input type="hidden" name="csearch" value="' + _html.escape(csearch) + '">' if csearch.strip() else ''}
  <input type="text" name="msearch" id="searchBox" value="{_html.escape(msearch)}" placeholder="질문/답변 검색..."
         style="padding:6px 10px;border:1px solid #bbb;border-radius:6px;font-size:13px;width:180px">
  <button class="csvbtn" style="padding:6px 12px">검색</button>
  {'<a href="/admin/faq#manual" class="csvbtn" style="background:#888;padding:6px 12px">초기화</a>' if msearch.strip() else ''}
 </form>
 <a href="/admin/faq/csv" class="csvbtn">CSV 내려받기</a>
 <button class="csvbtn" onclick="document.getElementById('csvFile').click()">CSV 올리기 (교체)</button>
 <form id="csvForm" method="post" action="/admin/faq/upload" enctype="multipart/form-data" style="display:none">
  <input type="file" id="csvFile" name="file" accept=".csv" onchange="document.getElementById('csvForm').submit()">
 </form>
 <button class="csvbtn" style="background:#27ae60" onclick="document.getElementById('csvAppendFile').click()">CSV 추가 올리기</button>
 <form id="csvAppendForm" method="post" action="/admin/faq/upload-append" enctype="multipart/form-data" style="display:none">
  <input type="file" id="csvAppendFile" name="file" accept=".csv" onchange="document.getElementById('csvAppendForm').submit()">
 </form>
 <form method="post" action="/admin/faq/manual-embed"
  onsubmit="this.querySelector('button').textContent='임베딩 중...';this.querySelector('button').disabled=true;return true;">
  <button class="csvbtn" style="background:{'#27ae60' if manual_needs_embed else '#999'}"
   {'disabled' if not manual_needs_embed else ''}>임베딩 ({manual_no_emb}건 대기)</button>
 </form>
 <form method="post" action="/admin/faq/manual-to-rag"
  onsubmit="this.querySelector('button').textContent='임베딩 중...';this.querySelector('button').disabled=true;return true;">
  <button class="csvbtn" style="background:{'#e67e22' if manual_no_emb > 0 else '#999'};color:#fff"
   {'disabled' if manual_no_emb == 0 else ''}>전체 RAG 등록 ({manual_no_emb}건)</button>
 </form>
 <form method="post" action="/admin/faq/manual-delete-all"
  onsubmit="return confirm('수동 FAQ를 전부 삭제할까요? (DB 백업 후 진행)')">
  <button class="del">전체 삭제</button>
 </form>
</div>
<form id='manualEmbForm' method='post' action='/admin/faq/embed-selected'
 onsubmit="this.querySelector('button').textContent='임베딩 중...';this.querySelector('button').disabled=true;return true;"></form>
<form id='manualDelForm' method='post' action='/admin/faq/manual-delete-selected'
 onsubmit="return confirm('선택한 FAQ를 삭제할까요?')"></form>
<div style="display:flex;gap:8px;margin-bottom:8px;align-items:center">
 <button class='csvbtn' style="background:#27ae60;display:none" id='manualEmbBtn'
  onclick="submitManualEmb()">선택 항목 RAG 등록 (<span id='manualCnt'>0</span>건)</button>
 <button class='del' style="display:none;padding:6px 14px" id='manualDelBtn'
  onclick="submitManualDel()">선택 삭제 (<span id='manualDelCnt'>0</span>건)</button>
</div>
{manual_nav}
<table id="faqTable"><tr><th><input type='checkbox' id='manualAll'></th><th>#</th><th>상태</th><th>질문</th><th>답변</th><th></th></tr>
{faq_rows}</table>
{manual_nav}

<h3>새 FAQ 추가</h3>
<form method="post" action="/admin/faq/add">
 <div class="field"><label>질문</label><input type="text" name="question" required
   placeholder="예: 배송은 얼마나 걸리나요?"></div>
 <div class="field"><label>답변</label><textarea name="answer" rows="3" required
   placeholder="예: 주문 완료 후 영업일 기준 수도권 4~7일 소요됩니다."></textarea></div>
 <button class="add">추가하기</button>
</form>
</div>

<!-- 크롤링 FAQ 탭 -->
<div id="tab-crawl" class="tab-content{' active' if default_tab=='crawl' else ''}">
<h3>크롤링 FAQ (홈페이지 수집)</h3>
<p>수동 FAQ에서 답변을 찾지 못할 때 참고하는 보조 지식입니다.
<b>크롤링 FAQ가 꺼져 있으면</b> 챗봇에 전달되지 않아 토큰 비용이 절감됩니다.</p>

<div class="toolbar">
 <form method="post" action="/admin/faq/crawl-toggle" style="margin:0;display:flex;align-items:center;gap:8px">
  <span style="font-weight:bold">크롤링 FAQ:</span>
  <span style="font-size:16px;{'color:#27ae60' if crawl_enabled else 'color:#c0392b'}">{'ON (사용 중)' if crawl_enabled else 'OFF (미사용)'}</span>
  <button class="{'off' if crawl_enabled else 'on'}" style="margin-left:4px">{'끄기' if crawl_enabled else '켜기'}</button>
 </form>
 <form method="post" action="/admin/faq/crawl-run"
  onsubmit="this.querySelector('button').textContent='크롤링 중...';this.querySelector('button').disabled=true;return true;">
  <button class="csvbtn">lomad.co.kr 크롤링</button>
 </form>
 <form method="post" action="/admin/faq/crawl-embed"
  onsubmit="this.querySelector('button').textContent='임베딩 중...';this.querySelector('button').disabled=true;return true;">
  <button class="csvbtn" style="background:{'#27ae60' if crawl_needs_embed else '#999'}"
   {'disabled' if not crawl_needs_embed else ''}>임베딩 ({crawl_no_emb}건 대기)</button>
 </form>
 <form method="post" action="/admin/faq/crawl-delete-all"
  onsubmit="return confirm('크롤링 FAQ를 전부 삭제할까요?\\n(임베딩 있는 항목은 전체 FAQ로 이동, RAG 인덱스 유지)')">
  <button class="del">전체 삭제</button>
 </form>
</div>
<p style="font-size:12px;color:#888">{crawl_info}</p>
<p style="font-size:12px;color:#888">{crawl_stats}</p>
<p style="font-size:12px;color:#888">{crawl_emb_info}</p>
<details style="margin:6px 0 4px 0">
<summary style="cursor:pointer;font-size:12px;color:#555;font-weight:bold;user-select:none">
 크롤링 실행 이력 ({len(crawl_log_rows)}건)
</summary>
<div style="overflow-x:auto;margin-top:4px">
<table style="font-size:12px;border-collapse:collapse;min-width:480px">
<tr style="background:#f5f5f5">
 <th style="padding:3px 6px;text-align:left">시각</th>
 <th style="padding:3px 6px;text-align:left">방식</th>
 <th style="padding:3px 6px;text-align:right">FAQ</th>
 <th style="padding:3px 6px;text-align:right">임베딩</th>
 <th style="padding:3px 6px;text-align:right">RAG</th>
 <th style="padding:3px 6px;text-align:right">소요</th>
 <th style="padding:3px 6px;text-align:left">상태</th>
</tr>
{_crawl_log_html if crawl_log_rows else '<tr><td colspan="7" style="padding:6px;color:#aaa;text-align:center">실행 이력 없음</td></tr>'}
</table>
</div>
</details>
<p style="font-size:12px;color:#888">{"<b style='color:#2980b9'>" + str(len(crawl_rows)) + "건 검색됨</b> / " if csearch.strip() else ""}전체 {total_crawl_cnt}개 / 사용 {crawl_active}개 / 미사용 {crawl_inactive}개</p>
<div class="toolbar">
 <select id="crawlFilter" onchange="filterCrawl()">
  <option value="all">전체</option><option value="1">사용</option><option value="0">미사용</option>
 </select>
 <form method="get" action="/admin/faq" style="margin:0;display:flex;gap:4px;align-items:center">
  <input type="hidden" name="page" value="{page}">
  <input type="hidden" name="cpage" value="1">
  <input type="hidden" name="rpage" value="{rpage}">
  {'<input type="hidden" name="rsearch" value="' + _html.escape(rsearch) + '">' if rsearch.strip() else ''}
  {'<input type="hidden" name="msearch" value="' + _html.escape(msearch) + '">' if msearch.strip() else ''}
  <input type="text" name="csearch" id="crawlSearch" value="{_html.escape(csearch)}" placeholder="질문/답변 검색..."
         style="padding:6px 10px;border:1px solid #bbb;border-radius:6px;font-size:13px;width:180px">
  <button class="csvbtn" style="padding:6px 12px">검색</button>
  {'<a href="/admin/faq#crawl" class="csvbtn" style="background:#888;padding:6px 12px">초기화</a>' if csearch.strip() else ''}
 </form>
</div>
<form id='crawlEmbForm' method='post' action='/admin/faq/embed-selected'
 onsubmit="this.querySelector('button').textContent='임베딩 중...';this.querySelector('button').disabled=true;return true;"></form>
<form id='crawlDelForm' method='post' action='/admin/faq/crawl-delete-selected'
 onsubmit="return confirm('선택한 크롤링 FAQ를 삭제할까요?')"></form>
<div style="display:flex;gap:8px;margin-bottom:8px;align-items:center">
 <button class='csvbtn' style="background:#27ae60;display:none" id='crawlEmbBtn'
  onclick="submitCrawlEmb()">선택 항목 RAG 등록 (<span id='crawlCnt'>0</span>건)</button>
 <button class='del' style="display:none;padding:6px 14px" id='crawlDelBtn'
  onclick="submitCrawlDel()">선택 삭제 (<span id='crawlDelCnt'>0</span>건)</button>
</div>
{crawl_nav}
<table><tr><th><input type='checkbox' id='crawlAll'></th><th>#</th><th>상태</th><th>질문</th><th>답변</th><th></th></tr>
{crawl_table_rows}
</table>
{crawl_nav}
</div>

<!-- 동의어 탭 -->
<div id="tab-synonyms" class="tab-content{' active' if default_tab=='synonyms' else ''}">
<h3>동의어 관리</h3>
<p style="font-size:12px;color:#888">크롤링 FAQ 질문에 동의어를 추가하여 RAG 검색 정확도를 높입니다.<br>
동의어는 다음 크롤링 실행 시 FAQ 질문에 자동 반영됩니다.</p>

<div style="margin:12px 0">
 <button class="edt" id="synExtractBtn" onclick="extractSynonyms()" style="background:#2980b9;padding:8px 18px">동의어 빌드</button>
 <span style="font-size:12px;color:#888;margin-left:8px">Haiku 1회 호출 · 예상 비용 ~₩10</span>
</div>
<div id="synExtractResult" style="display:none;margin:12px 0">
 <div style="background:#f4f6f8;border-radius:8px;padding:0;overflow:hidden">
  <table style="width:100%;border-collapse:collapse;font-size:13px" id="synSuggestTable">
   <thead><tr style="background:#e8ecf0"><th style="padding:8px;text-align:left">카테고리</th><th style="padding:8px;text-align:left">현재 동의어</th><th style="padding:8px;text-align:left">추천 동의어</th><th style="padding:8px;width:80px">액션</th></tr></thead>
   <tbody id="synSuggestBody"></tbody>
  </table>
 </div>
 <div style="text-align:right;margin:8px 0">
  <span id="synExtractCost" style="font-size:12px;color:#888"></span>
  <button class="edt" onclick="applyAllSynonyms()" style="margin-left:8px;background:#27ae60;padding:6px 16px">전체 적용</button>
 </div>
</div>

<h4 style="color:#1f3a5f;border-bottom:2px solid #1f3a5f;padding-bottom:4px;margin:20px 0 12px">등록된 동의어</h4>
<div style="background:#f4f6f8;border-radius:8px;padding:0;overflow:hidden">
<table style="width:100%;border-collapse:collapse;font-size:13px">
 <thead><tr style="background:#e8ecf0"><th style="padding:8px;text-align:left">키워드</th><th style="padding:8px;text-align:left">동의어 (편집 가능)</th><th style="padding:8px;width:120px">액션</th></tr></thead>
 <tbody id="synCurrentBody">
  {syn_rows_html}
 </tbody>
</table>
</div>

<h4 style="color:#1f3a5f;border-bottom:2px solid #1f3a5f;padding-bottom:4px;margin:20px 0 12px">수동 추가</h4>
<div style="display:flex;gap:8px;align-items:center;margin:8px 0">
 <input type="text" id="synNewKw" placeholder="키워드" style="padding:6px 10px;border:1px solid #ccc;border-radius:4px;width:120px;font-size:13px">
 <input type="text" id="synNewVal" placeholder="동의어 (공백 구분)" style="padding:6px 10px;border:1px solid #ccc;border-radius:4px;flex:1;font-size:13px">
 <button class="edt" style="padding:6px 14px;font-size:13px;background:#1f3a5f" onclick="addSynonym()">추가</button>
</div>
</div>

<!-- 수정 모달 (수동/크롤링) -->
<div id="editModal" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.4);z-index:99">
<div style="background:#fff;max-width:560px;margin:80px auto;padding:24px;border-radius:10px">
<h3 style="margin-top:0">FAQ 수정</h3>
<form method="post" action="/admin/faq/edit">
 <input type="hidden" id="edit_id" name="faq_id">
 <div class="field"><label>질문</label><input type="text" id="edit_q" name="question" required></div>
 <div class="field"><label>답변</label><textarea id="edit_a" name="answer" rows="4" required></textarea></div>
 <button class="add">저장</button>
 <button type="button" onclick="closeEdit()" style="margin-left:8px;padding:10px 18px;border:1px solid #bbb;border-radius:6px;background:#fff;cursor:pointer">취소</button>
</form>
</div></div>

<!-- RAG 수정 모달 -->
<div id="ragEditModal" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.4);z-index:99">
<div style="background:#fff;max-width:560px;margin:80px auto;padding:24px;border-radius:10px">
<h3 style="margin-top:0">RAG FAQ 수정</h3>
<p style="font-size:12px;color:#888;margin-top:-8px">질문이 변경되면 자동으로 재임베딩됩니다.</p>
<form method="post" action="/admin/faq/rag-edit">
 <input type="hidden" id="rag_edit_id" name="faq_id">
 <div class="field"><label>질문</label><input type="text" id="rag_edit_q" name="question" required></div>
 <div class="field"><label>답변</label><textarea id="rag_edit_a" name="answer" rows="4" required></textarea></div>
 <button class="add">저장</button>
 <button type="button" onclick="closeRagEdit()" style="margin-left:8px;padding:10px 18px;border:1px solid #bbb;border-radius:6px;background:#fff;cursor:pointer">취소</button>
</form>
</div></div>

<script>
function switchTab(tab){{
 document.querySelectorAll('.tab-btn').forEach(function(b,i){{
  var tabs=['rag','manual','crawl','synonyms'];
  b.classList.toggle('active', tabs[i]===tab);
 }});
 document.querySelectorAll('.tab-content').forEach(function(c){{ c.classList.remove('active'); }});
 document.getElementById('tab-'+tab).classList.add('active');
 history.replaceState(null,null,'#'+tab);
}}
// URL 해시로 탭 복원
(function(){{
 var hash=location.hash.replace('#','');
 if(['rag','manual','crawl','synonyms'].indexOf(hash)>=0) switchTab(hash);
 else if(location.search.indexOf('tab=synonyms')>=0) switchTab('synonyms');
}})();

function openEdit(id, btn){{
 var tr=btn.closest('tr'), tds=tr.querySelectorAll('td');
 document.getElementById('edit_id').value=id;
 document.getElementById('edit_q').value=tds[3].textContent;
 document.getElementById('edit_a').value=tds[4].textContent;
 document.getElementById('editModal').style.display='block';
}}
function closeEdit(){{ document.getElementById('editModal').style.display='none'; }}
function filterFaq(){{
 var status=document.getElementById('filterStatus').value;
 document.querySelectorAll('.faqrow').forEach(function(tr){{
  var act=tr.getAttribute('data-active');
  tr.style.display=(status==='all'||act===status)?'':'none';
 }});
}}
function filterCrawl(){{
 var status=document.getElementById('crawlFilter').value;
 document.querySelectorAll('.crawlrow').forEach(function(tr){{
  var act=tr.getAttribute('data-active');
  tr.style.display=(status==='all'||act===status)?'':'none';
 }});
}}
function runSearchTest(){{
 var q=document.getElementById('searchTestInput').value.trim();
 if(!q) return;
 var box=document.getElementById('searchResults');
 box.innerHTML='<p style="color:#888">검색 중...</p>';
 fetch('/admin/faq/search-test',{{
  method:'POST',
  headers:{{'Content-Type':'application/json'}},
  body:JSON.stringify({{query:q}})
 }})
 .then(function(r){{ return r.json(); }})
 .then(function(data){{
  if(!data.results||data.results.length===0){{
   box.innerHTML='<p style="color:#888">검색 결과가 없습니다.</p>';
   return;
  }}
  var html='<table><tr><th style="width:60px">순위</th><th style="width:80px">유사도</th>'
   +'<th style="width:70px">source</th><th>질문</th><th>답변</th></tr>';
  data.results.forEach(function(r,i){{
   var scoreColor=r.score>=0.92?'#27ae60':r.score>=0.55?'#2980b9':'#c0392b';
   var srcLabel=(r.source==='manual'||r.source==='_archived_manual')?'수동':(r.source==='crawl'||r.source==='_archived_crawl')?'크롤링':'추출';
   html+='<tr><td>'+(i+1)+'</td>'
    +'<td><b style="color:'+scoreColor+'">'+r.score.toFixed(4)+'</b></td>'
    +'<td>'+srcLabel+'</td>'
    +'<td>'+escHtml(r.question)+'</td>'
    +'<td>'+escHtml(r.answer)+'</td></tr>';
  }});
  html+='</table>';
  box.innerHTML=html;
 }})
 .catch(function(e){{
  box.innerHTML='<p style="color:#c0392b">오류: '+e.message+'</p>';
 }});
}}
function escHtml(s){{
 var d=document.createElement('div'); d.textContent=s; return d.innerHTML;
}}
function openRagEdit(id, btn){{
 var tr=btn.closest('tr'), tds=tr.querySelectorAll('td');
 document.getElementById('rag_edit_id').value=id;
 document.getElementById('rag_edit_q').value=tds[3].textContent;
 document.getElementById('rag_edit_a').value=tds[4].getAttribute('data-full')||tds[4].textContent;
 document.getElementById('ragEditModal').style.display='block';
}}
function closeRagEdit(){{ document.getElementById('ragEditModal').style.display='none'; }}
(function(){{
  var all=document.getElementById('ragAll');
  var chks=document.querySelectorAll('.rag-chk');
  var btn=document.getElementById('ragSelBtn');
  var cnt=document.getElementById('ragCnt');
  var faqBtn=document.getElementById('ragToFaqBtn');
  var faqCnt=document.getElementById('ragToFaqCnt');
  var crawlBtn=document.getElementById('ragToCrawlBtn');
  var crawlCnt=document.getElementById('ragToCrawlCnt');
  function upd(){{
    var n=document.querySelectorAll('.rag-chk:checked').length;
    cnt.textContent=n;btn.style.display=n>0?'inline-block':'none';
    // source별 선택 건수
    var fN=0,cN=0;
    document.querySelectorAll('.rag-chk:checked').forEach(function(c){{
      var src=c.closest('tr').querySelector('td:nth-child(3) span');
      if(src){{var t=src.textContent;if(t==='추출')fN++;if(t==='추출')cN++;}}
    }});
    if(faqBtn){{faqCnt.textContent=fN;faqBtn.style.display=fN>0?'inline-block':'none';}}
    if(crawlBtn){{crawlCnt.textContent=cN;crawlBtn.style.display=cN>0?'inline-block':'none';}}
  }}
  all.addEventListener('change',function(){{chks.forEach(function(c){{c.checked=all.checked;}});upd();}});
  chks.forEach(function(c){{c.addEventListener('change',upd);}});
}})();
function submitMigrate(target){{
  var labels={{'manual':'수동 FAQ','crawl':'크롤링 FAQ'}};
  if(!confirm('선택한 추출 항목을 '+labels[target]+'로 이관할까요?\\n(동일 질문은 스킵)'))return;
  var formId=target==='manual'?'ragMigrateManualForm':'ragMigrateCrawlForm';
  var form=document.getElementById(formId);
  form.querySelectorAll('input[name=faq_ids]').forEach(function(e){{e.remove();}});
  document.querySelectorAll('.rag-chk:checked').forEach(function(c){{
    var inp=document.createElement('input');inp.type='hidden';inp.name='faq_ids';inp.value=c.value;
    form.appendChild(inp);
  }});
  form.submit();
}}
(function(){{
  var all=document.getElementById('manualAll');
  var chks=document.querySelectorAll('.manual-chk');
  var embBtn=document.getElementById('manualEmbBtn');
  var embCnt=document.getElementById('manualCnt');
  var delBtn=document.getElementById('manualDelBtn');
  var delCnt=document.getElementById('manualDelCnt');
  function upd(){{var n=document.querySelectorAll('.manual-chk:checked').length;
    embCnt.textContent=n;embBtn.style.display=n>0?'inline-block':'none';
    delCnt.textContent=n;delBtn.style.display=n>0?'inline-block':'none';}}
  all.addEventListener('change',function(){{chks.forEach(function(c){{c.checked=all.checked;}});upd();}});
  chks.forEach(function(c){{c.addEventListener('change',upd);}});
}})();
function submitFormWithChecked(formId,chkClass){{
  var form=document.getElementById(formId);
  form.querySelectorAll('input[name=faq_ids]').forEach(function(e){{e.remove();}});
  document.querySelectorAll('.'+chkClass+':checked').forEach(function(c){{
    var inp=document.createElement('input');inp.type='hidden';inp.name='faq_ids';inp.value=c.value;
    form.appendChild(inp);
  }});
  form.submit();
}}
function submitManualEmb(){{submitFormWithChecked('manualEmbForm','manual-chk');}}
function submitManualDel(){{submitFormWithChecked('manualDelForm','manual-chk');}}
function submitCrawlEmb(){{submitFormWithChecked('crawlEmbForm','crawl-chk');}}
function submitCrawlDel(){{submitFormWithChecked('crawlDelForm','crawl-chk');}}
// ── 동의어 탭 JS ──
async function extractSynonyms(){{
  var btn=document.getElementById('synExtractBtn');
  btn.textContent='추출 중...';btn.disabled=true;
  try{{
    var r=await fetch('/admin/synonyms/extract',{{method:'POST'}});
    var d=await r.json();
    if(d.error){{showToast(d.error,'error');return;}}
    document.getElementById('synExtractCost').textContent='비용: ₩'+d.cost_krw;
    var tb=document.getElementById('synSuggestBody');tb.innerHTML='';
    d.results.forEach(function(item){{
      var tr=document.createElement('tr');
      tr.dataset.keyword=item.keyword;tr.dataset.suggested=item.suggested;
      tr.innerHTML='<td style="padding:6px 8px;font-weight:bold">'+item.keyword+'</td>'
        +'<td style="padding:6px 8px;color:#888">'+(item.current||'(없음)')+'</td>'
        +'<td style="padding:6px 8px"><input type="text" value="'+item.suggested+'" style="width:100%;padding:4px 8px;border:1px solid #ccc;border-radius:4px;font-size:13px" data-sug-input></td>'
        +'<td style="padding:6px 8px">'+(item.changed?'<button class="edt" style="padding:4px 10px;font-size:12px;background:#27ae60" onclick="applySingle(this)">적용</button>':'<span style="color:#888">-</span>')+'</td>';
      tb.appendChild(tr);
    }});
    document.getElementById('synExtractResult').style.display='block';
    showToast('동의어 추출 완료','success');
  }}catch(e){{showToast('추출 실패: '+e,'error');}}
  finally{{btn.textContent='동의어 빌드';btn.disabled=false;}}
}}
async function applySingle(btn){{
  var tr=btn.closest('tr');
  var kw=tr.dataset.keyword;
  var syn=tr.querySelector('[data-sug-input]').value.trim();
  if(!syn)return;
  var r=await fetch('/admin/synonyms/apply',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{keyword:kw,synonyms:syn}})}});
  var d=await r.json();
  if(d.ok){{showToast(kw+' 적용 완료','success');btn.textContent='완료';btn.disabled=true;btn.style.background='#999';refreshCurrentTable();}}
}}
async function applyAllSynonyms(){{
  var rows=document.querySelectorAll('#synSuggestBody tr');
  var items=[];
  rows.forEach(function(tr){{
    var inp=tr.querySelector('[data-sug-input]');
    if(inp&&inp.value.trim())items.push({{keyword:tr.dataset.keyword,synonyms:inp.value.trim()}});
  }});
  if(!items.length)return;
  var r=await fetch('/admin/synonyms/apply-all',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{items:items}})}});
  var d=await r.json();
  if(d.ok){{showToast(d.count+'건 일괄 적용 완료','success');refreshCurrentTable();
    rows.forEach(function(tr){{var b=tr.querySelector('button');if(b){{b.textContent='완료';b.disabled=true;b.style.background='#999';}}}});
  }}
}}
async function saveSynonym(btn){{
  var tr=btn.closest('tr');var kw=tr.dataset.kw;
  var syn=tr.querySelector('[data-syn-input]').value.trim();
  if(!syn)return;
  var r=await fetch('/admin/synonyms/save',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{keyword:kw,synonyms:syn}})}});
  var d=await r.json();
  if(d.ok)showToast(kw+' 저장 완료','success');
}}
async function deleteSynonym(btn){{
  var tr=btn.closest('tr');var kw=tr.dataset.kw;
  if(!confirm(kw+' 동의어를 삭제할까요?'))return;
  var r=await fetch('/admin/synonyms/delete',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{keyword:kw}})}});
  var d=await r.json();
  if(d.ok){{tr.remove();showToast(kw+' 삭제 완료','success');}}
}}
async function addSynonym(){{
  var kw=document.getElementById('synNewKw').value.trim();
  var syn=document.getElementById('synNewVal').value.trim();
  if(!kw||!syn){{showToast('키워드와 동의어를 입력해주세요','error');return;}}
  var r=await fetch('/admin/synonyms/save',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{keyword:kw,synonyms:syn}})}});
  var d=await r.json();
  if(d.ok){{showToast(kw+' 추가 완료','success');document.getElementById('synNewKw').value='';document.getElementById('synNewVal').value='';refreshCurrentTable();}}
}}
async function refreshCurrentTable(){{
  var r=await fetch('/admin/synonyms');var list=await r.json();
  var tb=document.getElementById('synCurrentBody');tb.innerHTML='';
  if(!list.length){{tb.innerHTML='<tr><td colspan="3" style="padding:12px;color:#888;text-align:center">등록된 동의어가 없습니다.</td></tr>';return;}}
  list.forEach(function(item){{
    var tr=document.createElement('tr');tr.dataset.kw=item.keyword;
    tr.innerHTML='<td style="padding:6px 8px;font-weight:bold">'+item.keyword+'</td>'
      +'<td style="padding:6px 8px"><input type="text" value="'+item.synonyms+'" style="width:100%;padding:4px 8px;border:1px solid #ccc;border-radius:4px;font-size:13px" data-syn-input></td>'
      +'<td style="padding:6px 8px;white-space:nowrap"><button class="edt" style="padding:4px 10px;font-size:12px" onclick="saveSynonym(this)">저장</button> <button class="del" style="padding:4px 10px;font-size:12px" onclick="deleteSynonym(this)">삭제</button></td>';
    tb.appendChild(tr);
  }});
}}
(function(){{
  var all=document.getElementById('crawlAll');
  var chks=document.querySelectorAll('.crawl-chk');
  var embBtn=document.getElementById('crawlEmbBtn');
  var embCnt=document.getElementById('crawlCnt');
  var delBtn=document.getElementById('crawlDelBtn');
  var delCnt=document.getElementById('crawlDelCnt');
  function upd(){{var n=document.querySelectorAll('.crawl-chk:checked').length;
    embCnt.textContent=n;embBtn.style.display=n>0?'inline-block':'none';
    delCnt.textContent=n;delBtn.style.display=n>0?'inline-block':'none';}}
  all.addEventListener('change',function(){{chks.forEach(function(c){{c.checked=all.checked;}});upd();}});
  chks.forEach(function(c){{c.addEventListener('change',upd);}});
}})();
</script>
{toast_html()}</body></html>"""


@app.post("/admin/faq/search-test")
async def admin_faq_search_test(request: Request):
    """검색 테스트: 질문을 임베딩 검색하여 TOP5 결과를 JSON 반환 (LLM 호출 없음)."""
    body = await request.json()
    query = body.get("query", "").strip()
    if not query:
        return JSONResponse({"results": []})
    results = search_faq(query, top_k=5)
    return JSONResponse({"results": [
        {"score": s, "faq_id": fid, "question": q, "answer": a, "source": src}
        for s, fid, q, a, src in results
    ]})


@app.post("/admin/faq/manual-embed")
async def admin_faq_manual_embed():
    """수동 FAQ 중 임베딩 미완료 건만 인코딩 + 인덱스 리로드."""
    enc_cnt, enc_sec = encode_missing()
    reload_index()
    from datetime import datetime as _dt
    set_setting("last_faq_embed_at", _dt.now().strftime("%Y-%m-%d %H:%M:%S"))
    return redirect_with_msg("/admin/faq#manual", "임베딩 완료")


@app.post("/admin/faq/manual-to-rag")
async def admin_faq_manual_to_rag():
    """전체 FAQ 전체를 임베딩하여 RAG 인덱스에 등록."""
    enc_cnt, enc_sec = encode_missing()
    reload_index()
    from datetime import datetime as _dt
    set_setting("last_faq_embed_at", _dt.now().strftime("%Y-%m-%d %H:%M:%S"))
    print(f"[전체 RAG 등록] {enc_cnt}건 임베딩 · {enc_sec:.1f}초 → 인덱스 {len(INDEX['ids'])}건")
    return redirect_with_msg("/admin/faq#manual", "RAG 등록 완료")


@app.post("/admin/faq/add")
async def admin_faq_add(question: str = Form(...), answer: str = Form(...)):
    q, a = question.strip(), answer.strip()
    if q and a:
        con = db()
        try:
            emb = embed_single(q)
        except Exception:
            emb = None
        con.execute("INSERT INTO faq (question, answer, active, source, status, embedding) VALUES (?, ?, 1, 'manual', 'approved', ?)", (q, a, emb))
        con.commit()
        con.close()
        reload_index()
    return redirect_with_msg("/admin/faq#manual", "FAQ 추가 완료")


@app.post("/admin/faq/edit")
async def admin_faq_edit(faq_id: int = Form(...), question: str = Form(...), answer: str = Form(...)):
    q, a = question.strip(), answer.strip()
    if q and a:
        con = db()
        try:
            emb = embed_single(q)
        except Exception:
            emb = None
        if emb:
            con.execute("UPDATE faq SET question=?, answer=?, embedding=? WHERE id=?", (q, a, emb, faq_id))
        else:
            con.execute("UPDATE faq SET question=?, answer=? WHERE id=?", (q, a, faq_id))
        con.commit()
        con.close()
        reload_index()
    return redirect_with_msg("/admin/faq#manual", "FAQ 수정 완료")


@app.post("/admin/faq/toggle")
async def admin_faq_toggle(faq_id: int = Form(...)):
    con = db()
    con.execute("UPDATE faq SET active = CASE WHEN active=1 THEN 0 ELSE 1 END WHERE id=?", (faq_id,))
    con.commit()
    con.close()
    reload_index()
    return redirect_with_msg("/admin/faq#manual", "FAQ 상태 변경 완료")


@app.post("/admin/faq/to-manual")
async def admin_faq_to_manual(faq_id: int = Form(...)):
    con = db()
    con.execute("UPDATE faq SET source='manual' WHERE id=?", (faq_id,))
    con.commit()
    con.close()
    reload_index()
    return redirect_with_msg("/admin/faq#manual", "수동 FAQ로 전환 완료")


@app.post("/admin/faq/crawl-embed")
async def admin_faq_crawl_embed():
    """크롤링 FAQ 중 임베딩 미완료 건만 인코딩 + 인덱스 리로드."""
    enc_cnt, enc_sec = encode_missing()
    reload_index()
    set_setting("last_crawl_embed_time", f"{enc_cnt}건 · {enc_sec:.1f}초")
    return redirect_with_msg("/admin/faq#crawl", "크롤링 FAQ 임베딩 완료")


@app.post("/admin/faq/crawl-delete-all")
async def admin_faq_crawl_delete_all():
    """크롤링 FAQ 전체 삭제 (임베딩 있으면 보관→RAG 유지, 없으면 삭제)."""
    con = db()
    con.execute("UPDATE faq SET source='_archived_crawl' WHERE source='crawl' AND embedding IS NOT NULL")
    con.execute("DELETE FROM faq WHERE source='crawl'")
    con.commit()
    con.close()
    reload_index()
    return redirect_with_msg("/admin/faq#crawl", "크롤링 FAQ 전체 삭제 완료")


@app.post("/admin/faq/manual-delete-selected")
async def admin_faq_manual_delete_selected(request: Request):
    """수동 FAQ 선택 삭제 (임베딩 있으면 보관→RAG 유지, 없으면 삭제)."""
    form = await request.form()
    faq_ids = form.getlist("faq_ids")
    if faq_ids:
        con = db()
        placeholders = ",".join("?" for _ in faq_ids)
        ids = [int(i) for i in faq_ids]
        con.execute(f"UPDATE faq SET source='_archived_manual' WHERE id IN ({placeholders}) AND source='manual' AND embedding IS NOT NULL", ids)
        con.execute(f"DELETE FROM faq WHERE id IN ({placeholders}) AND source='manual'", ids)
        con.commit()
        con.close()
        reload_index()
    return redirect_with_msg("/admin/faq#manual", "선택 FAQ 삭제 완료")


@app.post("/admin/faq/manual-delete-all")
async def admin_faq_manual_delete_all():
    """수동 FAQ 전체 삭제 (임베딩 있으면 보관→RAG 유지, 없으면 삭제)."""
    auto_backup("수동 FAQ 전체 삭제")
    con = db()
    con.execute("UPDATE faq SET source='_archived_manual' WHERE source='manual' AND (status='approved' OR status IS NULL) AND embedding IS NOT NULL")
    con.execute("DELETE FROM faq WHERE source='manual' AND (status='approved' OR status IS NULL)")
    con.commit()
    con.close()
    reload_index()
    return redirect_with_msg("/admin/faq#manual", "전체 FAQ 삭제 완료")


@app.post("/admin/faq/crawl-delete-selected")
async def admin_faq_crawl_delete_selected(request: Request):
    """크롤링 FAQ 선택 삭제 (임베딩 있으면 보관→RAG 유지, 없으면 삭제)."""
    form = await request.form()
    faq_ids = form.getlist("faq_ids")
    if faq_ids:
        con = db()
        placeholders = ",".join("?" for _ in faq_ids)
        ids = [int(i) for i in faq_ids]
        con.execute(f"UPDATE faq SET source='_archived_crawl' WHERE id IN ({placeholders}) AND source='crawl' AND embedding IS NOT NULL", ids)
        con.execute(f"DELETE FROM faq WHERE id IN ({placeholders}) AND source='crawl'", ids)
        con.commit()
        con.close()
        reload_index()
    return redirect_with_msg("/admin/faq#crawl", "선택 FAQ 삭제 완료")


@app.post("/admin/faq/crawl-toggle")
async def admin_faq_crawl_toggle():
    con = db()
    cur = con.execute("SELECT value FROM settings WHERE key='crawl_faq_enabled'").fetchone()
    new_val = "0" if (cur and cur[0] == "1") else "1"
    con.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES ('crawl_faq_enabled', ?, datetime('now','localtime')) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (new_val,),
    )
    con.commit()
    con.close()
    return redirect_with_msg("/admin/faq#crawl", "크롤링 FAQ 상태 변경 완료")


def _do_crawl_inner(trigger: str = "manual") -> str:
    """[내부] 크롤링 실제 로직. _run_crawl_job()을 통해 호출."""
    import urllib.request
    from datetime import datetime as _dt

    BASE = "https://lomad.co.kr"
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}

    def fetch(path):
        req = urllib.request.Request(BASE + path, headers=headers)
        return urllib.request.urlopen(req, timeout=20).read().decode("utf-8", errors="ignore")

    def parse_json_block(html_text, key):
        """HTML에서 "key": {...} JSON 블록을 추출해 파싱"""
        pattern = f'"{key}"' + r'\s*:\s*\{"'
        pm = re.search(pattern, html_text)
        if not pm:
            return {}
        start = pm.start() + len(f'"{key}":')
        while start < len(html_text) and html_text[start] == ' ':
            start += 1
        depth, end = 0, start
        for i in range(start, min(start + 500000, len(html_text))):
            if html_text[i] == '{':
                depth += 1
            elif html_text[i] == '}':
                depth -= 1
            if depth == 0:
                end = i + 1
                break
        try:
            return json.loads(html_text[start:end])
        except (json.JSONDecodeError, ValueError):
            return {}

    # ── 가격 표시·구간 헬퍼 ──
    PRICE_BOUNDARIES = [50_0000, 100_0000, 200_0000, 300_0000, 500_0000, 1000_0000, 2000_0000]
    MONTHLY_BOUNDARIES = [3_0000, 5_0000, 10_0000, 15_0000, 20_0000, 30_0000]

    def fmt_wan(price):
        """가격을 만원 단위 문자열로 변환"""
        if price >= 1_0000_0000:
            return f"{price // 1_0000_0000}억원" if price % 1_0000_0000 == 0 else f"{price / 1_0000_0000:.1f}억원"
        if price >= 1_0000:
            v = price // 1_0000
            return f"{v}만원"
        return f"{price:,}원"

    def pick_price_ranges(products):
        """카테고리 상품 가격 분포에서 의미 있는 (이하, 이상) 구간 반환"""
        prices = sorted(p["price"] for p in products if p["price"] > 0)
        if len(prices) < 2:
            return [], []
        lo_bounds = [b for b in PRICE_BOUNDARIES if sum(1 for pr in prices if pr <= b) >= 1 and b < prices[-1]]
        hi_bounds = [b for b in PRICE_BOUNDARIES if sum(1 for pr in prices if pr >= b) >= 1 and b > prices[0]]
        # 최대 2개씩 (분포 양 끝)
        return lo_bounds[:2], hi_bounds[-2:]

    def pick_monthly_ranges(products):
        """m36 기반 월납입 의미 있는 구간 반환"""
        vals = sorted(p["m36"] for p in products if p.get("m36") and p["m36"] > 0)
        if len(vals) < 2:
            return []
        return [b for b in MONTHLY_BOUNDARIES if sum(1 for v in vals if v <= b) >= 1 and b < vals[-1]][:2]

    def extract_products(html_text):
        """SSR 페이지에서 상품 + 가격 + 할인 정보 추출"""
        product_blocks = re.findall(
            r'"product_id"\s*:\s*(\d+)[^{}]*"product_name"\s*:\s*"([^"]*)"', html_text
        )
        brand_map = dict(re.findall(
            r'"product_id"\s*:\s*(\d+).*?"brand_name"\s*:\s*"([^"]*)"', html_text
        ))
        # is_new 추출
        new_map = dict(re.findall(
            r'"product_id"\s*:\s*(\d+).*?"is_new"\s*:\s*(true|false|\d)', html_text
        ))
        price_data = parse_json_block(html_text, "prices")

        products, seen = [], set()
        for pid, name in product_blocks:
            if pid in seen or not name:
                continue
            seen.add(pid)
            pp = price_data.get(pid, {})
            p1 = pp.get("1", {})
            price = p1.get("totalPrice", 0)
            if price <= 0:
                continue

            # 할인 정보
            before_price = p1.get("beforeDiscountTotalPrice", 0)
            discount_rate = p1.get("discountRate", 0)
            # 36개월 기준 할인율도 체크 (종종 36개월에만 할인 적용)
            p36 = pp.get("36", {})
            disc36 = p36.get("discountRate", 0)
            best_discount = max(discount_rate, disc36)

            products.append({
                "id": pid, "name": name,
                "brand": brand_map.get(pid, ""),
                "price": price,
                "before_price": before_price if before_price > price else 0,
                "discount": best_discount,
                "is_new": new_map.get(pid, "0") in ("true", "1"),
                "m12": pp.get("12", {}).get("monthPrice", 0),
                "m24": pp.get("24", {}).get("monthPrice", 0),
                "m36": pp.get("36", {}).get("monthPrice", 0),
                "m48": pp.get("48", {}).get("monthPrice", 0),
                "m60": pp.get("60", {}).get("monthPrice", 0),
                "url": f"{BASE}/shop/detail?product_id={pid}",
            })
        return products

    def fetch_likes(product_ids):
        """상세 페이지를 병렬 크롤링하여 상품별 좋아요 수 수집"""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        likes_map = {}

        def _get_likes(pid):
            try:
                html = fetch(f"/shop/detail?product_id={pid}")
                m = re.search(
                    rf'product-id="{pid}"[^>]*aria-label="상품 좋아요"[^>]*>.*?like-count">(\d+)<',
                    html, re.DOTALL
                )
                return pid, int(m.group(1)) if m else 0
            except Exception:
                return pid, 0

        with ThreadPoolExecutor(max_workers=15) as pool:
            futures = {pool.submit(_get_likes, pid): pid for pid in product_ids}
            for f in as_completed(futures):
                pid, cnt = f.result()
                likes_map[pid] = cnt
        return likes_map

    def extract_brands(html_text):
        """브랜드 페이지에서 브랜드 목록 추출"""
        brands = re.findall(
            r'"brand_id"\s*:\s*(\d+).*?"brand_name"\s*:\s*"([^"]*)".*?"brand_name_ko"\s*:\s*"([^"]*)"',
            html_text
        )
        if not brands:
            # 대안 패턴
            brands = re.findall(r'"brand_name"\s*:\s*"([^"]+)".*?"brand_name_ko"\s*:\s*"([^"]*)"', html_text)
            brands = [(str(i), b[0], b[1]) for i, b in enumerate(brands)]
        return brands

    crawl_faqs = []
    all_products = []
    sale_products = []
    new_products = []
    best_products = []
    pattern_faq_count = 0

    # 동의어 로드 (FAQ 질문 보강용)
    ensure_synonyms_table()
    _syn_con = db()
    _syn_rows = _syn_con.execute("SELECT keyword, synonyms FROM synonyms").fetchall()
    _syn_con.close()
    syn_map = {r[0]: r[1] for r in _syn_rows}
    def _syn_suffix(name):
        s = syn_map.get(name, "")
        return f" ({s})" if s else ""
    start_time = _dt.now()

    try:
        # ━━━ 1. 회사 기본 정보 ━━━
        crawl_faqs = [
            ("로마드 고객센터 전화번호가 어떻게 되나요?",
             "고객센터 전화번호는 02-523-0615이며, 평일 10:00~18:00 (토, 일, 공휴일 휴무)에 운영됩니다.\n이메일: official@liche.co.kr\n팩스: 02-525-0613"),
            ("로마드 회사 정보를 알려주세요",
             "회사명: (주)리체\n대표이사: 김홍규\n주소: 서울특별시 서초구 바우뫼로 162, 3층\n사업자등록번호: 723-86-01708\n통신판매업신고: 2022-서울서초-1820\n개인정보보호책임자: 이진규 (운영팀)"),
            ("어떤 카테고리의 제품을 판매하나요?",
             "가구(FURNITURE), 조명(LIGHTING), 오디오(AUDIO), 가전(HOME APPLIANCES), 리빙(LIFE), 키친(KITCHEN), 홈데코(HOME DECO), 욕실(BATH) 총 8개 카테고리의 하이엔드 수입 제품을 판매합니다.\n홈페이지: https://lomad.co.kr"),
            ("위시템 신청은 어떻게 하나요?",
             "로마드에 없는 상품도 위시템 신청을 통해 요청하실 수 있습니다.\n신청 페이지: https://lomad.co.kr/survey/wishlist"),
            ("개인정보는 어떻게 처리되나요?",
             "문의 시 이름, 이메일, 휴대폰 번호가 수집되며 문의 후 1년간 보관됩니다.\n상세: https://lomad.co.kr/privacy"),
            ("B2B 구매도 가능한가요?",
             "네, B2B 구매가 가능합니다. 홈페이지의 B2B 구매문의를 통해 별도 상담을 받으실 수 있습니다."),
            ("스타트업 패키지가 무엇인가요?",
             "스타트업을 위한 사무용 가구·인테리어 패키지 서비스입니다.\n상세: https://lomad.co.kr/event/220506"),
        ]

        # ━━━ 2. 브랜드 목록 수집 ━━━
        try:
            brand_html = fetch("/brand")
            brand_names = re.findall(r'"brand_name"\s*:\s*"([^"]+)"', brand_html)
            brand_names_ko = re.findall(r'"brand_name_ko"\s*:\s*"([^"]*)"', brand_html)
            unique_brands = []
            seen_b = set()
            for i, bn in enumerate(brand_names):
                if bn not in seen_b:
                    seen_b.add(bn)
                    ko = brand_names_ko[i] if i < len(brand_names_ko) and brand_names_ko[i] else ""
                    unique_brands.append(f"{bn}({ko})" if ko else bn)
            if unique_brands:
                # 주요 브랜드 상위 50개 + 전체 수
                top_brands = ", ".join(unique_brands[:50])
                crawl_faqs.append((
                    "어떤 브랜드가 입점해 있나요?",
                    f"총 {len(unique_brands)}개 브랜드가 입점해 있습니다.\n"
                    f"주요 브랜드: {top_brands} 등\n"
                    f"전체 브랜드: https://lomad.co.kr/brand"
                ))
                print(f"[크롤링/브랜드] {len(unique_brands)}개")
        except Exception as e:
            print(f"[크롤링/브랜드 오류] {e}")

        # ━━━ 3. BEST 상품 ━━━
        try:
            html = fetch("/shop/best")
            best_products = extract_products(html)
            all_products.extend([(p, "BEST 인기상품") for p in best_products])
            print(f"[크롤링/BEST] {len(best_products)}개")
        except Exception as e:
            print(f"[크롤링/BEST 오류] {e}")

        # ━━━ 4. NEW 신상품 ━━━
        try:
            html = fetch("/shop/new")
            new_products = extract_products(html)
            all_products.extend([(p, "NEW 신상품") for p in new_products])
            print(f"[크롤링/NEW] {len(new_products)}개")
        except Exception as e:
            print(f"[크롤링/NEW 오류] {e}")

        # ━━━ 5. SALE 할인상품 ━━━
        try:
            html = fetch("/shop/sale")
            sale_products = extract_products(html)
            all_products.extend([(p, "SALE 할인") for p in sale_products])
            print(f"[크롤링/SALE] {len(sale_products)}개")
        except Exception as e:
            print(f"[크롤링/SALE 오류] {e}")

        # ━━━ 6. 카테고리별 상품 ━━━
        categories = [
            (1, "가구"), (2, "조명"), (3, "오디오"), (4, "가전"),
            (5, "리빙"), (6, "키친"), (7, "홈데코"), (8, "욕실"),
        ]
        for cat_id, cat_name in categories:
            try:
                html = fetch(f"/shop/?p_category_id={cat_id}")
                products = extract_products(html)
                all_products.extend([(p, cat_name) for p in products])
                print(f"[크롤링/{cat_name}] {len(products)}개")
            except Exception as e:
                print(f"[크롤링/{cat_name} 오류] {e}")

        # ━━━ 6.5 좋아요 수 병렬 수집 ━━━
        unique_pids = list({p["id"] for p, _ in all_products})
        print(f"[크롤링/좋아요] {len(unique_pids)}개 상품 좋아요 수집 시작...")
        likes_map = fetch_likes(unique_pids)
        liked_count = sum(1 for v in likes_map.values() if v > 0)
        print(f"[크롤링/좋아요] 완료 — {liked_count}개 상품에 좋아요 존재")
        # products에 likes 주입
        for prod, _ in all_products:
            prod["likes"] = likes_map.get(prod["id"], 0)

        # ━━━ 7. 할인 요약 FAQ 생성 ━━━
        discounted = [p for p in sale_products if p["discount"] > 0]
        if discounted:
            disc_lines = []
            for p in sorted(discounted, key=lambda x: -x["discount"])[:10]:
                bp = f'{p["brand"]} ' if p["brand"] else ""
                disc_lines.append(
                    f"· {bp}{p['name']}: {p['discount']}% 할인 → {p['price']:,}원 ({p['url']})"
                )
            crawl_faqs.append((
                "현재 할인 중인 상품이 있나요?",
                f"현재 {len(discounted)}개 상품이 할인 중입니다.\n\n"
                + "\n".join(disc_lines) + "\n\n"
                f"전체 할인 상품: https://lomad.co.kr/shop/sale\n"
                f"가격은 변동될 수 있으니 상세페이지에서 최신 가격을 확인해 주세요."
            ))

        # ━━━ 8. 인기상품 요약 FAQ ━━━
        if best_products:
            best_lines = []
            for p in best_products[:10]:
                bp = f'{p["brand"]} ' if p["brand"] else ""
                m36 = f', 36개월 월 {p["m36"]:,}원' if p["m36"] else ""
                best_lines.append(f"· {bp}{p['name']}: {p['price']:,}원{m36} ({p['url']})")
            crawl_faqs.append((
                "인기 상품이 뭐가 있나요?",
                f"현재 인기 상품 TOP {min(10, len(best_products))}입니다.\n\n"
                + "\n".join(best_lines) + "\n\n"
                f"전체 인기상품: https://lomad.co.kr/shop/best"
            ))

        # ━━━ 9. 신상품 요약 FAQ ━━━
        if new_products:
            new_lines = []
            for p in new_products[:10]:
                bp = f'{p["brand"]} ' if p["brand"] else ""
                m36 = f', 36개월 월 {p["m36"]:,}원' if p["m36"] else ""
                new_lines.append(f"· {bp}{p['name']}: {p['price']:,}원{m36} ({p['url']})")
            crawl_faqs.append((
                "신상품은 뭐가 있나요?",
                f"최신 입고 상품입니다.\n\n"
                + "\n".join(new_lines) + "\n\n"
                f"전체 신상품: https://lomad.co.kr/shop/new"
            ))

        # ━━━ 10. 카테고리별 요약 FAQ ━━━
        cat_summary = {}
        for prod, cat in all_products:
            if cat in ("BEST 인기상품", "NEW 신상품", "SALE 할인"):
                continue
            cat_summary.setdefault(cat, []).append(prod)
        for cat_name, prods in cat_summary.items():
            unique = {p["id"]: p for p in prods}
            sample = list(unique.values())[:5]
            lines = []
            for p in sample:
                bp = f'{p["brand"]} ' if p["brand"] else ""
                disc = f' ({p["discount"]}% 할인!)' if p["discount"] > 0 else ""
                lines.append(f"· {bp}{p['name']}: {p['price']:,}원{disc} ({p['url']})")
            crawl_faqs.append((
                f"{cat_name} 카테고리에는 어떤 상품이 있나요?{_syn_suffix(cat_name)}",
                f"[{cat_name}] 카테고리 주요 상품 ({len(unique)}개 중 일부):\n\n"
                + "\n".join(lines) + "\n\n"
                f"전체 보기: https://lomad.co.kr/shop/?p_category_id="
                f"{[c[0] for c in categories if c[1]==cat_name][0] if any(c[1]==cat_name for c in categories) else ''}"
            ))

        # ━━━ 10.1~10.7 패턴 다양화 FAQ ━━━
        cat_unique = {}
        cat_id_map = {c[1]: c[0] for c in categories}
        for cat_name, prods_raw in cat_summary.items():
            unique = {p["id"]: p for p in prods_raw}
            cat_unique[cat_name] = list(unique.values())

        # 전체 중복제거 상품 목록
        _all_unique_map = {}
        for prod, cat in all_products:
            if prod["id"] not in _all_unique_map:
                _all_unique_map[prod["id"]] = prod
        all_unique_products = list(_all_unique_map.values())

        def _prod_line(p, show_discount=False, show_m36=False, show_likes=False):
            bp = f'{p["brand"]} ' if p["brand"] else ""
            extras = []
            if show_likes and p.get("likes", 0) > 0:
                extras.append(f'좋아요 {p["likes"]}개')
            if show_discount and p["discount"] > 0:
                extras.append(f'{p["discount"]}% 할인')
            if show_m36 and p.get("m36") and p["m36"] > 0:
                extras.append(f'월 {p["m36"]:,}원')
            ext = f' ({", ".join(extras)})' if extras else ""
            return f"· {bp}{p['name']}: {p['price']:,}원{ext} ({p['url']})"

        def _cat_link(cat_name):
            cid = cat_id_map.get(cat_name, "")
            return f"https://lomad.co.kr/shop/?p_category_id={cid}"

        pattern_faq_count = 0

        # ── 10.1 카테고리별 가격순 (비싼/저렴한 TOP 5) ──
        for cat_name, prods in cat_unique.items():
            if len(prods) < 2:
                continue
            by_price = sorted(prods, key=lambda x: -x["price"])
            # 가장 비싼
            top5 = by_price[:5]
            lines = [_prod_line(p) for p in top5]
            rest = len(prods) - 5
            if rest > 0:
                lines.append(f"...외 {rest}개 상품")
            crawl_faqs.append((
                f"가장 비싼 {cat_name} 상품은?{_syn_suffix(cat_name)}",
                f"[{cat_name}] 고가 상품 TOP {min(5, len(prods))}:\n\n"
                + "\n".join(lines) + f"\n\n전체 보기: {_cat_link(cat_name)}"
            ))
            # 가장 저렴한
            bottom5 = by_price[-5:][::-1]  # 저가순
            bottom5 = sorted(bottom5, key=lambda x: x["price"])
            lines = [_prod_line(p) for p in bottom5]
            if rest > 0:
                lines.append(f"...외 {rest}개 상품")
            crawl_faqs.append((
                f"가장 저렴한 {cat_name} 상품은?{_syn_suffix(cat_name)}",
                f"[{cat_name}] 저가 상품 TOP {min(5, len(prods))}:\n\n"
                + "\n".join(lines) + f"\n\n전체 보기: {_cat_link(cat_name)}"
            ))
            pattern_faq_count += 2

        # ── 10.2 카테고리별 가격대 (이하/이상) ──
        for cat_name, prods in cat_unique.items():
            if len(prods) < 2:
                continue
            lo_bounds, hi_bounds = pick_price_ranges(prods)
            for bound in lo_bounds:
                matched = [p for p in prods if p["price"] <= bound]
                if not matched:
                    continue
                matched.sort(key=lambda x: x["price"])
                lines = [_prod_line(p) for p in matched[:5]]
                if len(matched) > 5:
                    lines.append(f"...외 {len(matched)-5}개 상품")
                crawl_faqs.append((
                    f"{fmt_wan(bound)} 이하 {cat_name} 추천{_syn_suffix(cat_name)}",
                    f"[{cat_name}] {fmt_wan(bound)} 이하 상품 ({len(matched)}개):\n\n"
                    + "\n".join(lines) + f"\n\n전체 보기: {_cat_link(cat_name)}"
                ))
                pattern_faq_count += 1
            for bound in hi_bounds:
                matched = [p for p in prods if p["price"] >= bound]
                if not matched:
                    continue
                matched.sort(key=lambda x: -x["price"])
                lines = [_prod_line(p) for p in matched[:5]]
                if len(matched) > 5:
                    lines.append(f"...외 {len(matched)-5}개 상품")
                crawl_faqs.append((
                    f"{fmt_wan(bound)} 이상 {cat_name} 상품{_syn_suffix(cat_name)}",
                    f"[{cat_name}] {fmt_wan(bound)} 이상 상품 ({len(matched)}개):\n\n"
                    + "\n".join(lines) + f"\n\n전체 보기: {_cat_link(cat_name)}"
                ))
                pattern_faq_count += 1

        # ── 10.3 카테고리별 월납입 (m36 기준) ──
        for cat_name, prods in cat_unique.items():
            m36_prods = [p for p in prods if p.get("m36") and p["m36"] > 0]
            if len(m36_prods) < 2:
                continue
            monthly_bounds = pick_monthly_ranges(m36_prods)
            for bound in monthly_bounds:
                matched = [p for p in m36_prods if p["m36"] <= bound]
                if not matched:
                    continue
                matched.sort(key=lambda x: x["m36"])
                lines = [_prod_line(p, show_m36=True) for p in matched[:5]]
                if len(matched) > 5:
                    lines.append(f"...외 {len(matched)-5}개 상품")
                crawl_faqs.append((
                    f"월 {fmt_wan(bound)} 이하로 이용할 수 있는 {cat_name}{_syn_suffix(cat_name)}",
                    f"[{cat_name}] 36개월 기준 월 {fmt_wan(bound)} 이하 상품 ({len(matched)}개):\n\n"
                    + "\n".join(lines) + f"\n\n전체 보기: {_cat_link(cat_name)}"
                ))
                pattern_faq_count += 1

        # ── 10.4 카테고리별 할인율순 ──
        for cat_name, prods in cat_unique.items():
            disc_prods = [p for p in prods if p["discount"] > 0]
            if not disc_prods:
                continue
            disc_prods.sort(key=lambda x: -x["discount"])
            lines = [_prod_line(p, show_discount=True) for p in disc_prods[:5]]
            if len(disc_prods) > 5:
                lines.append(f"...외 {len(disc_prods)-5}개 상품")
            crawl_faqs.append((
                f"할인율 높은 {cat_name} 상품은?{_syn_suffix(cat_name)}",
                f"[{cat_name}] 할인 상품 ({len(disc_prods)}개, 할인율순):\n\n"
                + "\n".join(lines) + f"\n\n전체 보기: {_cat_link(cat_name)}"
            ))
            pattern_faq_count += 1

        # ── 10.5 카테고리별 추천 ──
        best_ids = {p["id"] for p in best_products}
        for cat_name, prods in cat_unique.items():
            if not prods:
                continue
            # BEST 교차 → 할인 우선 → 가격순 mix
            recs = sorted(prods, key=lambda p: (
                0 if p["id"] in best_ids else 1,
                0 if p["discount"] > 0 else 1,
                p["price"]
            ))[:5]
            lines = [_prod_line(p, show_discount=True, show_m36=True) for p in recs]
            crawl_faqs.append((
                f"{cat_name} 추천해주세요{_syn_suffix(cat_name)}",
                f"[{cat_name}] 추천 상품:\n\n"
                + "\n".join(lines) + f"\n\n전체 보기: {_cat_link(cat_name)}"
            ))
            pattern_faq_count += 1

        # ── 10.6 브랜드별 (목록/가격순/할인) ──
        brand_products = {}
        for p in all_unique_products:
            if p["brand"]:
                brand_products.setdefault(p["brand"], []).append(p)
        # 상품 2개 이상 브랜드, 상품 수 기준 상위 N개
        # 현재 FAQ + 남은 개별 상품 FAQ 예상치로 상한 체크
        estimated_individual = len(_all_unique_map)
        if len(crawl_faqs) + estimated_individual > 350:
            brand_limit = 10
        else:
            brand_limit = 20
        eligible_brands = sorted(
            [(b, ps) for b, ps in brand_products.items() if len(ps) >= 2],
            key=lambda x: -len(x[1])
        )[:brand_limit]

        for brand_name, bprods in eligible_brands:
            # B1. 상품 목록
            by_price = sorted(bprods, key=lambda x: -x["price"])
            lines = [_prod_line(p) for p in by_price[:5]]
            if len(bprods) > 5:
                lines.append(f"...외 {len(bprods)-5}개 상품")
            crawl_faqs.append((
                f"{brand_name} 상품 뭐가 있나요?",
                f"[{brand_name}] 전체 상품 ({len(bprods)}개):\n\n"
                + "\n".join(lines)
            ))
            # B2. 가격순 (저렴한)
            bottom = sorted(bprods, key=lambda x: x["price"])[:5]
            lines = [_prod_line(p) for p in bottom]
            crawl_faqs.append((
                f"{brand_name} 가장 저렴한 상품은?",
                f"[{brand_name}] 저가순:\n\n" + "\n".join(lines)
            ))
            pattern_faq_count += 2
            # B3. 할인 상품
            disc = [p for p in bprods if p["discount"] > 0]
            if disc:
                disc.sort(key=lambda x: -x["discount"])
                lines = [_prod_line(p, show_discount=True) for p in disc[:5]]
                crawl_faqs.append((
                    f"{brand_name} 할인 중인 상품은?",
                    f"[{brand_name}] 할인 상품 ({len(disc)}개):\n\n" + "\n".join(lines)
                ))
                pattern_faq_count += 1

        # ── 10.7 전체 가격순/월납입 ──
        if len(all_unique_products) >= 2:
            # C1. 전체 가장 비싼/저렴한
            by_price = sorted(all_unique_products, key=lambda x: -x["price"])
            top5 = by_price[:5]
            lines = [_prod_line(p) for p in top5]
            crawl_faqs.append((
                "가장 비싼 상품은?",
                f"전체 상품 중 고가 TOP 5:\n\n" + "\n".join(lines)
                + "\n\n전체 보기: https://lomad.co.kr/shop"
            ))
            bottom5 = sorted(all_unique_products, key=lambda x: x["price"])[:5]
            lines = [_prod_line(p) for p in bottom5]
            crawl_faqs.append((
                "가장 저렴한 상품은?",
                f"전체 상품 중 저가 TOP 5:\n\n" + "\n".join(lines)
                + "\n\n전체 보기: https://lomad.co.kr/shop"
            ))
            pattern_faq_count += 2

            # C2. 전체 월납입
            m36_all = [p for p in all_unique_products if p.get("m36") and p["m36"] > 0]
            if len(m36_all) >= 2:
                for bound in [3_0000, 5_0000]:
                    matched = [p for p in m36_all if p["m36"] <= bound]
                    if not matched:
                        continue
                    matched.sort(key=lambda x: x["m36"])
                    lines = [_prod_line(p, show_m36=True) for p in matched[:5]]
                    if len(matched) > 5:
                        lines.append(f"...외 {len(matched)-5}개 상품")
                    crawl_faqs.append((
                        f"월 {fmt_wan(bound)} 이하 상품 추천",
                        f"36개월 기준 월 {fmt_wan(bound)} 이하 전체 상품 ({len(matched)}개):\n\n"
                        + "\n".join(lines) + "\n\n전체 보기: https://lomad.co.kr/shop"
                    ))
                    pattern_faq_count += 1

        # ── 10.8 좋아요순 (인기순) ──
        liked_all = [p for p in all_unique_products if p.get("likes", 0) > 0]

        if liked_all:
            # D1. 전체 좋아요 TOP
            by_likes = sorted(liked_all, key=lambda x: -x["likes"])
            top5 = by_likes[:5]
            lines = [_prod_line(p, show_likes=True) for p in top5]
            if len(liked_all) > 5:
                lines.append(f"...외 {len(liked_all)-5}개 상품")
            crawl_faqs.append((
                "가장 인기 있는 상품은? 좋아요 많은 상품",
                f"좋아요 기준 인기 상품 TOP {min(5, len(liked_all))}:\n\n"
                + "\n".join(lines) + "\n\n전체 보기: https://lomad.co.kr/shop"
            ))
            pattern_faq_count += 1

            # D2. 카테고리별 좋아요 TOP
            for cat_name, prods in cat_unique.items():
                liked_prods = [p for p in prods if p.get("likes", 0) > 0]
                if len(liked_prods) < 2:
                    continue
                by_likes = sorted(liked_prods, key=lambda x: -x["likes"])
                top5 = by_likes[:5]
                lines = [_prod_line(p, show_likes=True) for p in top5]
                if len(liked_prods) > 5:
                    lines.append(f"...외 {len(liked_prods)-5}개 상품")
                crawl_faqs.append((
                    f"인기 있는 {cat_name} 상품은? 좋아요 많은 {cat_name}{_syn_suffix(cat_name)}",
                    f"[{cat_name}] 좋아요 기준 인기 상품 TOP {min(5, len(liked_prods))}:\n\n"
                    + "\n".join(lines) + f"\n\n전체 보기: {_cat_link(cat_name)}"
                ))
                pattern_faq_count += 1

            # D3. 브랜드별 좋아요 TOP
            for brand_name, bprods in eligible_brands:
                liked_bprods = [p for p in bprods if p.get("likes", 0) > 0]
                if len(liked_bprods) < 2:
                    continue
                by_likes = sorted(liked_bprods, key=lambda x: -x["likes"])
                lines = [_prod_line(p, show_likes=True) for p in by_likes[:5]]
                crawl_faqs.append((
                    f"{brand_name} 인기 상품은? {brand_name} 좋아요 많은 상품",
                    f"[{brand_name}] 좋아요 기준 인기 상품:\n\n" + "\n".join(lines)
                ))
                pattern_faq_count += 1

        # ── FAQ 상한 체크 (400건 초과 시 브랜드 축소) ──
        # 이미 생성 완료된 상태이므로 초과 시 로그만 출력
        print(f"[크롤링/패턴FAQ] {pattern_faq_count}건 추가")

        # ━━━ 11. 개별 상품 FAQ 생성 (중복 제거) ━━━
        seen_ids = set()
        for prod, category in all_products:
            if prod["id"] in seen_ids:
                continue
            seen_ids.add(prod["id"])

            price_str = f'{prod["price"]:,}원'
            brand_prefix = f'{prod["brand"]} ' if prod["brand"] else ""

            # 태그 구성
            tags = [category]
            if prod["discount"] > 0:
                tags.append(f'{prod["discount"]}% 할인')
            if prod["is_new"] and category != "NEW 신상품":
                tags.append("신상품")
            tag_str = " | ".join(tags)

            # 할인 정보
            disc_line = ""
            if prod["before_price"] > 0:
                disc_line = f'정가: {prod["before_price"]:,}원 → 할인가: {price_str} ({prod["discount"]}% 할인)\n'
            else:
                disc_line = f'일시불: {price_str}\n'

            # 월납입액
            monthly_lines = []
            for key, label in [("m12","12개월"),("m24","24개월"),("m36","36개월"),("m48","48개월"),("m60","60개월")]:
                if prod.get(key):
                    monthly_lines.append(f'{label} 월 {prod[key]:,}원')
            monthly_info = " / ".join(monthly_lines) if monthly_lines else "상세 페이지에서 확인"

            likes_line = f'좋아요: {prod["likes"]}개\n' if prod.get("likes", 0) > 0 else ""

            crawl_faqs.append((
                f'[{category}] {brand_prefix}{prod["name"]} 가격이 얼마인가요?{_syn_suffix(category)}',
                f'[{tag_str}] {brand_prefix}{prod["name"]}\n'
                f'{disc_line}'
                f'{likes_line}'
                f'BNPL 월납입: {monthly_info}\n'
                f'상세페이지: {prod["url"]}'
            ))

    except Exception as e:
        print(f"[크롤링 오류] {e}")

    elapsed = (_dt.now() - start_time).total_seconds()

    if crawl_faqs and len(seen_ids) > 0:
        con = db()
        # 기존 crawl 삭제 (새 데이터로 교체되므로 보관 불필요)
        con.execute("DELETE FROM faq WHERE source='crawl'")
        # 보관본의 오래된 임베딩 무효화 (질문 텍스트 변경 시 잔존 방지)
        con.execute("UPDATE faq SET embedding = NULL WHERE source='_archived_crawl'")
        # 보관본 중 새 crawl과 동일한 질문은 제거 (중복 방지)
        new_questions = {q for q, _ in crawl_faqs}
        archived_dups = con.execute(
            "SELECT id, question FROM faq WHERE source='_archived_crawl'"
        ).fetchall()
        dup_ids = [fid for fid, q in archived_dups if q in new_questions]
        if dup_ids:
            ph = ",".join("?" for _ in dup_ids)
            con.execute(f"DELETE FROM faq WHERE id IN ({ph})", dup_ids)
        for q, a in crawl_faqs:
            con.execute("INSERT INTO faq (question, answer, active, source) VALUES (?, ?, 1, 'crawl')", (q, a))
        con.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES ('last_crawl_time', datetime('now','localtime'), datetime('now','localtime')) "
            "ON CONFLICT(key) DO UPDATE SET value=datetime('now','localtime'), updated_at=datetime('now','localtime')"
        )
        con.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES ('last_crawl_stats', ?, datetime('now','localtime')) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (f"총 {len(crawl_faqs)}건 (상품 {len(seen_ids)}개, 패턴 {pattern_faq_count}건, 할인 {len([p for p in sale_products if p.get('discount',0)>0])}개) | {elapsed:.1f}초 소요",),
        )
        con.commit()
        con.close()
        print(f"[크롤링 완료] {len(crawl_faqs)}건 (패턴 {pattern_faq_count}건) | 상품 {len(seen_ids)}개 | {elapsed:.1f}초")

    # 크롤링 후 자동 임베딩 + 인덱스 리로드
    enc_cnt, enc_sec = encode_missing()
    reload_index()
    rag_cnt = len(INDEX["ids"])
    if enc_cnt > 0:
        print(f"[크롤링 임베딩] {enc_cnt}건 · {enc_sec:.1f}초")

    # 크롤링 로그 기록
    try:
        _log_con = db()
        _log_con.execute(
            "INSERT INTO crawl_logs (run_at, trigger, faq_cnt, embed_cnt, rag_cnt, elapsed_sec, status) "
            "VALUES (datetime('now','localtime'), ?, ?, ?, ?, ?, 'success')",
            (trigger, len(crawl_faqs), enc_cnt, rag_cnt, round(elapsed + enc_sec, 1))
        )
        _log_con.commit()
        _log_con.close()
    except Exception:
        pass

    return f"총 {len(crawl_faqs)}건, {elapsed:.0f}초"


def _run_crawl_job(trigger: str = "manual") -> str:
    """실제 크롤링 + 임베딩 + 인덱스 리로드. 결과 요약 반환."""
    global _CRAWL_IN_PROGRESS
    _CRAWL_IN_PROGRESS = True
    try:
        return _do_crawl_inner(trigger=trigger)
    finally:
        _CRAWL_IN_PROGRESS = False


@app.post("/admin/faq/crawl-run")
async def admin_faq_crawl_run():
    if _CRAWL_IN_PROGRESS:
        return redirect_with_msg("/admin/faq#crawl", "크롤링이 이미 진행 중입니다", "error")
    try:
        msg = await asyncio.to_thread(_run_crawl_job)
    except Exception as e:
        try:
            _ec = db()
            _ec.execute(
                "INSERT INTO crawl_logs (run_at, trigger, status, error_msg) "
                "VALUES (datetime('now','localtime'), 'manual', 'error', ?)",
                (str(e)[:500],)
            )
            _ec.commit()
            _ec.close()
        except Exception:
            pass
        return redirect_with_msg("/admin/faq#crawl", f"크롤링 오류: {e}", "error")
    return redirect_with_msg("/admin/faq#crawl", f"크롤링 완료 — {msg}")


def _get_auto_crawl_start_hour() -> int:
    """봇 운영 시작 시각에서 offset을 뺀 자동 크롤링 첫 실행 시각(0~23) 반환."""
    night_start = int(get_setting("ct_night_start") or str(CT_NIGHT_START))
    offset = int(get_setting("auto_crawl_offset_hours") or "1")
    return (night_start - offset) % 24


def _get_next_crawl_dt() -> str:
    """다음 자동 크롤링 예정 시각을 문자열로 반환. 비활성이면 빈 문자열."""
    if get_setting("auto_crawl_enabled") != "1":
        return ""
    now_kst = datetime.datetime.now(tz=_CT_KST)
    start_h = _get_auto_crawl_start_hour()
    interval_h = int(get_setting("auto_crawl_interval_hours") or "0")
    today_start = now_kst.replace(hour=start_h, minute=0, second=0, microsecond=0)

    # 마지막 실행/저장 시각: DB 우선 (재시작 후에도 유지), 없으면 in-memory
    last_ts = _AUTO_CRAWL_LAST_TS
    db_ts_str = get_setting("auto_crawl_last_ts") or ""
    if db_ts_str:
        try:
            db_ts = float(db_ts_str)
            if db_ts > last_ts:
                last_ts = db_ts
        except (ValueError, TypeError):
            pass

    if interval_h > 0 and last_ts > 0:
        next_ts = last_ts + interval_h * 3600
        next_dt = datetime.datetime.fromtimestamp(next_ts, tz=_CT_KST)
        if next_dt <= now_kst:
            return "곧 실행 예정"
        return next_dt.strftime("%Y-%m-%d %H:%M KST")
    elif now_kst < today_start:
        return today_start.strftime("%Y-%m-%d %H:%M KST")
    elif last_ts == 0 or last_ts < today_start.timestamp():
        return "곧 실행 예정"
    else:
        # 간격 없음, 내일 첫 실행
        return (today_start + datetime.timedelta(days=1)).strftime("%Y-%m-%d %H:%M KST")


def _get_next_crawl_unix() -> float:
    """다음 자동 크롤링 예정 시각을 unix timestamp로 반환. 비활성이거나 없으면 0.0."""
    if get_setting("auto_crawl_enabled") != "1":
        return 0.0
    now_kst = datetime.datetime.now(tz=_CT_KST)
    start_h = _get_auto_crawl_start_hour()
    interval_h = int(get_setting("auto_crawl_interval_hours") or "0")
    today_start = now_kst.replace(hour=start_h, minute=0, second=0, microsecond=0)

    last_ts = _AUTO_CRAWL_LAST_TS
    db_ts_str = get_setting("auto_crawl_last_ts") or ""
    if db_ts_str:
        try:
            db_ts = float(db_ts_str)
            if db_ts > last_ts:
                last_ts = db_ts
        except (ValueError, TypeError):
            pass

    if interval_h > 0 and last_ts > 0:
        next_ts = last_ts + interval_h * 3600
        if next_ts <= time.time():
            return 0.0  # 곧 실행 예정 → 카운트다운 불필요
        return next_ts
    elif now_kst < today_start:
        return today_start.timestamp()
    elif last_ts == 0 or last_ts < today_start.timestamp():
        return 0.0  # 곧 실행 예정
    else:
        return (today_start + datetime.timedelta(days=1)).timestamp()


def _auto_crawl_loop():
    """백그라운드 스레드: 매 60초마다 자동 크롤링 조건을 확인하고 실행."""
    global _AUTO_CRAWL_LAST_TS
    while True:
        time.sleep(60)
        try:
            if get_setting("auto_crawl_enabled") != "1":
                continue
            if _CRAWL_IN_PROGRESS:
                continue
            now_kst = datetime.datetime.now(tz=_CT_KST)
            now_ts  = time.time()
            start_h = _get_auto_crawl_start_hour()
            interval_h = int(get_setting("auto_crawl_interval_hours") or "0")

            start_dt = now_kst.replace(hour=start_h, minute=0, second=0, microsecond=0)
            start_ts = start_dt.timestamp()

            should_run = False
            if now_ts < start_ts:
                pass  # 오늘 첫 실행 시각 전
            elif _AUTO_CRAWL_LAST_TS < start_ts:
                should_run = True  # 오늘 첫 실행 아직 안 됨
            elif interval_h > 0 and (now_ts - _AUTO_CRAWL_LAST_TS) / 3600 >= interval_h:
                should_run = True  # 반복 간격 경과

            if should_run:
                label = now_kst.strftime("%Y-%m-%d %H:%M")
                print(f"[자동크롤링] {label} 시작")
                try:
                    msg = _run_crawl_job(trigger="auto")
                    _AUTO_CRAWL_LAST_TS = time.time()
                    set_setting("auto_crawl_last_ts", str(_AUTO_CRAWL_LAST_TS))
                    set_setting("auto_crawl_last_result", f"{label} 완료 — {msg}")
                    print(f"[자동크롤링] 완료: {msg}")
                except Exception as e:
                    set_setting("auto_crawl_last_result", f"{label} 실패: {e}")
                    print(f"[자동크롤링] 오류: {e}")
                    try:
                        _ae = db()
                        _ae.execute(
                            "INSERT INTO crawl_logs (run_at, trigger, status, error_msg) "
                            "VALUES (datetime('now','localtime'), 'auto', 'error', ?)",
                            (str(e)[:500],)
                        )
                        _ae.commit()
                        _ae.close()
                    except Exception:
                        pass
        except Exception:
            pass


@app.get("/admin/faq/csv")
async def admin_faq_csv():
    con = db()
    try:
        rows = con.execute("SELECT question, answer, active, source FROM faq ORDER BY id").fetchall()
    except sqlite3.OperationalError:
        rows = con.execute("SELECT question, answer FROM faq ORDER BY id").fetchall()
        rows = [(q, a, 1, "manual") for q, a in rows]
    con.close()
    output = io.StringIO()
    w = csv.writer(output)
    w.writerow(["question", "answer", "active", "source"])
    for q, a, act, src in rows:
        w.writerow([q, a, act, src or "manual"])
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue().encode("utf-8-sig")]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=faq_export.csv"},
    )


@app.post("/admin/faq/upload")
async def admin_faq_upload(file: UploadFile = File(...)):
    try:
        content = await file.read()
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = content.decode("cp949")
            except UnicodeDecodeError:
                return redirect_with_msg("/admin/faq#manual", "CSV 인코딩 오류: UTF-8 또는 CP949 파일만 지원합니다", "error")
        reader = csv.DictReader(io.StringIO(text))
        auto_backup("FAQ CSV 업로드")
        con = db()
        # 수동 FAQ(approved)만 교체 — crawl·pending은 보존, 임베딩 있는 건은 보관(RAG 유지)
        con.execute("UPDATE faq SET source='_archived_manual' WHERE source='manual' AND (status='approved' OR status IS NULL) AND embedding IS NOT NULL")
        con.execute("DELETE FROM faq WHERE source='manual' AND (status='approved' OR status IS NULL)")
        for row in reader:
            q = (row.get("question") or "").strip()
            a = (row.get("answer") or "").strip()
            if not q or not a:
                continue
            active = int(row.get("active", 1)) if row.get("active", "").strip() else 1
            con.execute(
                "INSERT INTO faq (question, answer, active, source, status) VALUES (?, ?, ?, 'manual', 'approved')",
                (q, a, active),
            )
        con.commit()
        con.close()
        enc_cnt, enc_sec = encode_missing()
        reload_index()
        print(f"[CSV 업로드] 임베딩 {enc_cnt}건 · {enc_sec:.1f}초 → 인덱스 {len(INDEX['ids'])}건")
        return redirect_with_msg("/admin/faq#manual", "CSV 업로드 완료 (덮어쓰기)")
    except Exception as e:
        print(f"[CSV 업로드 오류] {e}")
        return redirect_with_msg("/admin/faq#manual", f"CSV 업로드 실패: {e}", "error")


@app.post("/admin/faq/upload-append")
async def admin_faq_upload_append(file: UploadFile = File(...)):
    """CSV 추가 올리기 — 기존 FAQ 유지, 질문 텍스트 동일하면 스킵."""
    try:
        content = await file.read()
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = content.decode("cp949")
            except UnicodeDecodeError:
                return redirect_with_msg("/admin/faq#manual", "CSV 인코딩 오류: UTF-8 또는 CP949 파일만 지원합니다", "error")
        reader = csv.DictReader(io.StringIO(text))
        auto_backup("FAQ CSV 추가 업로드")
        con = db()
        existing = {
            r[0].strip()
            for r in con.execute(
                "SELECT question FROM faq WHERE source='manual' AND (status='approved' OR status IS NULL)"
            ).fetchall()
        }
        added, skipped = 0, 0
        for row in reader:
            q = (row.get("question") or "").strip()
            a = (row.get("answer") or "").strip()
            if not q or not a:
                continue
            if q in existing:
                skipped += 1
                continue
            active = int(row.get("active", 1)) if row.get("active", "").strip() else 1
            con.execute(
                "INSERT INTO faq (question, answer, active, source, status) VALUES (?, ?, ?, 'manual', 'approved')",
                (q, a, active),
            )
            existing.add(q)
            added += 1
        con.commit()
        con.close()
        enc_cnt, enc_sec = encode_missing()
        reload_index()
        print(f"[CSV 추가] {added}건 추가 · {skipped}건 스킵 · 임베딩 {enc_cnt}건 · {enc_sec:.1f}초")
        return redirect_with_msg("/admin/faq#manual", "CSV 추가 업로드 완료")
    except Exception as e:
        print(f"[CSV 추가 업로드 오류] {e}")
        return redirect_with_msg("/admin/faq#manual", f"CSV 추가 업로드 실패: {e}", "error")


@app.post("/admin/faq/delete")
async def admin_faq_delete(faq_id: int = Form(...)):
    con = db()
    # 임베딩 있으면 보관(RAG 유지), 없으면 삭제
    con.execute("UPDATE faq SET source='_archived_manual' WHERE id = ? AND source='manual' AND embedding IS NOT NULL", (faq_id,))
    con.execute("DELETE FROM faq WHERE id = ? AND source='manual'", (faq_id,))
    con.commit()
    con.close()
    reload_index()
    return redirect_with_msg("/admin/faq#manual", "FAQ 삭제 완료")


# ── RAG 인덱스 관리 엔드포인트 ────────────────────────────────────

@app.get("/admin/rag/memory-status")
async def admin_rag_memory_status():
    """실행 중인 서버의 메모리 INDEX 상태 확인 (디버그용).

    DB와 메모리가 어긋났는지(reload 누락) 진단할 수 있다.
    사용: 브라우저에서 /admin/rag/memory-status 접속
    """
    mem_count = len(INDEX["ids"]) if INDEX["ids"] else 0
    matrix = INDEX["matrix"]

    con = db()
    db_count = con.execute(
        "SELECT COUNT(*) FROM faq "
        "WHERE active=1 AND (status='approved' OR status IS NULL) AND embedding IS NOT NULL "
        "AND source NOT LIKE '_archived_%'"
    ).fetchone()[0]
    db_ids = {r[0] for r in con.execute(
        "SELECT id FROM faq "
        "WHERE active=1 AND (status='approved' OR status IS NULL) AND embedding IS NOT NULL "
        "AND source NOT LIKE '_archived_%'"
    ).fetchall()}
    con.close()

    mem_ids = set(INDEX["ids"]) if INDEX["ids"] else set()
    only_in_db = sorted(db_ids - mem_ids)      # DB엔 있는데 메모리에 없음 → reload 필요
    only_in_mem = sorted(mem_ids - db_ids)     # 메모리엔 있는데 DB에서 사라짐 → reload 필요

    return {
        "memory": {
            "count": mem_count,
            "matrix_shape": list(matrix.shape) if matrix is not None else None,
            "matrix_mb": round(matrix.nbytes / 1024 / 1024, 2) if matrix is not None else 0,
            "sample": [
                {"row": i, "id": INDEX["ids"][i], "question": INDEX["questions"][i][:40]}
                for i in range(min(5, mem_count))
            ],
        },
        "db": {"count": db_count},
        "in_sync": not only_in_db and not only_in_mem,
        "only_in_db": only_in_db[:20],
        "only_in_memory": only_in_mem[:20],
        "hint": "in_sync=false면 서버 재시작 또는 FAQ 저장 동작으로 reload_index()를 유도하세요",
    }


@app.get("/admin/faq/rag-csv")
async def admin_faq_rag_csv():
    """RAG 인덱스 FAQ만 CSV 내보내기."""
    con = db()
    rows = con.execute(
        "SELECT id, question, answer, source FROM faq "
        "WHERE active=1 AND (status='approved' OR status IS NULL) AND embedding IS NOT NULL "
        "AND source NOT LIKE '_archived_%%' "
        "ORDER BY id"
    ).fetchall()
    con.close()
    output = io.StringIO()
    w = csv.writer(output)
    w.writerow(["id", "question", "answer", "source"])
    for fid, q, a, src in rows:
        w.writerow([fid, q, a, src or "manual"])
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue().encode("utf-8-sig")]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=rag_index_export.csv"},
    )


@app.post("/admin/faq/rag-upload")
async def admin_faq_rag_upload(file: UploadFile = File(...)):
    """CSV에서 FAQ를 읽어 RAG 인덱스에 추가 (중복 질문 건너뜀)."""
    try:
        content = await file.read()
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = content.decode("cp949")
            except UnicodeDecodeError:
                return redirect_with_msg("/admin/faq#rag", "CSV 인코딩 오류: UTF-8 또는 CP949 파일만 지원합니다", "error")
        reader = csv.DictReader(io.StringIO(text))
        con = db()
        existing = set(r[0] for r in con.execute("SELECT question FROM faq").fetchall())
        added = 0
        for row in reader:
            q = row.get("question", "").strip()
            a = row.get("answer", "").strip()
            if q and a and q not in existing:
                con.execute(
                    "INSERT INTO faq (question, answer, active, source, status) "
                    "VALUES (?, ?, 1, 'manual', 'approved')", (q, a)
                )
                existing.add(q)
                added += 1
        con.commit()
        con.close()
        if added > 0:
            encode_missing()
            reload_index()
        print(f"[RAG CSV 업로드] {added}건 추가 → 인덱스 {len(INDEX['ids'])}건")
        return redirect_with_msg("/admin/faq#rag", "RAG FAQ 업로드 완료")
    except Exception as e:
        print(f"[RAG CSV 업로드 오류] {e}")
        return redirect_with_msg("/admin/faq#rag", f"RAG CSV 업로드 실패: {e}", "error")


@app.post("/admin/faq/rag-delete")
async def admin_faq_rag_delete(faq_id: int = Form(...)):
    """RAG 인덱스에서 개별 FAQ 제거 (임베딩만 삭제, 원본 보존)."""
    con = db()
    con.execute("UPDATE faq SET embedding = NULL WHERE id = ?", (faq_id,))
    con.commit()
    con.close()
    reload_index()
    return redirect_with_msg("/admin/faq#rag", "RAG FAQ 삭제 완료")


@app.post("/admin/faq/rag-delete-selected")
async def admin_faq_rag_delete_selected(request: Request):
    """RAG 인덱스에서 선택된 FAQ 제거 (임베딩만 삭제, 원본 보존)."""
    form = await request.form()
    faq_ids = form.getlist("faq_ids")
    if faq_ids:
        con = db()
        placeholders = ",".join("?" for _ in faq_ids)
        con.execute(f"UPDATE faq SET embedding = NULL WHERE id IN ({placeholders})", [int(i) for i in faq_ids])
        con.commit()
        con.close()
        reload_index()
    return redirect_with_msg("/admin/faq#rag", "선택 FAQ 삭제 완료")


@app.post("/admin/faq/rag-delete-all")
async def admin_faq_rag_delete_all():
    """RAG 인덱스 초기화 (임베딩만 제거, FAQ 원본 보존)."""
    con = db()
    con.execute(
        "UPDATE faq SET embedding = NULL "
        "WHERE active=1 AND (status='approved' OR status IS NULL) AND embedding IS NOT NULL "
        "AND source NOT LIKE '_archived_%'"
    )
    con.commit()
    con.close()
    reload_index()
    return redirect_with_msg("/admin/faq#rag", "전체 FAQ 삭제 완료")


def _normalize_q(q: str) -> str:
    """이관 중복 비교용 질문 정규화."""
    return re.sub(r'\s+', ' ', q.strip()).lower()


@app.post("/admin/faq/rag-restore")
async def admin_faq_rag_restore(request: Request):
    """보관된 FAQ를 해당 탭으로 복원. target=manual → _archived_manual만, target=crawl → _archived_crawl만."""
    form = await request.form()
    target = form.get("target", "manual")
    if target not in ("manual", "crawl"):
        target = "manual"
    archived_source = "_archived_" + target
    con = db()
    cnt = con.execute(
        "SELECT COUNT(*) FROM faq WHERE source=? AND embedding IS NOT NULL",
        (archived_source,)
    ).fetchone()[0]
    con.execute(
        "UPDATE faq SET source=? WHERE source=?",
        (target, archived_source)
    )
    con.commit()
    con.close()
    reload_index()
    target_label = "전체 FAQ" if target == "manual" else "크롤링 FAQ"
    tab = "manual" if target == "manual" else "crawl"
    print(f"[복원] {cnt}건 → {target_label}")
    return redirect_with_msg(f"/admin/faq#{tab}", "FAQ 복원 완료")


@app.post("/admin/faq/rag-migrate")
async def admin_faq_rag_migrate(request: Request):
    """extracted FAQ 전체를 target(manual/crawl)로 이관. 동일 질문 스킵."""
    form = await request.form()
    target = form.get("target", "manual")
    if target not in ("manual", "crawl"):
        target = "manual"

    con = db()
    existing_qs = {
        _normalize_q(r[0]) for r in con.execute(
            "SELECT question FROM faq WHERE source=? AND active=1", (target,)
        ).fetchall()
    }
    candidates = con.execute(
        "SELECT id, question FROM faq WHERE active=1 "
        "AND (status='approved' OR status IS NULL) "
        "AND embedding IS NOT NULL AND source='extracted'"
    ).fetchall()

    ids_to_migrate = [fid for fid, q in candidates if _normalize_q(q) not in existing_qs]
    skipped = len(candidates) - len(ids_to_migrate)

    if ids_to_migrate:
        placeholders = ",".join("?" for _ in ids_to_migrate)
        con.execute(
            f"UPDATE faq SET source=? WHERE id IN ({placeholders})",
            [target] + ids_to_migrate,
        )
    con.commit()
    con.close()
    reload_index()
    target_label = "수동 FAQ" if target == "manual" else "크롤링 FAQ"
    tab = "manual" if target == "manual" else "crawl"
    print(f"[이관] {len(ids_to_migrate)}건 → {target_label} (중복 스킵: {skipped}건)")
    return redirect_with_msg(f"/admin/faq#{tab}", "마이그레이션 완료")


@app.post("/admin/faq/rag-migrate-selected")
async def admin_faq_rag_migrate_selected(request: Request):
    """선택된 FAQ를 target(manual/crawl)로 이관. 동일 질문 스킵."""
    form = await request.form()
    target = form.get("target", "manual")
    if target not in ("manual", "crawl"):
        target = "manual"
    faq_ids = form.getlist("faq_ids")
    if not faq_ids:
        return redirect_with_msg("/admin/faq#rag", "선택된 항목이 없습니다", "error")

    con = db()
    existing_qs = {
        _normalize_q(r[0]) for r in con.execute(
            "SELECT question FROM faq WHERE source=? AND active=1", (target,)
        ).fetchall()
    }
    int_ids = [int(i) for i in faq_ids]
    placeholders = ",".join("?" for _ in int_ids)
    candidates = con.execute(
        f"SELECT id, question FROM faq WHERE id IN ({placeholders}) AND source='extracted'", int_ids
    ).fetchall()

    ids_to_migrate = [fid for fid, q in candidates if _normalize_q(q) not in existing_qs]
    skipped = len(candidates) - len(ids_to_migrate)

    if ids_to_migrate:
        ph = ",".join("?" for _ in ids_to_migrate)
        con.execute(
            f"UPDATE faq SET source=? WHERE id IN ({ph})",
            [target] + ids_to_migrate,
        )
    con.commit()
    con.close()
    reload_index()
    target_label = "수동 FAQ" if target == "manual" else "크롤링 FAQ"
    tab = "manual" if target == "manual" else "crawl"
    print(f"[선택 이관] {len(ids_to_migrate)}건 → {target_label} (중복 스킵: {skipped}건)")
    return redirect_with_msg(f"/admin/faq#{tab}", "선택 마이그레이션 완료")


@app.post("/admin/faq/rag-edit")
async def admin_faq_rag_edit(faq_id: int = Form(...), question: str = Form(...), answer: str = Form(...)):
    """RAG 인덱스 FAQ 개별 수정 (질문 변경 시 재임베딩)."""
    q, a = question.strip(), answer.strip()
    if q and a:
        con = db()
        old = con.execute("SELECT question FROM faq WHERE id=?", (faq_id,)).fetchone()
        if old and old[0] != q:
            try:
                emb = embed_single(q)
            except Exception:
                emb = None
            if emb:
                con.execute("UPDATE faq SET question=?, answer=?, embedding=? WHERE id=?", (q, a, emb, faq_id))
            else:
                con.execute("UPDATE faq SET question=?, answer=? WHERE id=?", (q, a, faq_id))
        else:
            con.execute("UPDATE faq SET question=?, answer=? WHERE id=?", (q, a, faq_id))
        con.commit()
        con.close()
        reload_index()
    return redirect_with_msg("/admin/faq#rag", "FAQ 수정 완료")


@app.post("/admin/faq/embed-selected")
async def admin_faq_embed_selected(request: Request):
    """선택된 FAQ에 임베딩 생성 → RAG 인덱스에 등록."""
    form = await request.form()
    faq_ids = form.getlist("faq_ids")
    if faq_ids:
        con = db()
        for fid in faq_ids:
            row = con.execute("SELECT question FROM faq WHERE id=?", (int(fid),)).fetchone()
            if row:
                try:
                    emb = embed_single(row[0])
                    con.execute("UPDATE faq SET embedding=?, active=1 WHERE id=?", (emb, int(fid)))
                except Exception:
                    pass
        con.commit()
        con.close()
        reload_index()
    return redirect_with_msg("/admin/faq#rag", "선택 FAQ 임베딩 완료")


# ── 관리자 페이지: 시스템 프롬프트 편집 ──────────────────────────
@app.get("/admin/prompt")
async def old_admin_prompt():
    return RedirectResponse("/admin/settings?tab=prompt", status_code=301)


@app.post("/admin/prompt/model")
async def admin_prompt_model(model: str = Form(...)):
    # 카탈로그에 있는 모델만 허용
    valid_ids = [m[1] for m in MODEL_CATALOG]
    if model in valid_ids:
        con = db()
        con.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES ('active_model', ?, datetime('now','localtime')) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (model,),
        )
        con.commit()
        con.close()
    return redirect_with_msg("/admin/settings?tab=chatbot", "모델 변경 완료")


# ── 챗봇 설정 통합 페이지 ─────────────────────────────────────────
@app.get("/admin/settings", response_class=HTMLResponse)
async def admin_settings(tab: str = Query("chatbot")):
    mode = get_setting("retrieval_mode", "rag")
    instant = get_setting("instant_cache_enabled", "1")
    history_turns = get_setting("history_turns", str(HISTORY_TURNS_DEFAULT))
    cost_limit = get_setting("daily_cost_limit_krw", "0")
    cooldown_hours = get_setting("cost_limit_cooldown_hours", "1")
    instant_th = get_setting("instant_threshold", str(INSTANT_THRESHOLD))
    rag_th = get_setting("rag_threshold", str(RAG_THRESHOLD))
    rag_top_k_val = get_setting("rag_top_k", str(RAG_TOP_K))
    cost_limit_th = get_setting("cost_limit_threshold", str(RAG_THRESHOLD))
    ct_night_start_val = get_setting("ct_night_start", str(CT_NIGHT_START))
    ct_night_end_val   = get_setting("ct_night_end",   str(CT_NIGHT_END))
    auto_crawl_enabled = get_setting("auto_crawl_enabled", "0") == "1"
    auto_crawl_offset  = int(get_setting("auto_crawl_offset_hours", "1") or "1")
    auto_crawl_interval = int(get_setting("auto_crawl_interval_hours", "0") or "0")
    auto_crawl_last    = get_setting("auto_crawl_last_result", "")
    auto_crawl_start_h = _get_auto_crawl_start_hour()
    next_crawl_time    = _get_next_crawl_dt()
    next_crawl_unix_val = _get_next_crawl_unix()
    crawl_in_progress_val = _CRAWL_IN_PROGRESS
    idx_count = len(INDEX["ids"])
    con = db()
    total_faq = con.execute("SELECT COUNT(*) FROM faq WHERE active=1").fetchone()[0]
    try:
        no_emb = con.execute("SELECT COUNT(*) FROM faq WHERE active=1 AND embedding IS NULL").fetchone()[0]
    except sqlite3.OperationalError:
        no_emb = total_faq
    try:
        crawl_log_rows = con.execute(
            "SELECT run_at, trigger, faq_cnt, embed_cnt, rag_cnt, elapsed_sec, status "
            "FROM crawl_logs ORDER BY id DESC LIMIT 3"
        ).fetchall()
    except Exception:
        crawl_log_rows = []
    con.close()
    rebuild_result = get_setting("_rebuild_result", "")
    # 프롬프트 탭 데이터
    prompt = load_system_prompt()
    rag_prompt = load_rag_prompt()
    active_model = get_active_model()
    faq_text = load_faq_text()
    prompt_chars = len(prompt)
    faq_chars = len(faq_text)
    total_chars = prompt_chars + faq_chars
    est_input_tokens = int(total_chars / 1.5)
    est_output_tokens = 150
    model_options = ""
    cost_cards = ""
    for label, mid, pin, pout, desc in MODEL_CATALOG:
        selected = "selected" if mid == active_model else ""
        model_options += f'<option value="{mid}" {selected}>{label}</option>\n'
        est_cost_per_msg = est_input_tokens / 1_000_000 * pin + est_output_tokens / 1_000_000 * pout
        est_cost_100 = est_cost_per_msg * 100
        est_krw_100 = est_cost_100 * get_usd_to_krw()
        is_active = "border:2px solid #1f3a5f;background:#eef3f8" if mid == active_model else "background:#f4f6f8"
        active_badge = '<span style="color:#1f3a5f;font-weight:bold;font-size:11px">현재 사용 중</span><br>' if mid == active_model else ""
        cost_cards += f"""<div style="flex:1;min-width:200px;border-radius:8px;padding:14px;{is_active}">
 {active_badge}
 <div style="font-weight:bold;font-size:14px;color:#1f3a5f">{label}</div>
 <div style="font-size:12px;color:#666;margin:4px 0">{desc}</div>
 <table style="font-size:12px;margin:8px 0;border:none;width:100%">
  <tr><td style="border:none;padding:2px 4px">입력 단가</td><td style="border:none;padding:2px 4px;text-align:right">${pin}/1M</td></tr>
  <tr><td style="border:none;padding:2px 4px">출력 단가</td><td style="border:none;padding:2px 4px;text-align:right">${pout}/1M</td></tr>
  <tr style="border-top:1px solid #ddd"><td style="border:none;padding:4px 4px 2px;font-weight:bold">1건당 예상</td>
   <td style="border:none;padding:4px 4px 2px;text-align:right;font-weight:bold">${est_cost_per_msg:.4f}</td></tr>
  <tr><td style="border:none;padding:2px 4px;font-weight:bold">100건 예상</td>
   <td style="border:none;padding:2px 4px;text-align:right;font-weight:bold">${est_cost_100:.2f} (\\u2248 \\u20a9{est_krw_100:,.0f})</td></tr>
 </table>
</div>"""
    # 크롤링 최근 로그 요약 HTML
    crawl_log_preview = ""
    for _row in crawl_log_rows:
        _rat, _trg, _fc, _ec, _rc, _el, _st = _row
        _trg_label = "수동" if _trg == "manual" else "자동"
        _st_html = '<span style="color:#27ae60">완료</span>' if _st == "success" else '<span style="color:#c0392b">실패</span>'
        crawl_log_preview += (
            f'<tr><td style="padding:2px 6px">{(_rat or "")[:16]}</td>'
            f'<td style="padding:2px 6px">{_trg_label}</td>'
            f'<td style="padding:2px 6px;text-align:right">{_fc or "-"}</td>'
            f'<td style="padding:2px 6px;text-align:right">{_ec or "-"}</td>'
            f'<td style="padding:2px 6px;text-align:right">{_rc or "-"}</td>'
            f'<td style="padding:2px 6px;text-align:right">{f"{_el:.1f}초" if _el else "-"}</td>'
            f'<td style="padding:2px 6px">{_st_html}</td></tr>'
        )
    if not crawl_log_preview:
        crawl_log_preview = '<tr><td colspan="7" style="padding:6px;color:#aaa;text-align:center">실행 이력 없음</td></tr>'
    # API 키 표시
    api_key_display = ""
    if get_api_key():
        k = get_api_key()
        masked = k[:10] + "****" + k[-4:] if len(k) > 14 else "****"
        api_key_display = f"<div class='card'><p>현재 키: <b>{masked}</b></p></div>"
    else:
        api_key_display = "<div class='card'><p style='color:#c0392b'>저장된 API 키 없음 — .env 또는 아래에서 입력</p></div>"

    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>챗봇 설정 — 로마드(LOMAD)</title>
<style>
 body{{font-family:sans-serif;max-width:800px;margin:24px auto;padding:0 16px;color:#222}}
 h2,h3,h4{{color:#1f3a5f}} a{{color:#2456a6;text-decoration:none}}
 .btn{{background:#1f3a5f;color:#fff;border:none;border-radius:6px;padding:10px 20px;cursor:pointer;font-size:14px;margin-right:8px}}
 .btn-danger{{background:#c0392b}} .btn:disabled{{background:#999}}
 .card{{background:#f4f6f8;border-radius:8px;padding:14px 18px;margin:8px 0}}
 select{{padding:8px 12px;border:1px solid #bbb;border-radius:6px;font-size:14px}}
 .info{{font-size:12px;color:#888}}
 input[type=text],input[type=password],input[type=number],textarea{{padding:8px;border:1px solid #bbb;border-radius:6px;font-size:13px;box-sizing:border-box}}
 textarea{{width:100%;font-family:monospace;line-height:1.6}}
 .tab-bar{{display:flex;gap:0;border-bottom:2px solid #1f3a5f;margin:16px 0 0}}
 .tab-btn{{padding:10px 20px;border:1px solid #dde3e9;border-bottom:none;border-radius:8px 8px 0 0;
   background:#f0f2f5;color:#555;cursor:pointer;font-size:14px;font-weight:bold;margin-right:2px}}
 .tab-btn.active{{background:#1f3a5f;color:#fff;border-color:#1f3a5f}}
 .tab-btn:hover:not(.active){{background:#dde3e9}}
 .tab-content{{display:none;padding:16px 0}}
 .tab-content.active{{display:block}}
 .section-title{{font-size:13px;font-weight:bold;color:#1f3a5f;border-bottom:2px solid #1f3a5f;padding-bottom:4px;margin:24px 0 12px}}
</style></head><body>
<h2>챗봇 설정</h2>
{_admin_nav('settings')}

<div class="tab-bar">
 <div class="tab-btn{' active' if tab=='chatbot' else ''}" onclick="switchTab('chatbot')">챗봇 설정</div>
 <div class="tab-btn{' active' if tab=='crawl' else ''}" onclick="switchTab('crawl')">크롤링</div>
 <div class="tab-btn{' active' if tab=='prompt' else ''}" onclick="switchTab('prompt')">프롬프트</div>
 <div class="tab-btn{' active' if tab=='api' else ''}" onclick="switchTab('api')">API·보안</div>
</div>

<!-- 탭 1: 챗봇 설정 -->
<div id="tab-chatbot" class="tab-content{' active' if tab=='chatbot' else ''}">

<div class="section-title">검색 모드</div>
<form method="post" action="/admin/rag-settings/save" style="margin:12px 0">
 <select name="retrieval_mode">
  <option value="rag" {'selected' if mode=='rag' else ''}>RAG (임베딩 검색, 비용 절감)</option>
  <option value="full" {'selected' if mode=='full' else ''}>FULL (전체 FAQ 주입, 기존 방식)</option>
 </select>
 <label style="margin-left:16px"><input type="checkbox" name="instant_cache" value="1"
  {'checked' if instant=='1' else ''}> 즉답 캐시 (score ≥ {instant_th})</label>
 <label style="margin-left:16px">대화 기억 턴 수: <input type="number" name="history_turns" value="{history_turns}" min="2" max="30" style="width:60px"></label>
 <button class="btn" style="margin-left:12px">저장</button>
</form>
<p class="info">RAG: 관련 FAQ 3~5건만 LLM에 전달 (비용 ↓ 정확도 ↑) / FULL: 전체 FAQ를 프롬프트에 주입 (기존 방식, 비교 테스트용)</p>

<div class="section-title">일일 비용 한도</div>
<form method="post" action="/admin/rag-settings/save-cost-limit" style="margin:12px 0">
 <label>일일 한도 (원화):
  <input type="number" name="daily_cost_limit_krw" value="{cost_limit}"
         min="0" step="1" style="width:120px">
 </label>
 <span class="info" style="margin-left:8px">0 = 무제한 (비활성)</span>
 <label style="margin-left:16px">쿨다운:
  <select name="cost_limit_cooldown_hours">
   {''.join(f'<option value="{h}" {"selected" if str(h)==cooldown_hours else ""}>{h}시간</option>' for h in range(1, 25))}
  </select>
 </label>
 <button class="btn" style="margin-left:12px">저장</button>
</form>
<p class="info">사용자별 LLM 비용 한도. 초과 시 FAQ 즉답 또는 안내 메시지로 대체. 쿨다운 시간 후 자동 해제.</p>

<div class="section-title">채널톡 봇 운영 시간</div>
<form method="post" action="/admin/rag-settings/save-channeltalk" style="margin:12px 0">
 <div class="card">
  <label><b>응답 시작 시각</b>
   <input type="number" name="ct_night_start" value="{ct_night_start_val}"
          min="0" max="23" step="1" style="width:60px;margin-left:8px"> 시
  </label>
  <span class="info" style="margin-left:20px">~</span>
  <label style="margin-left:20px"><b>응답 종료 시각</b>
   <input type="number" name="ct_night_end" value="{ct_night_end_val}"
          min="0" max="24" step="1" style="width:60px;margin-left:8px"> 시
  </label>
  <button class="btn" style="margin-left:16px">저장</button>
  <p class="info" style="margin-top:8px">봇이 자동 응답하는 시간대. 예) 시작 18 · 종료 9 → 18시~익일 09시 응답.
  시작=0, 종료=24 로 설정하면 24시간 응답.</p>
 </div>
</form>

<div class="section-title">모델 선택</div>
<form method="post" action="/admin/prompt/model" style="margin-bottom:12px">
 <select name="model">{model_options}</select>
 <button class="btn" style="margin-left:8px">모델 변경</button>
</form>
<p class="info">시스템 프롬프트 약 {prompt_chars:,}자 + FAQ {faq_chars:,}자 = 합계 약 {total_chars:,}자 (추정 입력 {est_input_tokens:,}토큰/건, 출력 약 {est_output_tokens}토큰/건 가정)</p>
<div style="display:flex;gap:12px;flex-wrap:wrap;margin-bottom:24px">{cost_cards}</div>

<div class="section-title">검색 임계값</div>
<form method="post" action="/admin/rag-settings/save-thresholds" style="margin:12px 0">
 <div class="card" style="margin-bottom:12px">
  <label><b>즉답 캐시 임계값</b>
   <input type="number" name="instant_threshold" value="{instant_th}"
          min="0.80" max="0.99" step="0.01" style="width:80px;margin-left:8px">
  </label>
  <p class="info">이 점수 이상이면 LLM 없이 FAQ 원문을 즉시 반환합니다. 권장: 0.90~0.99.</p>
 </div>
 <div class="card" style="margin-bottom:12px">
  <label><b>지식 주입 임계값</b>
   <input type="number" name="rag_threshold" value="{rag_th}"
          min="0.30" max="0.90" step="0.05" style="width:80px;margin-left:8px">
  </label>
  <p class="info">이 점수 이상인 FAQ를 LLM 프롬프트에 참고 지식으로 주입합니다. 권장: 0.45~0.70.</p>
 </div>
 <div class="card" style="margin-bottom:12px">
  <label><b>검색 결과 최대 건수</b>
   <input type="number" name="rag_top_k" value="{rag_top_k_val}"
          min="1" max="20" step="1" style="width:80px;margin-left:8px">
  </label>
  <p class="info">LLM에 전달할 최대 FAQ 수. 권장: 3~7.</p>
 </div>
 <div class="card" style="margin-bottom:12px">
  <label><b>비용 한도 초과 시 즉답 임계값</b>
   <input type="number" name="cost_limit_threshold" value="{cost_limit_th}"
          min="0.30" max="0.90" step="0.05" style="width:80px;margin-left:8px">
  </label>
  <p class="info">일일 비용 한도 초과 시, 이 점수 이상이면 FAQ로 즉답합니다. 권장: 0.50~0.70.</p>
 </div>
 <button class="btn">임계값 저장</button>
</form>

<div class="section-title">인덱스 상태</div>
<div class="card">
 <p>인메모리 인덱스: <b>{idx_count}건</b></p>
 <p>Active FAQ: {total_faq}건 (임베딩 완료: {total_faq - no_emb}건, 미완료: {no_emb}건)</p>
 <p>임계값: 즉답 ≥ {instant_th} / 지식 주입 ≥ {rag_th} / Top-K: {rag_top_k_val}</p>
</div>
<form method="post" action="/admin/rebuild-index" style="margin:8px 0"
 onsubmit="this.querySelector('button').textContent='재임베딩 처리 중...';this.querySelector('button').disabled=true;return true;">
 <button class="btn btn-danger">FAQ 전체 재임베딩 ({total_faq}건)</button>
</form>
<form method="post" action="/admin/sync-embeddings" style="margin:8px 0"
 onsubmit="this.querySelector('button').textContent='동기화 중...';this.querySelector('button').disabled=true;return true;">
 <button class="btn" style="background:{'#27ae60' if no_emb > 0 else '#999'}" {'disabled' if no_emb == 0 else ''}>
 임베딩 동기화 ({no_emb}건 미완료)</button>
</form>
{f'<p style="color:#27ae60;font-weight:bold;margin:8px 0">{rebuild_result}</p>' if rebuild_result else ''}
</div>

<!-- 탭 2: 크롤링 -->
<div id="tab-crawl" class="tab-content{' active' if tab=='crawl' else ''}">

<div class="section-title">자동 크롤링 스케줄</div>
<form method="post" action="/admin/settings/save-auto-crawl" style="margin:12px 0">
 <div class="card">
  <label><b>자동 크롤링</b>
   <select name="auto_crawl_enabled" style="margin-left:8px">
    <option value="1" {"selected" if auto_crawl_enabled else ""}>ON</option>
    <option value="0" {"" if auto_crawl_enabled else "selected"}>OFF</option>
   </select>
  </label>
  <label style="margin-left:24px"><b>운영 시작</b>
   <input type="number" name="auto_crawl_offset_hours" value="{auto_crawl_offset}"
          min="1" max="12" step="1" style="width:50px;margin:0 4px">시간 전 실행
  </label>
  <label style="margin-left:24px"><b>반복 간격</b>
   <input type="number" name="auto_crawl_interval_hours" value="{auto_crawl_interval}"
          min="0" max="24" step="1" style="width:50px;margin:0 4px">시간 (0=1회만)
  </label>
  <button class="btn" style="margin-left:16px">저장</button>
  <p class="info" style="margin-top:8px">
   예정: 매일 {auto_crawl_start_h:02d}:00 KST 첫 실행
   {f"→ {auto_crawl_interval}시간마다 반복" if auto_crawl_interval > 0 else "(반복 없음)"}
  </p>
  <div id="crawl-live-status">
   <p class="info">마지막 자동 실행: <span id="crawl-last-result">{auto_crawl_last or "없음"}</span></p>
   <p class="info" id="crawl-progress-row" style="display:none">⏳ <b>크롤링 진행 중...</b></p>
   <p class="info" id="crawl-next-row" style="color:#27ae60;font-weight:bold">
    {'▶ 다음 실행 예정: <span id="crawl-countdown">계산 중...</span>' if next_crawl_time else '<span id="crawl-countdown"></span>'}
   </p>
  </div>
 </div>
</form>
<script>
(function() {{
  var nextUnix = {next_crawl_unix_val};
  var inProgress = {'true' if crawl_in_progress_val else 'false'};

  function updateCountdown() {{
    var el = document.getElementById('crawl-countdown');
    if (!el) return;
    if (nextUnix <= 0) {{ el.textContent = ''; return; }}
    var diff = Math.floor(nextUnix - Date.now() / 1000);
    if (diff <= 0) {{ el.textContent = '곧 실행 예정'; return; }}
    var h = Math.floor(diff / 3600);
    var m = Math.floor((diff % 3600) / 60);
    var s = diff % 60;
    el.textContent = (h ? h + '시간 ' : '') + m + '분 ' + s + '초 후 실행';
  }}
  setInterval(updateCountdown, 1000);
  updateCountdown();

  function applyState() {{
    var pRow = document.getElementById('crawl-progress-row');
    var nRow = document.getElementById('crawl-next-row');
    if (pRow) pRow.style.display = inProgress ? '' : 'none';
    if (nRow) nRow.style.display = inProgress ? 'none' : '';
  }}
  applyState();

  function pollStatus() {{
    fetch('/admin/crawl-status')
      .then(function(r) {{ return r.json(); }})
      .then(function(d) {{
        var wasProgress = inProgress;
        inProgress = d.in_progress;
        nextUnix = d.next_crawl_unix || 0;
        applyState();
        if (wasProgress && !inProgress && d.last_result) {{
          var el = document.getElementById('crawl-last-result');
          if (el) el.textContent = d.last_result;
        }}
        setTimeout(pollStatus, inProgress ? 5000 : 30000);
      }})
      .catch(function() {{ setTimeout(pollStatus, 30000); }});
  }}
  setTimeout(pollStatus, inProgress ? 5000 : 30000);
}})();
</script>

<div class="section-title">수동 크롤링</div>
<form method="post" action="/admin/faq/crawl-run" style="margin:12px 0"
 onsubmit="this.querySelector('button').textContent='크롤링 중...';this.querySelector('button').disabled=true;return true;">
 <button class="btn">lomad.co.kr 크롤링 실행</button>
</form>

<div class="section-title">최근 크롤링 로그 (최근 3건)</div>
<div style="overflow-x:auto">
<table style="font-size:12px;border-collapse:collapse;width:100%">
<tr style="background:#f5f5f5">
 <th style="padding:4px 6px;text-align:left">시각</th>
 <th style="padding:4px 6px;text-align:left">방식</th>
 <th style="padding:4px 6px;text-align:right">FAQ</th>
 <th style="padding:4px 6px;text-align:right">임베딩</th>
 <th style="padding:4px 6px;text-align:right">RAG</th>
 <th style="padding:4px 6px;text-align:right">소요</th>
 <th style="padding:4px 6px;text-align:left">상태</th>
</tr>
{crawl_log_preview}
</table>
</div>
<p style="margin-top:8px"><a href="/admin/crawl-logs">전체 로그 보기 &rarr;</a></p>
</div>

<!-- 탭 3: 프롬프트 -->
<div id="tab-prompt" class="tab-content{' active' if tab=='prompt' else ''}">

<p class="info">수정 후 저장하면 <b>서버 재시작 없이 바로</b> 다음 상담부터 적용됩니다.</p>

<div class="section-title">FULL 모드 프롬프트</div>
<p class="info">FULL 모드에서 사용. {{{{FAQ}}}} 자리에 FAQ 테이블 전체가 자동 삽입됩니다. 이 플레이스홀더를 삭제하지 마세요.</p>
<form method="post" action="/admin/prompt/save">
 <textarea name="prompt" rows="20">{_html.escape(prompt)}</textarea>
 <br><button class="btn" style="margin-top:8px">FULL 프롬프트 저장</button>
</form>

<div class="section-title">RAG 모드 프롬프트</div>
<p class="info">RAG 모드에서 사용. 이 프롬프트 + 검색된 관련 FAQ(상위 5건)만 LLM에 전달됩니다. {{{{FAQ}}}} 플레이스홀더는 사용하지 않습니다.</p>
<form method="post" action="/admin/prompt/rag-save">
 <textarea name="rag_prompt" rows="20">{_html.escape(rag_prompt)}</textarea>
 <br><button class="btn" style="margin-top:8px">RAG 프롬프트 저장</button>
</form>
</div>

<!-- 탭 4: API·보안 -->
<div id="tab-api" class="tab-content{' active' if tab=='api' else ''}">

<div class="section-title">API 키 관리</div>
{api_key_display}
<form method="post" action="/admin/settings/save-apikey" style="margin:12px 0">
 <label>새 API 키:
  <input type="password" name="anthropic_api_key" id="apikey_input" placeholder="sk-ant-..."
         style="width:340px;margin-left:8px">
 </label>
 <button type="button" onclick="var i=document.getElementById('apikey_input');i.type=i.type==='password'?'text':'password';this.textContent=i.type==='password'?'보기':'숨기기'"
         style="margin-left:6px;padding:8px 12px;border:1px solid #bbb;border-radius:6px;cursor:pointer;background:#f4f6f8;font-size:13px">보기</button>
 <button class="btn" style="margin-left:8px">저장</button>
</form>
<p class="info">Anthropic API 키를 DB에 암호화 저장합니다. 저장 즉시 반영 (서버 재시작 불필요).<br>
FERNET_KEY는 .env에 별도 보관 — 분실 시 DB의 키 복구 불가.</p>

<div class="section-title">패스워드 변경</div>
<div class="card">
<form method="post" action="/admin/settings/save-password" style="display:flex;flex-direction:column;gap:10px;max-width:400px">
 <label>현재 패스워드:
  <input type="password" name="current_password" placeholder="현재 패스워드" style="width:100%;margin-top:4px">
 </label>
 <label>새 패스워드:
  <input type="password" name="new_password" placeholder="새 패스워드 (8자 이상 권장)" style="width:100%;margin-top:4px">
 </label>
 <label>새 패스워드 확인:
  <input type="password" name="new_password2" placeholder="새 패스워드 다시 입력" style="width:100%;margin-top:4px">
 </label>
 <button class="btn" style="width:fit-content">패스워드 변경</button>
</form>
<p class="info" style="margin-top:8px">초기값: .env의 WEB_PASSWORD. 변경 후 DB에 저장되며 서버 재시작 없이 즉시 반영됩니다.</p>
</div>
</div>

<script>
function switchTab(tab){{
 document.querySelectorAll('.tab-btn').forEach(function(b,i){{
  var tabs=['chatbot','crawl','prompt','api'];
  b.classList.toggle('active', tabs[i]===tab);
 }});
 document.querySelectorAll('.tab-content').forEach(function(c){{ c.classList.remove('active'); }});
 document.getElementById('tab-'+tab).classList.add('active');
 history.replaceState(null,null,'?tab='+tab);
}}
// URL 파라미터로 탭 복원
(function(){{
 var params=new URLSearchParams(location.search);
 var t=params.get('tab');
 if(t&&['chatbot','crawl','prompt','api'].indexOf(t)>=0) switchTab(t);
}})();
</script>
{toast_html()}</body></html>"""


# ── 구 URL 리다이렉트 ─────────────────────────────────────────────
@app.get("/admin/rag-settings")
async def old_rag_settings():
    return RedirectResponse("/admin/settings", status_code=301)


_LEGACY_RAG_HTML_START = """<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>RAG 설정 — 로마드(LOMAD)</title>
<style>
 body{{font-family:sans-serif;max-width:700px;margin:24px auto;padding:0 16px;color:#222}}
 h2,h3{{color:#1f3a5f}} a{{color:#2456a6;text-decoration:none}}
 .btn{{background:#1f3a5f;color:#fff;border:none;border-radius:6px;padding:10px 20px;cursor:pointer;font-size:14px;margin-right:8px}}
 .btn-danger{{background:#c0392b}} .btn:disabled{{background:#999}}
 .card{{background:#f4f6f8;border-radius:8px;padding:14px 18px;margin:8px 0}}
 select{{padding:8px 12px;border:1px solid #bbb;border-radius:6px;font-size:14px}}
 .info{{font-size:12px;color:#888}}
</style></head><body>
<h2>RAG 설정</h2>

<h3>검색 모드</h3>
<form method="post" action="/admin/rag-settings/save" style="margin:12px 0">
 <select name="retrieval_mode">
  <option value="rag" {'selected' if mode=='rag' else ''}>RAG (임베딩 검색, 비용 절감)</option>
  <option value="full" {'selected' if mode=='full' else ''}>FULL (전체 FAQ 주입, 기존 방식)</option>
 </select>
 <label style="margin-left:16px"><input type="checkbox" name="instant_cache" value="1"
  {'checked' if instant=='1' else ''}> 즉답 캐시 (score ≥ {instant_th})</label>
 <label style="margin-left:16px">대화 기억 턴 수: <input type="number" name="history_turns" value="{history_turns}" min="2" max="30" style="width:60px"></label>
 <button class="btn" style="margin-left:12px">저장</button>
</form>
<p class="info">RAG: 관련 FAQ 3~5건만 LLM에 전달 (비용 ↓ 정확도 ↑) / FULL: 전체 FAQ를 프롬프트에 주입 (기존 방식, 비교 테스트용)</p>

<h3>일일 비용 한도</h3>
<form method="post" action="/admin/rag-settings/save-cost-limit" style="margin:12px 0">
 <label>일일 한도 (원화):
  <input type="number" name="daily_cost_limit_krw" value="{cost_limit}"
         min="0" step="1" style="width:120px">
 </label>
 <span class="info" style="margin-left:8px">0 = 무제한 (비활성)</span>
 <label style="margin-left:16px">쿨다운:
  <select name="cost_limit_cooldown_hours">
   {''.join(f'<option value="{h}" {"selected" if str(h)==cooldown_hours else ""}>{h}시간</option>' for h in range(1, 25))}
  </select>
 </label>
 <button class="btn" style="margin-left:12px">저장</button>
</form>
<p class="info">사용자별 LLM 비용 한도. 초과 시 FAQ 즉답 또는 안내 메시지로 대체. 쿨다운 시간 후 자동 해제.</p>

<h3>인덱스 상태</h3>
<div class="card">
 <p>인메모리 인덱스: <b>{idx_count}건</b></p>
 <p>Active FAQ: {total_faq}건 (임베딩 완료: {total_faq - no_emb}건, 미완료: {no_emb}건)</p>
 <p>임계값: 즉답 ≥ {instant_th} / 지식 주입 ≥ {rag_th} / Top-K: {rag_top_k_val}</p>
</div>

<h3>검색 임계값 설정</h3>
<form method="post" action="/admin/rag-settings/save-thresholds" style="margin:12px 0">

 <div class="card" style="margin-bottom:12px">
  <label><b>즉답 캐시 임계값</b>
   <input type="number" name="instant_threshold" value="{instant_th}"
          min="0.80" max="0.99" step="0.01" style="width:80px;margin-left:8px">
  </label>
  <p class="info">이 점수 이상이면 LLM 없이 FAQ 원문을 즉시 반환합니다.
  권장: 0.90~0.99. 낮추면 즉답이 많아지나 오답 위험 증가.</p>
 </div>

 <div class="card" style="margin-bottom:12px">
  <label><b>지식 주입 임계값</b>
   <input type="number" name="rag_threshold" value="{rag_th}"
          min="0.30" max="0.90" step="0.05" style="width:80px;margin-left:8px">
  </label>
  <p class="info">이 점수 이상인 FAQ를 LLM 프롬프트에 참고 지식으로 주입합니다.
  권장: 0.45~0.70. 낮추면 더 많은 FAQ가 주입되나 노이즈 증가.</p>
 </div>

 <div class="card" style="margin-bottom:12px">
  <label><b>검색 결과 최대 건수</b>
   <input type="number" name="rag_top_k" value="{rag_top_k_val}"
          min="1" max="20" step="1" style="width:80px;margin-left:8px">
  </label>
  <p class="info">LLM에 전달할 최대 FAQ 수. 권장: 3~7.
  많을수록 정보량 증가하나 프롬프트 비용도 증가.</p>
 </div>

 <div class="card" style="margin-bottom:12px">
  <label><b>비용 한도 초과 시 즉답 임계값</b>
   <input type="number" name="cost_limit_threshold" value="{cost_limit_th}"
          min="0.30" max="0.90" step="0.05" style="width:80px;margin-left:8px">
  </label>
  <p class="info">일일 비용 한도 초과 시, 이 점수 이상이면 FAQ로 즉답합니다.
  미달이면 고정 안내 메시지를 반환합니다. 권장: 0.50~0.70.</p>
 </div>

 <button class="btn">임계값 저장</button>
</form>

<h3>채널톡 봇 운영 시간</h3>
<form method="post" action="/admin/rag-settings/save-channeltalk" style="margin:12px 0">
 <div class="card">
  <label><b>응답 시작 시각</b>
   <input type="number" name="ct_night_start" value="{ct_night_start_val}"
          min="0" max="23" step="1" style="width:60px;margin-left:8px"> 시
  </label>
  <span class="info" style="margin-left:20px">~</span>
  <label style="margin-left:20px"><b>응답 종료 시각</b>
   <input type="number" name="ct_night_end" value="{ct_night_end_val}"
          min="0" max="24" step="1" style="width:60px;margin-left:8px"> 시
  </label>
  <button class="btn" style="margin-left:16px">저장</button>
  <p class="info" style="margin-top:8px">봇이 자동 응답하는 시간대. 예) 시작 18 · 종료 9 → 18시~익일 09시 응답.
  시작=0, 종료=24 로 설정하면 24시간 응답.</p>
 </div>
</form>

<h3>자동 크롤링 스케줄</h3>
<form method="post" action="/admin/settings/save-auto-crawl" style="margin:12px 0">
 <div class="card">
  <label><b>자동 크롤링</b>
   <select name="auto_crawl_enabled" style="margin-left:8px">
    <option value="1" {"selected" if auto_crawl_enabled else ""}>ON</option>
    <option value="0" {"" if auto_crawl_enabled else "selected"}>OFF</option>
   </select>
  </label>
  <label style="margin-left:24px"><b>운영 시작</b>
   <input type="number" name="auto_crawl_offset_hours" value="{auto_crawl_offset}"
          min="1" max="12" step="1" style="width:50px;margin:0 4px">시간 전 실행
  </label>
  <label style="margin-left:24px"><b>반복 간격</b>
   <input type="number" name="auto_crawl_interval_hours" value="{auto_crawl_interval}"
          min="0" max="24" step="1" style="width:50px;margin:0 4px">시간 (0=1회만)
  </label>
  <button class="btn" style="margin-left:16px">저장</button>
  <p class="info" style="margin-top:8px">
   예정: 매일 {auto_crawl_start_h:02d}:00 KST 첫 실행
   {f"→ {auto_crawl_interval}시간마다 반복" if auto_crawl_interval > 0 else "(반복 없음)"}
  </p>
  <p class="info">마지막 자동 실행: {auto_crawl_last or "없음"}</p>
 </div>
</form>

<h3>FAQ 전체 재임베딩</h3>
<p class="info">임베딩 모델 교체, CSV 대량 적재 후, 또는 embedding 불일치 시 사용합니다. active FAQ 전체를 다시 인코딩합니다.</p>
<form method="post" action="/admin/rebuild-index"
 onsubmit="this.querySelector('button').textContent='재임베딩 처리 중...';this.querySelector('button').disabled=true;return true;">
 <button class="btn btn-danger">FAQ 전체 재임베딩 ({total_faq}건)</button>
</form>
{f'<p style="color:#27ae60;font-weight:bold;margin:8px 0">{rebuild_result}</p>' if rebuild_result else ''}

<h3>임베딩 동기화</h3>
<p class="info">임베딩이 안 된 FAQ가 있으면 해당 건만 인코딩합니다. (신규 추가·CSV 업로드 후 사용)</p>
<form method="post" action="/admin/sync-embeddings"
 onsubmit="this.querySelector('button').textContent='동기화 중...';this.querySelector('button').disabled=true;return true;">
 <button class="btn" style="background:{'#27ae60' if no_emb > 0 else '#999'}" {'disabled' if no_emb == 0 else ''}>
 임베딩 동기화 ({no_emb}건 미완료)</button>
</form>

<p style="margin-top:16px"><a href="/admin/synonyms/manage">&rarr; 동의어 관리</a></p>

<h3>API 키 관리</h3>
{"<div class='card'><p>현재 키: <b>" + (lambda k: k[:10] + "****" + k[-4:] if len(k) > 14 else "****")(get_api_key()) + "</b></p></div>" if get_api_key() else "<div class='card'><p style='color:#c0392b'>저장된 API 키 없음 — .env 또는 아래에서 입력</p></div>"}
<form method="post" action="/admin/settings/save-apikey" style="margin:12px 0">
 <label>새 API 키:
  <input type="password" name="anthropic_api_key" id="apikey_input" placeholder="sk-ant-..."
         style="width:340px;padding:8px 10px;border:1px solid #bbb;border-radius:6px;font-size:14px;margin-left:8px">
 </label>
 <button type="button" onclick="var i=document.getElementById('apikey_input');i.type=i.type==='password'?'text':'password';this.textContent=i.type==='password'?'보기':'숨기기'"
         style="margin-left:6px;padding:8px 12px;border:1px solid #bbb;border-radius:6px;cursor:pointer;background:#f4f6f8;font-size:13px">보기</button>
 <button class="btn" style="margin-left:8px">저장</button>
</form>
"""  # _LEGACY_RAG_HTML_START end


@app.post("/admin/settings/save-apikey")
async def admin_save_apikey(request: Request):
    form = await request.form()
    new_key = (form.get("anthropic_api_key") or "").strip()
    if not new_key:
        return redirect_with_msg("/admin/settings?tab=api", "API 키를 입력해주세요", "error")
    if not new_key.startswith("sk-ant-"):
        return redirect_with_msg("/admin/settings?tab=api", "유효하지 않은 API 키 형식입니다", "error")
    set_setting("anthropic_api_key_enc", encrypt_value(new_key))
    global _client, _client_key_hash
    _client = None
    _client_key_hash = ""
    return redirect_with_msg("/admin/settings?tab=api", "API 키가 저장되었습니다. 서버 재시작 없이 즉시 반영됩니다.")


@app.post("/admin/settings/save-password")
async def admin_save_password(request: Request):
    form = await request.form()
    current_pw = (form.get("current_password") or "").strip()
    new_pw     = (form.get("new_password") or "").strip()
    new_pw2    = (form.get("new_password2") or "").strip()
    # 현재 패스워드 검증 (해시/평문 양쪽 지원)
    stored_pw = get_setting("web_password") or WEB_PASSWORD
    salt = get_setting("web_password_salt") or ""
    if _is_hashed_password(stored_pw) and salt:
        if not _verify_password(current_pw, stored_pw, salt):
            return redirect_with_msg("/admin/settings?tab=api", "현재 패스워드가 올바르지 않습니다", "error")
    else:
        if current_pw != stored_pw:
            return redirect_with_msg("/admin/settings?tab=api", "현재 패스워드가 올바르지 않습니다", "error")
    if not new_pw:
        return redirect_with_msg("/admin/settings?tab=api", "새 패스워드를 입력해주세요", "error")
    if new_pw != new_pw2:
        return redirect_with_msg("/admin/settings?tab=api", "새 패스워드가 일치하지 않습니다", "error")
    new_hash, new_salt = _hash_password(new_pw)
    set_setting("web_password", new_hash)
    set_setting("web_password_salt", new_salt)
    return redirect_with_msg("/admin/settings?tab=api", "패스워드가 변경되었습니다")


@app.post("/admin/rag-settings/save")
async def admin_rag_settings_save(request: Request):
    form = await request.form()
    mode = form.get("retrieval_mode", "rag")
    instant = "1" if form.get("instant_cache") == "1" else "0"
    try:
        history_turns = max(2, min(30, int(form.get("history_turns", HISTORY_TURNS_DEFAULT))))
    except (ValueError, TypeError):
        history_turns = HISTORY_TURNS_DEFAULT
    set_setting("retrieval_mode", mode)
    set_setting("instant_cache_enabled", instant)
    set_setting("history_turns", str(history_turns))
    return redirect_with_msg("/admin/settings?tab=chatbot", "RAG 설정 저장 완료")


@app.post("/admin/rag-settings/save-cost-limit")
async def admin_save_cost_limit(request: Request):
    form = await request.form()
    try:
        limit_val = max(0, int(form.get("daily_cost_limit_krw", "0")))
    except (ValueError, TypeError):
        limit_val = 0
    try:
        cooldown_val = max(1, min(24, int(form.get("cost_limit_cooldown_hours", "1"))))
    except (ValueError, TypeError):
        cooldown_val = 1
    set_setting("daily_cost_limit_krw", str(limit_val))
    set_setting("cost_limit_cooldown_hours", str(cooldown_val))
    return redirect_with_msg("/admin/settings?tab=chatbot", "비용 한도 설정 저장 완료")


@app.post("/admin/rag-settings/save-thresholds")
async def admin_save_thresholds(request: Request):
    form = await request.form()

    # instant_threshold: 0.80 ~ 0.99
    try:
        instant_th = max(0.80, min(0.99, float(form.get("instant_threshold", INSTANT_THRESHOLD))))
    except (ValueError, TypeError):
        instant_th = INSTANT_THRESHOLD

    # rag_threshold: 0.30 ~ 0.90
    try:
        rag_th = max(0.30, min(0.90, float(form.get("rag_threshold", RAG_THRESHOLD))))
    except (ValueError, TypeError):
        rag_th = RAG_THRESHOLD

    # rag_top_k: 1 ~ 20
    try:
        top_k = max(1, min(20, int(form.get("rag_top_k", RAG_TOP_K))))
    except (ValueError, TypeError):
        top_k = RAG_TOP_K

    # cost_limit_threshold: 0.30 ~ 0.90
    try:
        cost_th = max(0.30, min(0.90, float(form.get("cost_limit_threshold", RAG_THRESHOLD))))
    except (ValueError, TypeError):
        cost_th = RAG_THRESHOLD

    set_setting("instant_threshold", f"{instant_th:.2f}")
    set_setting("rag_threshold", f"{rag_th:.2f}")
    set_setting("rag_top_k", str(top_k))
    set_setting("cost_limit_threshold", f"{cost_th:.2f}")

    return redirect_with_msg("/admin/settings?tab=chatbot", "임계값 설정 저장 완료")


@app.post("/admin/rag-settings/save-channeltalk")
async def admin_save_channeltalk(request: Request):
    form = await request.form()
    try:
        night_start = max(0, min(23, int(form.get("ct_night_start", CT_NIGHT_START))))
    except (ValueError, TypeError):
        night_start = CT_NIGHT_START
    try:
        night_end = max(0, min(24, int(form.get("ct_night_end", CT_NIGHT_END))))
    except (ValueError, TypeError):
        night_end = CT_NIGHT_END
    set_setting("ct_night_start", str(night_start))
    set_setting("ct_night_end", str(night_end))
    return redirect_with_msg("/admin/settings?tab=chatbot", "채널톡 운영 시간 저장 완료")


@app.post("/admin/settings/save-auto-crawl")
async def admin_save_auto_crawl(request: Request):
    form = await request.form()
    enabled  = "1" if form.get("auto_crawl_enabled") == "1" else "0"
    try:
        offset = max(1, min(12, int(form.get("auto_crawl_offset_hours") or 1)))
    except (ValueError, TypeError):
        offset = 1
    try:
        interval = max(0, min(24, int(form.get("auto_crawl_interval_hours") or 0)))
    except (ValueError, TypeError):
        interval = 0
    set_setting("auto_crawl_enabled", enabled)
    set_setting("auto_crawl_offset_hours", str(offset))
    set_setting("auto_crawl_interval_hours", str(interval))
    # 저장 시점부터 interval 카운트다운 시작
    global _AUTO_CRAWL_LAST_TS
    _AUTO_CRAWL_LAST_TS = time.time()
    set_setting("auto_crawl_last_ts", str(_AUTO_CRAWL_LAST_TS))
    start_h = _get_auto_crawl_start_hour()
    rep = f", {interval}시간마다 반복" if interval > 0 else ", 1회만"
    return redirect_with_msg(
        "/admin/settings?tab=crawl",
        f"자동 크롤링 {'ON' if enabled == '1' else 'OFF'} — 매일 {start_h:02d}:00{rep}"
    )


@app.post("/admin/rebuild-index")
async def admin_rebuild_index():
    """전체 FAQ 재임베딩 + 인덱스 리로드."""
    t0 = time.time()
    con = db()
    rows = con.execute("SELECT id, question FROM faq WHERE active=1").fetchall()
    con.close()

    if not rows:
        return redirect_with_msg("/admin/settings?tab=chatbot", "재임베딩할 FAQ가 없습니다", "info")

    model = get_embed_model()
    texts = [f"passage: {q}" for _, q in rows]
    vecs = model.encode(texts, normalize_embeddings=True, batch_size=32)

    con = db()
    for (fid, _), v in zip(rows, vecs):
        con.execute("UPDATE faq SET embedding=? WHERE id=?", (v.astype(np.float32).tobytes(), fid))
    con.commit()
    con.close()

    reload_index()
    elapsed = time.time() - t0
    print(f"[재임베딩] {len(rows)}건 완료 · {elapsed:.1f}초")
    set_setting("_rebuild_result", f"{len(rows)}건 재임베딩 완료 · {elapsed:.1f}초 · 인덱스 {len(INDEX['ids'])}건")
    return redirect_with_msg("/admin/settings?tab=chatbot", "재임베딩 완료")


@app.post("/admin/sync-embeddings")
async def admin_sync_embeddings():
    """임베딩 미완료 FAQ만 인코딩 + 인덱스 리로드."""
    enc_cnt, enc_sec = encode_missing()
    reload_index()
    set_setting("_rebuild_result", f"{enc_cnt}건 동기화 완료 · {enc_sec:.1f}초 · 인덱스 {len(INDEX['ids'])}건")
    return redirect_with_msg("/admin/settings?tab=chatbot", "임베딩 동기화 완료")


# ── 동의어 관리 페이지 ────────────────────────────────────────────

@app.get("/admin/synonyms/manage")
async def old_synonyms_manage():
    return RedirectResponse("/admin/faq?tab=synonyms", status_code=301)


_LEGACY_SYN_PAGE_HTML = """<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>동의어 관리 — 로마드(LOMAD)</title>
<style>
 body{{font-family:sans-serif;max-width:800px;margin:24px auto;padding:0 16px;color:#222}}
 h2,h3{{color:#1f3a5f}} a{{color:#2456a6;text-decoration:none}}
 .btn{{background:#1f3a5f;color:#fff;border:none;border-radius:6px;padding:10px 20px;cursor:pointer;font-size:14px;margin-right:8px}}
 .btn-danger{{background:#c0392b}} .btn:disabled{{background:#999}}
 .card{{background:#f4f6f8;border-radius:8px;padding:14px 18px;margin:8px 0}}
 .info{{font-size:12px;color:#888}}
 .section-title{{font-size:13px;font-weight:bold;color:#1f3a5f;border-bottom:2px solid #1f3a5f;padding-bottom:4px;margin:28px 0 12px}}
</style></head><body>
<h2>동의어 관리</h2>
<p class="info">크롤링 FAQ 질문에 동의어를 추가하여 RAG 검색 정확도를 높입니다.<br>
동의어는 다음 크롤링 실행 시 FAQ 질문에 자동 반영됩니다.</p>

<div class="section-title">자동 빌드</div>
<div style="margin:12px 0">
 <button class="btn" id="synExtractBtn" onclick="extractSynonyms()" style="background:#2980b9">동의어 빌드</button>
 <span class="info" style="margin-left:8px">Haiku 1회 호출 · 예상 비용 ~₩10</span>
</div>
<p class="info">크롤링 FAQ 상품 데이터 기반으로 카테고리별 동의어를 LLM이 자동 추출합니다.</p>
<div id="synExtractResult" style="display:none;margin:12px 0">
 <div class="card" style="padding:0;overflow:hidden">
  <table style="width:100%;border-collapse:collapse;font-size:13px" id="synSuggestTable">
   <thead><tr style="background:#e8ecf0"><th style="padding:8px;text-align:left">카테고리</th><th style="padding:8px;text-align:left">현재 동의어</th><th style="padding:8px;text-align:left">추천 동의어</th><th style="padding:8px;width:80px">액션</th></tr></thead>
   <tbody id="synSuggestBody"></tbody>
  </table>
 </div>
 <div style="text-align:right;margin:8px 0">
  <span id="synExtractCost" class="info"></span>
  <button class="btn" onclick="applyAllSynonyms()" style="margin-left:8px;background:#27ae60">전체 적용</button>
 </div>
</div>

<div class="section-title">등록된 동의어</div>
<div class="card" style="padding:0;overflow:hidden">
<table style="width:100%;border-collapse:collapse;font-size:13px">
 <thead><tr style="background:#e8ecf0"><th style="padding:8px;text-align:left">키워드</th><th style="padding:8px;text-align:left">동의어 (편집 가능)</th><th style="padding:8px;width:120px">액션</th></tr></thead>
 <tbody id="synCurrentBody">
  {syn_rows_html}
 </tbody>
</table>
</div>

<div class="section-title">수동 추가</div>
<div style="display:flex;gap:8px;align-items:center;margin:8px 0">
 <input type="text" id="synNewKw" placeholder="키워드" style="padding:6px 10px;border:1px solid #ccc;border-radius:4px;width:120px;font-size:13px">
 <input type="text" id="synNewVal" placeholder="동의어 (공백 구분)" style="padding:6px 10px;border:1px solid #ccc;border-radius:4px;flex:1;font-size:13px">
 <button class="btn" style="padding:6px 14px;font-size:13px" onclick="addSynonym()">추가</button>
</div>

<script>
async function extractSynonyms(){{
  var btn=document.getElementById('synExtractBtn');
  btn.textContent='추출 중...';btn.disabled=true;
  try{{
    var r=await fetch('/admin/synonyms/extract',{{method:'POST'}});
    var d=await r.json();
    if(d.error){{showToast(d.error,'error');return;}}
    document.getElementById('synExtractCost').textContent='비용: ₩'+d.cost_krw;
    var tb=document.getElementById('synSuggestBody');tb.innerHTML='';
    d.results.forEach(function(item){{
      var tr=document.createElement('tr');
      tr.dataset.keyword=item.keyword;tr.dataset.suggested=item.suggested;
      var changed=item.changed;
      tr.innerHTML='<td style="padding:6px 8px;font-weight:bold">'+item.keyword+'</td>'
        +'<td style="padding:6px 8px;color:#888">'+(item.current||'(없음)')+'</td>'
        +'<td style="padding:6px 8px"><input type="text" value="'+item.suggested+'" style="width:100%;padding:4px 8px;border:1px solid #ccc;border-radius:4px;font-size:13px" data-sug-input></td>'
        +'<td style="padding:6px 8px">'+(changed?'<button class="btn" style="padding:4px 10px;font-size:12px;background:#27ae60" onclick="applySingle(this)">적용</button>':'<span style="color:#888">-</span>')+'</td>';
      tb.appendChild(tr);
    }});
    document.getElementById('synExtractResult').style.display='block';
    showToast('동의어 추출 완료','success');
  }}catch(e){{showToast('추출 실패: '+e,'error');}}
  finally{{btn.textContent='동의어 빌드';btn.disabled=false;}}
}}
async function applySingle(btn){{
  var tr=btn.closest('tr');
  var kw=tr.dataset.keyword;
  var syn=tr.querySelector('[data-sug-input]').value.trim();
  if(!syn)return;
  var r=await fetch('/admin/synonyms/apply',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{keyword:kw,synonyms:syn}})}});
  var d=await r.json();
  if(d.ok){{showToast(kw+' 적용 완료','success');btn.textContent='완료';btn.disabled=true;btn.style.background='#999';refreshCurrentTable();}}
}}
async function applyAllSynonyms(){{
  var rows=document.querySelectorAll('#synSuggestBody tr');
  var items=[];
  rows.forEach(function(tr){{
    var inp=tr.querySelector('[data-sug-input]');
    if(inp&&inp.value.trim())items.push({{keyword:tr.dataset.keyword,synonyms:inp.value.trim()}});
  }});
  if(!items.length)return;
  var r=await fetch('/admin/synonyms/apply-all',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{items:items}})}});
  var d=await r.json();
  if(d.ok){{showToast(d.count+'건 일괄 적용 완료','success');refreshCurrentTable();
    rows.forEach(function(tr){{var b=tr.querySelector('button');if(b){{b.textContent='완료';b.disabled=true;b.style.background='#999';}}}});
  }}
}}
async function saveSynonym(btn){{
  var tr=btn.closest('tr');var kw=tr.dataset.kw;
  var syn=tr.querySelector('[data-syn-input]').value.trim();
  if(!syn)return;
  var r=await fetch('/admin/synonyms/save',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{keyword:kw,synonyms:syn}})}});
  var d=await r.json();
  if(d.ok)showToast(kw+' 저장 완료','success');
}}
async function deleteSynonym(btn){{
  var tr=btn.closest('tr');var kw=tr.dataset.kw;
  if(!confirm(kw+' 동의어를 삭제할까요?'))return;
  var r=await fetch('/admin/synonyms/delete',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{keyword:kw}})}});
  var d=await r.json();
  if(d.ok){{tr.remove();showToast(kw+' 삭제 완료','success');}}
}}
async function addSynonym(){{
  var kw=document.getElementById('synNewKw').value.trim();
  var syn=document.getElementById('synNewVal').value.trim();
  if(!kw||!syn){{showToast('키워드와 동의어를 입력해주세요','error');return;}}
  var r=await fetch('/admin/synonyms/save',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{keyword:kw,synonyms:syn}})}});
  var d=await r.json();
  if(d.ok){{showToast(kw+' 추가 완료','success');document.getElementById('synNewKw').value='';document.getElementById('synNewVal').value='';refreshCurrentTable();}}
}}
async function refreshCurrentTable(){{
  var r=await fetch('/admin/synonyms');var list=await r.json();
  var tb=document.getElementById('synCurrentBody');tb.innerHTML='';
  if(!list.length){{tb.innerHTML='<tr><td colspan="3" style="padding:12px;color:#888;text-align:center">등록된 동의어가 없습니다.</td></tr>';return;}}
  list.forEach(function(item){{
    var tr=document.createElement('tr');tr.dataset.kw=item.keyword;
    tr.innerHTML='<td style="padding:6px 8px;font-weight:bold">'+item.keyword+'</td>'
      +'<td style="padding:6px 8px"><input type="text" value="'+item.synonyms+'" style="width:100%;padding:4px 8px;border:1px solid #ccc;border-radius:4px;font-size:13px" data-syn-input></td>'
      +'<td style="padding:6px 8px;white-space:nowrap"><button class="btn" style="padding:4px 10px;font-size:12px" onclick="saveSynonym(this)">저장</button> <button class="btn btn-danger" style="padding:4px 10px;font-size:12px" onclick="deleteSynonym(this)">삭제</button></td>';
    tb.appendChild(tr);
  }});
}}
</script>
"""  # _LEGACY_SYN_PAGE_HTML end


# ── 동의어 관리 API ──────────────────────────────────────────────

@app.get("/admin/synonyms")
async def admin_synonyms_list():
    """등록된 동의어 목록 JSON 반환."""
    ensure_synonyms_table()
    con = db()
    rows = con.execute("SELECT keyword, synonyms, updated_at FROM synonyms ORDER BY keyword").fetchall()
    con.close()
    return [{"keyword": r[0], "synonyms": r[1], "updated_at": r[2]} for r in rows]


@app.post("/admin/synonyms/extract")
async def admin_synonyms_extract():
    """크롤링 FAQ DB에서 카테고리별 상품명을 읽고, LLM으로 동의어 후보를 추출."""
    ensure_synonyms_table()
    con = db()
    # 크롤링 개별 상품 FAQ에서 카테고리·상품명 추출
    rows = con.execute(
        "SELECT question FROM faq WHERE source='crawl' AND question LIKE '[%]%가격이 얼마인가요?%'"
    ).fetchall()
    # 기존 동의어
    existing = dict(con.execute("SELECT keyword, synonyms FROM synonyms").fetchall())
    con.close()

    if not rows:
        return {"error": "크롤링 FAQ가 없습니다. 먼저 크롤링을 실행해주세요."}

    # 카테고리별 상품명 파싱: "[오디오] 브랜드 상품명 가격이 얼마인가요?"
    import re as _re
    _real_cats = {"가구", "조명", "오디오", "가전", "리빙", "키친", "홈데코", "욕실"}
    cat_products = {}
    for (q,) in rows:
        m = _re.match(r"\[([^\]]+)\]\s*(.+?)\s*가격이 얼마인가요", q)
        if m:
            cat = m.group(1)
            if cat not in _real_cats:
                continue
            prod_name = m.group(2).strip()
            cat_products.setdefault(cat, []).append(prod_name)

    if not cat_products:
        return {"error": "카테고리별 상품 데이터를 파싱할 수 없습니다."}

    # LLM 프롬프트 구성
    lines = []
    for cat, prods in sorted(cat_products.items()):
        sample = prods[:20]  # 카테고리당 최대 20개
        lines.append(f"{cat}: {', '.join(sample)}")

    prompt_text = (
        "아래는 쇼핑몰의 카테고리별 상품 목록입니다.\n"
        "각 카테고리를 고객이 검색할 때 사용할 수 있는 한국어 동의어/하위어/관련어를 추출해주세요.\n"
        "- 브랜드명은 제외하고 상품 유형, 일반적인 호칭만 포함\n"
        "- 각 카테고리당 5~10개 단어\n"
        "- 반드시 JSON 형식으로만 응답: {\"카테고리\": \"동의어1 동의어2 ...\"}\n\n"
        + "\n".join(lines)
    )

    try:
        client = get_client()
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt_text}],
        )
        raw = resp.content[0].text
        # 비용 계산
        usd_to_krw = get_usd_to_krw()
        prices = get_model_prices("claude-haiku-4-5-20251001")
        pin, pout = prices
        cost_usd = (resp.usage.input_tokens / 1_000_000 * pin
                    + resp.usage.output_tokens / 1_000_000 * pout)
        cost_krw = round(cost_usd * usd_to_krw, 1)

        # JSON 파싱 (마크다운 코드블록 제거)
        import json as _json
        cleaned = _re.sub(r"```json?\s*|\s*```", "", raw).strip()
        suggested = _json.loads(cleaned)

        results = []
        for cat in sorted(set(list(cat_products.keys()) + list(suggested.keys()))):
            cur = existing.get(cat, "")
            sug = suggested.get(cat, "")
            results.append({
                "keyword": cat,
                "current": cur,
                "suggested": sug,
                "changed": sug != cur and sug != "",
            })

        return {"cost_krw": cost_krw, "results": results}

    except Exception as e:
        return {"error": f"LLM 호출 실패: {str(e)}"}


@app.post("/admin/synonyms/apply")
async def admin_synonyms_apply(request: Request):
    """동의어 개별 적용 (UPSERT)."""
    ensure_synonyms_table()
    body = await request.json()
    keyword = body.get("keyword", "").strip()
    synonyms = body.get("synonyms", "").strip()
    if not keyword or not synonyms:
        return {"error": "keyword와 synonyms가 필요합니다."}
    con = db()
    con.execute(
        "INSERT INTO synonyms (keyword, synonyms, updated_at) VALUES (?, ?, datetime('now','localtime')) "
        "ON CONFLICT(keyword) DO UPDATE SET synonyms=excluded.synonyms, updated_at=excluded.updated_at",
        (keyword, synonyms),
    )
    con.commit()
    con.close()
    return {"ok": True, "keyword": keyword}


@app.post("/admin/synonyms/apply-all")
async def admin_synonyms_apply_all(request: Request):
    """동의어 일괄 적용."""
    ensure_synonyms_table()
    body = await request.json()
    items = body.get("items", [])
    con = db()
    cnt = 0
    for item in items:
        kw = item.get("keyword", "").strip()
        syn = item.get("synonyms", "").strip()
        if kw and syn:
            con.execute(
                "INSERT INTO synonyms (keyword, synonyms, updated_at) VALUES (?, ?, datetime('now','localtime')) "
                "ON CONFLICT(keyword) DO UPDATE SET synonyms=excluded.synonyms, updated_at=excluded.updated_at",
                (kw, syn),
            )
            cnt += 1
    con.commit()
    con.close()
    return {"ok": True, "count": cnt}


@app.post("/admin/synonyms/save")
async def admin_synonyms_save(request: Request):
    """동의어 수동 저장."""
    return await admin_synonyms_apply(request)


@app.post("/admin/synonyms/delete")
async def admin_synonyms_delete(request: Request):
    """동의어 삭제."""
    ensure_synonyms_table()
    body = await request.json()
    keyword = body.get("keyword", "").strip()
    if not keyword:
        return {"error": "keyword가 필요합니다."}
    con = db()
    con.execute("DELETE FROM synonyms WHERE keyword=?", (keyword,))
    con.commit()
    con.close()
    return {"ok": True, "keyword": keyword}


# ── Batch Q&A 추출 (Phase 3) ─────────────────────────────────────
import ingest_kakao as _ingest

def _parse_chat_csv(text: str):
    """카카오/채널톡 CSV를 자동 감지 → [(thread_id, speaker_type, content), ...] 반환.
       speaker_type: 'customer' | 'agent' (봇 제외)"""
    lines = []
    reader = csv.reader(io.StringIO(text))
    header = next(reader)
    header_lower = [h.strip().lower().replace("\ufeff", "") for h in header]

    if "채팅id" in header_lower or "채팅ID" in [h.strip() for h in header]:
        # 카카오 형식: 채팅ID,고객명,순서,구분,시각,내용,...
        id_idx = next(i for i, h in enumerate(header_lower) if "채팅" in h and "id" in h)
        type_idx = next(i for i, h in enumerate(header_lower) if h == "구분")
        content_idx = next(i for i, h in enumerate(header_lower) if h == "내용")
        for row in reader:
            if len(row) <= max(id_idx, type_idx, content_idx):
                continue
            role = row[type_idx].strip()
            if role == "고객":
                stype = "customer"
            elif role == "상담원":
                stype = "agent"
            else:
                continue
            content = _ingest.mask(row[content_idx].strip())
            if content:
                lines.append((row[id_idx].strip(), stype, content))
    else:
        # 채널톡 형식: 고객명,발신자,발신유형,일시(KST),내용,...,chatId
        type_idx = next(i for i, h in enumerate(header_lower) if "발신유형" in h or "유형" in h)
        content_idx = next(i for i, h in enumerate(header_lower) if h == "내용")
        chat_idx = next((i for i, h in enumerate(header_lower) if "chatid" in h.replace(" ", "")), -1)
        name_idx = 0  # 고객명
        for row in reader:
            if len(row) <= max(type_idx, content_idx):
                continue
            role = row[type_idx].strip()
            if role == "고객":
                stype = "customer"
            elif role == "상담원":
                stype = "agent"
            else:
                continue  # 봇 제외
            tid = row[chat_idx].strip() if chat_idx >= 0 and len(row) > chat_idx else row[name_idx].strip()
            content = _ingest.mask(row[content_idx].strip())
            if content:
                lines.append((tid, stype, content))
    return lines


def _build_thread_chunks(lines, max_chars=6000):
    """대화를 스레드 단위로 묶어 청크 구성."""
    from collections import OrderedDict
    threads = OrderedDict()
    for tid, stype, content in lines:
        threads.setdefault(tid, []).append((stype, content))

    chunks = []
    current = []
    current_len = 0
    for tid, msgs in threads.items():
        # 고객-상담원 쌍이 있는 스레드만
        has_customer = any(s == "customer" for s, _ in msgs)
        has_agent = any(s == "agent" for s, _ in msgs)
        if not (has_customer and has_agent):
            continue
        thread_text = f"--- 상담 {tid} ---\n"
        for stype, content in msgs:
            label = "고객" if stype == "customer" else "상담원"
            thread_text += f"{label}: {content}\n"
        if current_len + len(thread_text) > max_chars and current:
            chunks.append("\n".join(current))
            current = []
            current_len = 0
        current.append(thread_text)
        current_len += len(thread_text)
    if current:
        chunks.append("\n".join(current))
    return chunks


# ── 크롤링 상태 JSON API ─────────────────────────────────────────
@app.get("/admin/crawl-status")
async def admin_crawl_status():
    """크롤링 진행 상태 + 다음 실행 unix timestamp를 JSON으로 반환."""
    return {
        "in_progress": _CRAWL_IN_PROGRESS,
        "next_crawl_unix": _get_next_crawl_unix(),
        "last_result": get_setting("auto_crawl_last_result", ""),
        "auto_crawl_enabled": get_setting("auto_crawl_enabled") == "1",
    }


# ── 크롤링 로그 전용 페이지 ────────────────────────────────────────
@app.get("/admin/crawl-logs", response_class=HTMLResponse)
async def admin_crawl_logs(page: int = Query(1), status_filter: str = Query(""), trigger_filter: str = Query("")):
    per_page = 50
    # 허용값 검증
    if status_filter not in ("success", "fail", ""):
        status_filter = ""
    if trigger_filter not in ("manual", "auto", ""):
        trigger_filter = ""
    con = db()
    try:
        where_parts, params = [], []
        if status_filter:
            where_parts.append("status = ?")
            params.append(status_filter)
        if trigger_filter:
            where_parts.append("`trigger` = ?")
            params.append(trigger_filter)
        where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
        total = con.execute(f"SELECT COUNT(*) FROM crawl_logs {where_sql}", params).fetchone()[0]
        rows = con.execute(
            f"SELECT run_at, `trigger`, faq_cnt, embed_cnt, rag_cnt, elapsed_sec, status, error_msg "
            f"FROM crawl_logs {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [per_page, (page - 1) * per_page]
        ).fetchall()
    except Exception:
        total = 0
        rows = []
    con.close()

    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))

    def _row_html(row):
        rat, trg, fc, ec, rc, el, st, em = row
        trg_badge = (
            '<span style="background:#3498db;color:#fff;padding:1px 6px;border-radius:3px;font-size:11px">수동</span>'
            if trg == "manual" else
            '<span style="background:#95a5a6;color:#fff;padding:1px 6px;border-radius:3px;font-size:11px">자동</span>'
        )
        st_html = (
            '<span style="color:#27ae60;font-weight:bold">완료</span>'
            if st == "success" else
            '<span style="color:#c0392b;font-weight:bold" title="' + _html.escape(str(em or "")) + '">실패</span>'
        )
        return (
            f'<tr>'
            f'<td style="padding:6px 10px">{(rat or "")[:16]}</td>'
            f'<td style="padding:6px 10px">{trg_badge}</td>'
            f'<td style="padding:6px 10px;text-align:right">{fc if fc is not None else "-"}</td>'
            f'<td style="padding:6px 10px;text-align:right">{ec if ec is not None else "-"}</td>'
            f'<td style="padding:6px 10px;text-align:right">{rc if rc is not None else "-"}</td>'
            f'<td style="padding:6px 10px;text-align:right">{f"{el:.1f}초" if el else "-"}</td>'
            f'<td style="padding:6px 10px">{st_html}</td>'
            f'</tr>'
        )

    rows_html = "".join(_row_html(r) for r in rows) or \
        '<tr><td colspan="7" style="padding:12px;color:#888;text-align:center">크롤링 이력이 없습니다.</td></tr>'

    filter_qs = ""
    if status_filter:
        filter_qs += f"&status_filter={status_filter}"
    if trigger_filter:
        filter_qs += f"&trigger_filter={trigger_filter}"
    nav_parts = []
    if page > 1:
        nav_parts.append(f'<a href="/admin/crawl-logs?page={page-1}{filter_qs}">&laquo; 이전</a>')
    for p in range(1, total_pages + 1):
        if abs(p - page) <= 2 or p == 1 or p == total_pages:
            if p == page:
                nav_parts.append(f'<b style="padding:4px 8px;background:#1f3a5f;color:#fff;border-radius:4px">{p}</b>')
            else:
                nav_parts.append(f'<a href="/admin/crawl-logs?page={p}{filter_qs}" style="padding:4px 8px">{p}</a>')
        elif nav_parts and nav_parts[-1] != "...":
            nav_parts.append("...")
    if page < total_pages:
        nav_parts.append(f'<a href="/admin/crawl-logs?page={page+1}{filter_qs}">다음 &raquo;</a>')
    nav_html = f'<div style="text-align:center;margin:16px 0;font-size:13px">{" ".join(nav_parts)}</div>' if total_pages > 1 else ""

    # 필터 폼 HTML
    def _sel(val, cur): return ' selected' if val == cur else ''
    filter_form = (
        f'<form method="get" style="display:inline-flex;gap:8px;margin-bottom:12px;align-items:center">'
        f'<select name="status_filter" style="padding:5px 8px;border:1px solid #bbb;border-radius:5px;font-size:13px">'
        f'<option value=""{_sel("", status_filter)}>상태: 전체</option>'
        f'<option value="success"{_sel("success", status_filter)}>완료</option>'
        f'<option value="fail"{_sel("fail", status_filter)}>실패</option>'
        f'</select>'
        f'<select name="trigger_filter" style="padding:5px 8px;border:1px solid #bbb;border-radius:5px;font-size:13px">'
        f'<option value=""{_sel("", trigger_filter)}>방식: 전체</option>'
        f'<option value="manual"{_sel("manual", trigger_filter)}>수동</option>'
        f'<option value="auto"{_sel("auto", trigger_filter)}>자동</option>'
        f'</select>'
        f'<button type="submit" style="padding:5px 14px;background:#1f3a5f;color:#fff;border:none;border-radius:5px;cursor:pointer;font-size:13px">필터</button>'
        + (f'<a href="/admin/crawl-logs" style="padding:5px 10px;color:#666;font-size:13px;text-decoration:none">초기화</a>' if (status_filter or trigger_filter) else '')
        + '</form>'
    )

    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>크롤링 로그 — 로마드(LOMAD)</title>
<style>
 body{{font-family:sans-serif;max-width:900px;margin:24px auto;padding:0 16px;color:#222}}
 h2{{color:#1f3a5f}} a{{color:#2456a6;text-decoration:none}}
 table{{border-collapse:collapse;width:100%;margin:8px 0;font-size:13px}}
 th,td{{border:1px solid #dde3e9;text-align:left;vertical-align:middle}}
 th{{background:#1f3a5f;color:#fff;padding:8px 10px}} tr:nth-child(even) td{{background:#f7f9fb}}
</style></head><body>
<h2>크롤링 실행 로그</h2>
{_admin_nav('settings')}
<p style="font-size:12px;color:#888">전체 {total}건 · 페이지 {page}/{total_pages}
 &nbsp; <a href="/admin/settings?tab=crawl">&larr; 챗봇 설정으로</a></p>
{filter_form}
{nav_html}
<table>
<tr>
 <th>실행 시각</th><th>방식</th><th style="text-align:right">FAQ</th>
 <th style="text-align:right">임베딩</th><th style="text-align:right">RAG</th>
 <th style="text-align:right">소요</th><th>상태</th>
</tr>
{rows_html}
</table>
{nav_html}
{toast_html()}</body></html>"""


# ── 관리자 채팅 테스트 페이지 ──────────────────────────────────────
@app.get("/admin/chat-test", response_class=HTMLResponse)
async def admin_chat_test():
    current_mode = get_setting("retrieval_mode", "rag")
    rag_sel = "selected" if current_mode == "rag" else ""
    full_sel = "selected" if current_mode == "full" else ""
    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>채팅 테스트 — 로마드(LOMAD)</title>
<style>
 body{{font-family:sans-serif;max-width:800px;margin:24px auto;padding:0 16px;color:#222}}
 h2,h3{{color:#1f3a5f}} a{{color:#2456a6;text-decoration:none}}
 .chat-wrap{{background:#b2c7da;border-radius:12px;padding:16px;max-width:520px;margin:0 auto}}
 #log{{background:#b2c7da;padding:4px;min-height:420px;max-height:560px;overflow-y:auto}}
 .u,.b{{max-width:75%;padding:10px 14px;border-radius:14px;margin:6px 0;white-space:pre-wrap;line-height:1.6;word-break:break-word}}
 .u{{background:#fee500;margin-left:auto;width:fit-content}}
 .b{{background:#fff;width:fit-content;box-shadow:0 1px 2px rgba(0,0,0,0.08)}}
 .typing{{background:#fff;width:fit-content;padding:12px 18px;border-radius:14px;box-shadow:0 1px 2px rgba(0,0,0,0.08)}}
 .typing span{{display:inline-block;width:8px;height:8px;background:#999;border-radius:50%;
   animation:bounce .6s infinite alternate;margin:0 2px}}
 .typing span:nth-child(2){{animation-delay:.2s}}
 .typing span:nth-child(3){{animation-delay:.4s}}
 @keyframes bounce{{0%{{opacity:.3;transform:translateY(0)}}100%{{opacity:1;transform:translateY(-5px)}}}}
 .chat-input-row{{display:flex;gap:6px;margin-top:10px}}
 .chat-input-row input{{flex:1;padding:10px;border-radius:8px;border:1px solid #999;font-size:14px}}
 .chat-input-row button{{padding:10px 16px;border:none;border-radius:8px;background:#391b1b;color:#fff;cursor:pointer}}
 .chat-toolbar{{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px}}
 .chat-toolbar select{{padding:5px 8px;border-radius:6px;border:1px solid #999;font-size:12px;background:#fff}}
 .newbtn{{background:#1f3a5f;color:#fff;border:none;border-radius:6px;font-size:12px;padding:6px 12px;cursor:pointer}}
 .meta{{font-size:10px;color:#999;margin:-4px 0 6px 0}}
</style></head><body>
<h2>채팅 테스트</h2>
{_admin_nav('chat')}
<div class="chat-wrap">
 <div class="chat-toolbar">
  <span id="chatNameLabel" style="font-size:13px;color:#444">로마드 야간 상담 시뮬레이션</span>
  <div style="display:flex;gap:6px;align-items:center">
   <select id="modeSelect">
    <option value="rag" {rag_sel}>RAG</option>
    <option value="full" {full_sel}>FULL</option>
   </select>
   <button class="newbtn" onclick="newChat()">+ 새 상담</button>
  </div>
 </div>
 <div id="log"></div>
 <form class="chat-input-row" onsubmit="send(event)">
  <input id="msg" placeholder="질문을 입력하세요" autofocus>
  <button type="submit">전송</button>
 </form>
</div>
<p style="font-size:12px;color:#888;text-align:center;margin-top:10px">이 탭에서는 대화가 유지됩니다. 다른 고객으로 테스트하려면 "새 상담"을 누르세요.</p>
<script>
const log=document.getElementById('log');
const urlId=new URLSearchParams(location.search).get('id');
let userId=urlId||sessionStorage.getItem('chatUserId');
if(!userId){{userId='admin-'+Date.now()+'-'+Math.random().toString(36).slice(2,7);}}
sessionStorage.setItem('chatUserId',userId);
function linkify(text){{
 var escaped=text.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
 return escaped.replace(/(https?:\/\/[^\s<\)\]]+)/g,'<a href="$1" target="_blank" style="color:#2456a6">$1</a>');}}
function bubble(cls,text){{log.insertAdjacentHTML('beforeend','<div class="'+cls+'"></div>');
 if(cls==='b'){{log.lastChild.innerHTML=linkify(text);}}
 else{{log.lastChild.textContent=text;}}
 log.lastChild.scrollIntoView();}}
function updateNameLabel(name){{
 var el=document.getElementById('chatNameLabel');
 if(!el)return;
 el.textContent=name?'상담: '+name:'로마드 야간 상담 시뮬레이션';
 el.style.color=name?'#1f3a5f':'#444';
 el.style.fontWeight=name?'bold':'normal';}}
async function loadHistory(){{
 try{{
  const r=await fetch('/history?id='+encodeURIComponent(userId));
  const rows=await r.json();
  log.innerHTML='';
  rows.forEach(m=>bubble(m.role==='user'?'u':'b',m.content));
 }}catch(e){{log.innerHTML='';}}
 var cachedName=sessionStorage.getItem('chatName:'+userId)||'';
 updateNameLabel(cachedName);
 try{{
  const nr=await fetch('/api/chat-name?id='+encodeURIComponent(userId));
  const nd=await nr.json();
  if(nd.name){{sessionStorage.setItem('chatName:'+userId,nd.name);}}
  updateNameLabel(nd.name||cachedName);
 }}catch(e){{}}}}
function newChat(){{
 var name=prompt('상담방 이름을 입력하세요 (빈칸이면 자동 생성)');
 if(name===null)return;
 userId='admin-'+Date.now()+'-'+Math.random().toString(36).slice(2,7);
 sessionStorage.setItem('chatUserId',userId);log.innerHTML='';
 if(name.trim()){{sessionStorage.setItem('chatName:'+userId,name.trim());}}
 updateNameLabel(name.trim());
 if(name.trim()){{fetch('/api/chat-name',{{method:'POST',headers:{{'Content-Type':'application/json'}},
  body:JSON.stringify({{user_id:userId,name:name.trim()}})}});}}}}
function showTyping(){{
 log.insertAdjacentHTML('beforeend','<div class="typing" id="typingDots"><span></span><span></span><span></span></div>');
 document.getElementById('typingDots').scrollIntoView();}}
function hideTyping(){{var el=document.getElementById('typingDots');if(el)el.remove();}}
async function send(e){{e.preventDefault();
 const t=document.getElementById('msg').value.trim();if(!t)return;
 document.getElementById('msg').value='';
 document.getElementById('msg').disabled=true;
 bubble('u',t);showTyping();
 try{{
  const r=await fetch('/skill',{{method:'POST',headers:{{'Content-Type':'application/json'}},
    body:JSON.stringify({{userRequest:{{utterance:t,user:{{id:userId}}}},_extra:{{retrieval_mode:document.getElementById('modeSelect').value}}}})}});
  const d=await r.json();
  hideTyping();
  bubble('b',d.template.outputs[0].simpleText.text);
  if(d._meta){{var m=d._meta;var info='route='+m.route;if(m.retrieval_mode)info+=' · mode='+m.retrieval_mode;
   if(m.history_turns){{var ht='기억 '+m.history_turns+'턴';if(m.history_preview)ht+=' "'+m.history_preview+'"';info+=' · '+ht;}}
   if(m.search_ms)info+=' · 검색 '+m.search_ms+'ms';
   if(m.search_score)info+=' · score='+m.search_score.toFixed(2);
   if(m.llm_ms)info+=' · LLM '+m.llm_ms+'ms';
   info+=' · 총 '+m.total_ms+'ms';
   if(m.cost_usd!==undefined){{var rate=m.usd_to_krw||1430;var krw=Math.round(m.cost_usd*rate);info+=' · ₩'+krw+' ($'+m.cost_usd.toFixed(4)+')';}}
   if(m.cost_daily_krw!==undefined){{var dkrw=Math.round(m.cost_daily_krw);if(m.cost_limit_krw&&m.cost_limit_krw>0){{var lkrw=m.cost_limit_krw;var pct=Math.round(dkrw/lkrw*100);var color=pct>=100?'#e74c3c':pct>=80?'#e67e22':'#27ae60';var label=pct>=100?'한도초과 ':'';var remain='';if(pct>=100&&m.cost_remaining_min){{var rm=m.cost_remaining_min;remain=rm>=60?' 해제 '+(rm/60|0)+'시간'+(rm%60?rm%60+'분':'')+'후':' 해제 '+rm+'분후';}}info+=' · <span style="color:'+color+'">'+label+'누적 ₩'+dkrw.toLocaleString()+'/₩'+lkrw.toLocaleString()+' ('+pct+'%)'+remain+'</span>';}}else{{info+=' · 누적 ₩'+dkrw.toLocaleString();}}}}
   log.insertAdjacentHTML('beforeend','<div class="meta">'+info+'</div>');}}
 }}catch(err){{hideTyping();bubble('b','응답을 받지 못했습니다. 잠시 후 다시 시도해 주세요.');}}
 document.getElementById('msg').disabled=false;
 document.getElementById('msg').focus();}}
loadHistory();
</script>
{toast_html()}</body></html>"""


@app.get("/admin/batch-extract", response_class=HTMLResponse)
async def admin_batch_extract():
    con = db()
    pending_cnt = 0
    try:
        pending_cnt = con.execute("SELECT COUNT(*) FROM faq WHERE status='pending'").fetchone()[0]
    except sqlite3.OperationalError:
        pass
    batch_status = get_setting("_batch_status", "대기")
    batch_result = get_setting("_batch_result", "")
    con.close()

    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>Q&A 추출 — 로마드(LOMAD)</title>
<style>
 body{{font-family:sans-serif;max-width:800px;margin:24px auto;padding:0 16px;color:#222}}
 h2,h3{{color:#1f3a5f}} a{{color:#2456a6;text-decoration:none}}
 .btn{{background:#1f3a5f;color:#fff;border:none;border-radius:6px;padding:10px 20px;cursor:pointer;font-size:14px;margin-right:8px}}
 .btn:disabled{{background:#999}}
 .info{{font-size:12px;color:#888;margin:4px 0}}
 .card{{background:#f4f6f8;border-radius:8px;padding:14px 18px;margin:12px 0}}
</style></head><body>
<h2>상담 원본 → Q&A 추출</h2>
<p>카카오톡/채널톡 상담 CSV를 업로드하면 AI가 반복 Q&A를 추출합니다.</p>
<p class="info">봇 발화는 자동 제외, 전화번호·주민번호는 마스킹 처리됩니다.</p>

<h3>1. CSV 업로드 + 추출</h3>
<form method="post" action="/admin/batch-extract/upload" enctype="multipart/form-data"
 onsubmit="this.querySelector('button').textContent='처리 중...';this.querySelector('button').disabled=true">
 <input type="file" name="file" accept=".csv" required style="margin-right:8px">
 <button class="btn">업로드 + Q&A 추출</button>
</form>
<p class="info">지원 형식: 카카오 CSV (채팅ID,고객명,순서,구분,시각,내용,...) / 채널톡 CSV (고객명,발신자,발신유형,...,chatId)</p>

<div class="card">
 <p>상태: <b>{batch_status}</b></p>
 <p>{batch_result}</p>
 <p>승인 대기: <b>{pending_cnt}건</b>
 {f' — <a href="/admin/batch-extract/pending">검토하기</a>' if pending_cnt > 0 else ''}</p>
 {'<div style="margin-top:10px;display:flex;gap:8px">'
  '<form method="post" action="/admin/batch-extract/approve-all"'
  ' onsubmit="return confirm(' + repr(f"대기 중인 {pending_cnt}건을 전부 FAQ로 등록할까요?") + ')">'
  '<button class="btn" style="background:#27ae60">전체 FAQ 등록 (' + str(pending_cnt) + '건)</button>'
  '</form>'
  '<form method="post" action="/admin/batch-extract/reject-all"'
  ' onsubmit="return confirm(' + repr(f"대기 중인 {pending_cnt}건을 전부 삭제할까요?") + ')">'
  '<button class="btn" style="background:#c0392b">전체 삭제</button>'
  '</form></div>' if pending_cnt > 0 else ''}
</div>

<p style="margin-top:24px"><a href="/admin">&larr; 대시보드</a></p>
{toast_html()}</body></html>"""


@app.post("/admin/batch-extract/upload")
async def admin_batch_extract_upload(file: UploadFile = File(...)):
    """CSV 업로드 → 파싱 → Q&A 추출 → 중복 필터 → pending 등록."""
    from starlette.concurrency import run_in_threadpool
    content = await file.read()
    text = content.decode("utf-8-sig")

    def process():
        t0 = time.time()
        # 1. CSV 파싱
        lines = _parse_chat_csv(text)
        set_setting("_batch_status", f"파싱 완료: {len(lines)}줄")

        if not lines:
            set_setting("_batch_status", "실패: 대화 데이터를 파싱할 수 없습니다")
            set_setting("_batch_result", "CSV 형식을 확인해 주세요")
            return

        # 2. 스레드 청크 구성
        chunks = _build_thread_chunks(lines)
        set_setting("_batch_status", f"청크 {len(chunks)}개 구성, Q&A 추출 중...")

        # 3. Q&A 추출 (동기 호출 — Batch API 대신 순차 호출로 즉시 결과)
        extract_prompt = (
            "아래 고객-상담원 상담 대화에서, 다른 고객에게도 반복 적용할 수 있는 표준 Q&A 쌍을 추출하세요.\n"
            "- 고객 질문과 상담원 답변을 1:1로 매칭\n"
            "- 개인정보, 특정 주문번호 등은 일반화\n"
            "- 봇 인사말, 단순 확인('네','감사합니다') 등은 제외\n"
            "- JSON 배열로만 출력: [{\"question\":\"...\",\"answer\":\"...\"},...]"
        )
        all_qas = []
        client = get_client()
        active_model = get_active_model()

        for i, chunk in enumerate(chunks):
            try:
                resp = client.messages.create(
                    model=active_model, max_tokens=2000,
                    messages=[{"role": "user", "content": f"{extract_prompt}\n\n{chunk}"}],
                )
                raw = resp.content[0].text.strip()
                m = re.search(r'\[.*\]', raw, re.DOTALL)
                if m:
                    qas = json.loads(m.group())
                    all_qas.extend(qas)
                save_usage("batch-extract", active_model,
                    resp.usage.input_tokens, resp.usage.output_tokens,
                    getattr(resp.usage, "cache_creation_input_tokens", 0),
                    getattr(resp.usage, "cache_read_input_tokens", 0),
                    retrieval_mode="batch")
            except Exception as e:
                print(f"[Batch/{i}] 오류: {e}")

        set_setting("_batch_status", f"추출 완료: {len(all_qas)}건, 중복 필터 중...")

        # 4. 중복 필터 (기존 approved FAQ와 유사도 비교)
        if not all_qas:
            set_setting("_batch_status", "완료: 추출된 Q&A 없음")
            set_setting("_batch_result", f"{len(chunks)}개 청크 처리, Q&A 0건")
            return

        embed_model = get_embed_model()
        new_qs = [qa.get("question", "") for qa in all_qas]
        new_vecs = embed_model.encode(
            [f"passage: {q}" for q in new_qs], normalize_embeddings=True, batch_size=32
        )

        # ── 4a. approved 인덱스 로드 (기존) ──
        reload_index()

        # ── 4b. pending FAQ 임베딩 로드 ──
        con = db()
        pending_rows = con.execute(
            "SELECT id, embedding FROM faq "
            "WHERE status='pending' AND embedding IS NOT NULL"
        ).fetchall()
        con.close()

        pending_matrix = None
        if pending_rows:
            pending_matrix = np.vstack([
                np.frombuffer(r[1], dtype=np.float32) for r in pending_rows
            ])

        # ── 4c. 중복 체크 + pending 등록 ──
        DUP_THRESHOLD = 0.9

        dup_approved = 0    # approved와 중복
        dup_pending = 0     # 기존 pending과 중복
        dup_batch = 0       # 같은 배치 내 중복
        pending_added = 0
        skipped = 0         # q/a 비어서 건너뜀

        # 배치 내 중복 체크용 — 이미 추가한 벡터를 누적
        batch_vecs = []     # list of numpy vectors

        con = db()

        for qa, vec in zip(all_qas, new_vecs):
            q = qa.get("question", "").strip()
            a = qa.get("answer", "").strip()
            if not q or not a:
                skipped += 1
                continue

            dup_source = None  # 중복이면 어떤 경로인지

            # 체크1: approved INDEX
            if INDEX["matrix"] is not None and len(INDEX["ids"]) > 0:
                scores = INDEX["matrix"] @ vec
                if float(scores.max()) >= DUP_THRESHOLD:
                    dup_source = "approved"

            # 체크2: 기존 pending (체크1 통과 시에만)
            if dup_source is None and pending_matrix is not None:
                scores = pending_matrix @ vec
                if float(scores.max()) >= DUP_THRESHOLD:
                    dup_source = "pending"

            # 체크3: 같은 배치 내 (체크1,2 통과 시에만)
            if dup_source is None and batch_vecs:
                batch_matrix = np.vstack(batch_vecs)
                scores = batch_matrix @ vec
                if float(scores.max()) >= DUP_THRESHOLD:
                    dup_source = "batch"

            if dup_source is not None:
                if dup_source == "approved":
                    dup_approved += 1
                elif dup_source == "pending":
                    dup_pending += 1
                else:
                    dup_batch += 1
                continue

            # 통과 → pending 등록 + 배치 벡터 누적
            emb_bytes = vec.astype(np.float32).tobytes()
            con.execute(
                "INSERT INTO faq (question, answer, active, source, status, embedding) "
                "VALUES (?, ?, 1, 'extracted', 'pending', ?)",
                (q, a, emb_bytes),
            )
            batch_vecs.append(vec.reshape(1, -1))  # (1, 1024) shape
            pending_added += 1

        con.commit()
        con.close()

        # ── 결과 메시지 ──
        elapsed = time.time() - t0
        duplicates_total = dup_approved + dup_pending + dup_batch
        result_msg = (
            f"청크 {len(chunks)}개 → Q&A {len(all_qas)}건 추출\n"
            f"중복 폐기: {duplicates_total}건 (유사도 >= 0.9)\n"
            f"  - 기존 FAQ: {dup_approved}건\n"
            f"  - 기존 대기: {dup_pending}건\n"
            f"  - 배치 내: {dup_batch}건\n"
            f"pending 등록: {pending_added}건\n"
            + (f"건너뜀(빈 값): {skipped}건\n" if skipped else "")
            + f"소요: {elapsed:.1f}초"
        )
        set_setting("_batch_status", "완료")
        set_setting("_batch_result", result_msg)
        print(f"[Batch 추출] {result_msg}")

    await run_in_threadpool(process)
    return redirect_with_msg("/admin/batch-extract", "업로드 및 추출 완료")


@app.get("/admin/batch-extract/pending", response_class=HTMLResponse)
async def admin_batch_pending(page: int = Query(1), search: str = Query("")):
    con = db()
    try:
        all_rows = con.execute(
            "SELECT id, question, answer FROM faq WHERE status='pending' ORDER BY id DESC"
        ).fetchall()
    except sqlite3.OperationalError:
        all_rows = []
    con.close()
    if search.strip():
        _s = search.strip().lower()
        all_rows = [r for r in all_rows if _s in str(r[1]).lower() or _s in str(r[2]).lower()]

    rows, nav = paginate(all_rows, page, base_url=f"/admin/batch-extract/pending?search={quote_plus(search)}")

    def esc(x):
        return _html.escape(str(x if x is not None else ""))

    def _pending_tr(fid, q, a):
        return (
            f"<tr><td><input type='checkbox' name='faq_ids' value='{fid}' class='pending-chk'></td>"
            f"<td>{fid}</td><td>{esc(q)}</td><td data-full=\"{esc(a)}\">{esc(a[:100])}{'…' if len(str(a))>100 else ''}</td>"
            f"<td style='white-space:nowrap'>"
            f"<form method='post' action='/admin/batch-extract/approve' style='margin:0;display:inline'>"
            f"<input type='hidden' name='faq_id' value='{fid}'>"
            f"<button style='background:#27ae60;color:#fff;border:none;border-radius:5px;padding:5px 10px;cursor:pointer'>승인</button></form> "
            f"<button style='background:#2980b9;color:#fff;border:none;border-radius:5px;padding:5px 10px;cursor:pointer;margin:0 2px'"
            f" onclick='openPendingEdit({fid},this)'>수정후승인</button>"
            f"<form method='post' action='/admin/batch-extract/reject' style='margin:0;display:inline'"
            " onsubmit=\"return confirm('삭제할까요?')\">"
            f"<input type='hidden' name='faq_id' value='{fid}'>"
            f"<button style='background:#c0392b;color:#fff;border:none;border-radius:5px;padding:5px 10px;cursor:pointer'>삭제</button></form>"
            f"</td></tr>"
        )

    trs = "".join(_pending_tr(fid, q, a) for fid, q, a in rows) or \
        "<tr><td colspan=5 style='color:#888'>승인 대기 항목이 없습니다.</td></tr>"

    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>Q&A 승인 대기 — 로마드</title>
<style>
 body{{font-family:sans-serif;max-width:900px;margin:24px auto;padding:0 16px;color:#222}}
 h2{{color:#1f3a5f}} a{{color:#2456a6;text-decoration:none}}
 table{{border-collapse:collapse;width:100%;margin:8px 0;font-size:13px}}
 th,td{{border:1px solid #dde3e9;padding:7px 9px;text-align:left;vertical-align:top}}
 th{{background:#1f3a5f;color:#fff}}
 .field{{margin:8px 0}} label{{font-size:13px;font-weight:bold}}
 input[type=text],textarea{{width:100%;padding:8px;border:1px solid #bbb;border-radius:6px;font-size:13px;box-sizing:border-box}}
</style></head><body>
<h2>Q&A 승인 대기 ({len(all_rows)}건)</h2>
<p>추출된 Q&A를 검토하고 승인/수정/삭제하세요. <b>승인한 항목만</b> 챗봇 응답에 사용됩니다.</p>
{_search_form("/admin/batch-extract/pending", search, "질문 또는 답변 검색")}
<div style="display:flex;gap:8px;margin:12px 0;flex-wrap:wrap">
 <form method="post" action="/admin/batch-extract/approve-all"
  onsubmit="return confirm('전체 {len(all_rows)}건을 일괄 승인할까요?')">
  <button style="background:#27ae60;color:#fff;border:none;border-radius:6px;padding:8px 16px;cursor:pointer;font-size:13px">전체 승인 ({len(all_rows)}건)</button>
 </form>
 <form method="post" action="/admin/batch-extract/reject-all"
  onsubmit="return confirm('전체 {len(all_rows)}건을 일괄 삭제할까요?')">
  <button style="background:#c0392b;color:#fff;border:none;border-radius:6px;padding:8px 16px;cursor:pointer;font-size:13px">전체 삭제</button>
 </form>
 <form id="pendingApproveSelForm" method="post" action="/admin/batch-extract/approve-selected" style="display:none"></form>
 <button id="btnPendingApproveSel" style="display:none;background:#2ecc71;color:#fff;border:none;border-radius:6px;padding:8px 16px;cursor:pointer;font-size:13px"
  onclick="if(confirm('선택한 항목을 승인할까요?'))submitPendingForm('pendingApproveSelForm')">선택 승인 (<span id="pendingSelCnt">0</span>건)</button>
 <form id="pendingRejectSelForm" method="post" action="/admin/batch-extract/reject-selected" style="display:none"></form>
 <button id="btnPendingRejectSel" style="display:none;background:#e74c3c;color:#fff;border:none;border-radius:6px;padding:8px 16px;cursor:pointer;font-size:13px"
  onclick="if(confirm('선택한 항목을 삭제할까요?'))submitPendingForm('pendingRejectSelForm')">선택 삭제 (<span id="pendingSelCnt2">0</span>건)</button>
</div>
{nav}
<table><tr><th><input type="checkbox" id="pendingAll"></th><th>#</th><th>질문</th><th>답변</th><th></th></tr>
{trs}</table>
{nav}
<div id="editModal" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.4);z-index:99">
<div style="background:#fff;max-width:560px;margin:80px auto;padding:24px;border-radius:10px">
<h3 style="margin-top:0">수정 후 승인</h3>
<form method="post" action="/admin/batch-extract/edit-approve">
 <input type="hidden" id="pe_id" name="faq_id">
 <div class="field"><label>질문</label><input type="text" id="pe_q" name="question" required></div>
 <div class="field"><label>답변</label><textarea id="pe_a" name="answer" rows="4" required></textarea></div>
 <button style="background:#27ae60;color:#fff;border:none;border-radius:6px;padding:10px 18px;cursor:pointer">수정 + 승인</button>
 <button type="button" onclick="document.getElementById('editModal').style.display='none'" style="margin-left:8px;padding:10px 18px;border:1px solid #bbb;border-radius:6px;background:#fff;cursor:pointer">취소</button>
</form></div></div>
<script>
function openPendingEdit(id,btn){{
 var tr=btn.closest('tr'),tds=tr.querySelectorAll('td');
 document.getElementById('pe_id').value=id;
 document.getElementById('pe_q').value=tds[2].textContent;
 document.getElementById('pe_a').value=tds[3].getAttribute('data-full')||tds[3].textContent;
 document.getElementById('editModal').style.display='block';
}}
function submitPendingForm(formId){{
 var form=document.getElementById(formId);
 form.querySelectorAll('input[name=faq_ids]').forEach(function(e){{e.remove();}});
 document.querySelectorAll('.pending-chk:checked').forEach(function(c){{
  var inp=document.createElement('input');inp.type='hidden';inp.name='faq_ids';inp.value=c.value;
  form.appendChild(inp);
 }});
 form.submit();
}}
(function(){{
 var all=document.getElementById('pendingAll');
 var chks=document.querySelectorAll('.pending-chk');
 function upd(){{
  var cnt=document.querySelectorAll('.pending-chk:checked').length;
  document.getElementById('pendingSelCnt').textContent=cnt;
  document.getElementById('pendingSelCnt2').textContent=cnt;
  document.getElementById('btnPendingApproveSel').style.display=cnt>0?'inline-block':'none';
  document.getElementById('btnPendingRejectSel').style.display=cnt>0?'inline-block':'none';
 }}
 all.addEventListener('change',function(){{chks.forEach(function(c){{c.checked=all.checked;}});upd();}});
 chks.forEach(function(c){{c.addEventListener('change',upd);}});
}})();
</script>
<p style="margin-top:24px"><a href="/admin/batch-extract">&larr; Q&A 추출</a> &nbsp;·&nbsp; <a href="/admin">&larr; 대시보드</a></p>
{toast_html()}</body></html>"""


@app.post("/admin/batch-extract/approve")
async def admin_batch_approve(faq_id: int = Form(...)):
    con = db()
    con.execute("UPDATE faq SET status='approved', source=CASE WHEN source='extracted' THEN 'manual' ELSE source END WHERE id=?", (faq_id,))
    con.commit()
    con.close()
    reload_index()
    return redirect_with_msg("/admin/batch-extract/pending", "승인 완료")


@app.post("/admin/batch-extract/edit-approve")
async def admin_batch_edit_approve(faq_id: int = Form(...), question: str = Form(...), answer: str = Form(...)):
    q, a = question.strip(), answer.strip()
    if q and a:
        con = db()
        try:
            emb = embed_single(q)
        except Exception:
            emb = None
        if emb:
            con.execute(
                "UPDATE faq SET question=?, answer=?, status='approved', embedding=?, "
                "source=CASE WHEN source='extracted' THEN 'manual' ELSE source END WHERE id=?",
                (q, a, emb, faq_id))
        else:
            con.execute(
                "UPDATE faq SET question=?, answer=?, status='approved', "
                "source=CASE WHEN source='extracted' THEN 'manual' ELSE source END WHERE id=?",
                (q, a, faq_id))
        con.commit()
        con.close()
        reload_index()
    return redirect_with_msg("/admin/batch-extract/pending", "수정 후 승인 완료")


@app.post("/admin/batch-extract/reject")
async def admin_batch_reject(faq_id: int = Form(...)):
    con = db()
    con.execute("DELETE FROM faq WHERE id=? AND status='pending'", (faq_id,))
    con.commit()
    con.close()
    return redirect_with_msg("/admin/batch-extract/pending", "거부 완료")


@app.post("/admin/batch-extract/approve-all")
async def admin_batch_approve_all():
    con = db()
    cnt = con.execute("SELECT COUNT(*) FROM faq WHERE status='pending'").fetchone()[0]
    con.execute(
        "UPDATE faq SET status='approved', "
        "source = CASE WHEN source='extracted' THEN 'manual' ELSE source END "
        "WHERE status='pending'"
    )
    con.commit()
    con.close()
    # 임베딩 미완료 건 처리 + 인덱스 리로드
    enc_cnt, enc_sec = encode_missing()
    reload_index()
    print(f"[일괄 승인] {cnt}건 승인 → 임베딩 {enc_cnt}건 · {enc_sec:.1f}초")
    return redirect_with_msg("/admin/batch-extract/pending", "전체 승인 완료")


@app.post("/admin/batch-extract/reject-all")
async def admin_batch_reject_all():
    auto_backup("pending 전체 삭제")
    con = db()
    con.execute("DELETE FROM faq WHERE status='pending'")
    con.commit()
    con.close()
    return redirect_with_msg("/admin/batch-extract/pending", "전체 거부 완료")


@app.post("/admin/batch-extract/approve-selected")
async def admin_batch_approve_selected(faq_ids: list[int] = Form(...)):
    con = db()
    placeholders = ",".join("?" * len(faq_ids))
    con.execute(
        f"UPDATE faq SET status='approved', source=CASE WHEN source='extracted' THEN 'manual' ELSE source END "
        f"WHERE id IN ({placeholders}) AND status='pending'", faq_ids
    )
    con.commit()
    con.close()
    enc_cnt, enc_sec = encode_missing()
    reload_index()
    print(f"[선택 승인] {len(faq_ids)}건 승인 → 임베딩 {enc_cnt}건 · {enc_sec:.1f}초")
    return redirect_with_msg("/admin/batch-extract/pending", "선택 승인 완료")


@app.post("/admin/batch-extract/reject-selected")
async def admin_batch_reject_selected(faq_ids: list[int] = Form(...)):
    con = db()
    placeholders = ",".join("?" * len(faq_ids))
    con.execute(f"DELETE FROM faq WHERE id IN ({placeholders}) AND status='pending'", faq_ids)
    con.commit()
    con.close()
    return redirect_with_msg("/admin/batch-extract/pending", "선택 거부 완료")


# ── 가격 동기화 ──────────────────────────────────────────────────
@app.get("/admin/sync-prices", response_class=HTMLResponse)
async def admin_sync_prices():
    """현재 단가/환율 표시 + 동기화 버튼"""
    krw = get_usd_to_krw()
    current_prices = {}
    for label, mid, def_in, def_out, desc in MODEL_CATALOG:
        pin, pout = get_model_prices(mid)
        current_prices[mid] = {"label": label, "input": pin, "output": pout, "desc": desc}

    rows_html = ""
    manual_rows_html = ""
    for mid, info in current_prices.items():
        rows_html += (
            f"<tr><td>{info['label']}</td><td>{mid}</td>"
            f"<td>${info['input']}/1M</td><td>${info['output']}/1M</td>"
            f"<td>{info['desc']}</td></tr>"
        )
        manual_rows_html += (
            f"<tr><td>{info['label']}</td>"
            f"<td><input type='number' step='0.01' name='in_{mid}' value='{info['input']}'></td>"
            f"<td><input type='number' step='0.01' name='out_{mid}' value='{info['output']}'></td></tr>"
        )

    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>가격 동기화 — 로마드(LOMAD)</title>
<style>
 body{{font-family:sans-serif;max-width:900px;margin:24px auto;padding:0 16px;color:#222}}
 h2,h3{{color:#1f3a5f}} a{{color:#2456a6;text-decoration:none}}
 table{{border-collapse:collapse;width:100%;margin:8px 0 20px;font-size:13px}}
 th,td{{border:1px solid #dde3e9;padding:7px 9px;text-align:left}} th{{background:#1f3a5f;color:#fff}}
 .btn{{background:#1f3a5f;color:#fff;border:none;border-radius:6px;padding:10px 20px;cursor:pointer;font-size:14px;margin-right:8px}}
 .btn:disabled{{background:#999}} .warn{{color:#c0392b;font-weight:bold}}
 input[type=number]{{width:100px;padding:6px;border:1px solid #bbb;border-radius:4px}}
 .info{{font-size:12px;color:#888;margin:4px 0}}
</style></head><body>
<h2>가격 동기화</h2>
<p>Anthropic 모델 단가와 환율을 최신 상태로 유지합니다. 자동 적용되지 않으며 <b>관리자 확인 후 적용</b>됩니다.</p>

<h3>현재 설정</h3>
<table><tr><th>모델명</th><th>모델 ID</th><th>입력 단가</th><th>출력 단가</th><th>설명</th></tr>
{rows_html}</table>
<p>현재 환율: <b>$1 = ₩{krw:,.0f}</b></p>

<h3>동기화</h3>
<div style="display:flex;gap:8px;margin:12px 0;flex-wrap:wrap">
 <form method="post" action="/admin/sync-prices/fetch"
  onsubmit="this.querySelector('button').textContent='조회 중...';this.querySelector('button').disabled=true">
  <button class="btn">Anthropic 단가 조회</button>
 </form>
 <form method="post" action="/admin/sync-prices/fetch-krw"
  onsubmit="this.querySelector('button').textContent='조회 중...';this.querySelector('button').disabled=true">
  <button class="btn" style="background:#2980b9">환율 조회</button>
 </form>
</div>
<p class="info">단가 조회: Anthropic 공식 페이지에서 최신 가격을 가져옵니다 (Haiku 1회 호출, ~1원)</p>
<p class="info">환율 조회: 무료 환율 API에서 USD/KRW 환율을 가져옵니다 (무료)</p>

<h3>수동 입력</h3>
<form method="post" action="/admin/sync-prices/manual">
 <table>
  <tr><th>모델</th><th>입력 단가 ($/1M tok)</th><th>출력 단가 ($/1M tok)</th></tr>
  {manual_rows_html}
  <tr><td>환율 (₩/$)</td><td colspan=2><input type="number" step="1" name="usd_to_krw" value="{krw:.0f}"></td></tr>
 </table>
 <button class="btn" style="margin-top:8px">수동 적용</button>
</form>

<p style="margin-top:24px"><a href="/admin">&larr; 대시보드</a> &nbsp;·&nbsp; <a href="/admin/settings?tab=prompt">프롬프트 관리</a></p>
{toast_html()}</body></html>"""


@app.post("/admin/sync-prices/fetch")
async def admin_sync_prices_fetch():
    """Anthropic 가격 페이지 fetch → Haiku 파싱 → 결과를 settings에 저장 → diff 페이지로 리다이렉트."""
    import urllib.request as _ur

    try:
        req = _ur.Request("https://docs.anthropic.com/en/docs/about-claude/models",
                          headers={"User-Agent": "Mozilla/5.0"})
        page_html = _ur.urlopen(req, timeout=15).read().decode("utf-8", errors="ignore")
        page_text = re.sub(r'<[^>]+>', ' ', page_html)
        page_text = re.sub(r'\s+', ' ', page_text)[:8000]
    except Exception as e:
        set_setting("_sync_result", json.dumps({"error": f"가격 페이지 조회 실패: {e}"}))
        return redirect_with_msg("/admin/sync-prices/diff", "가격 페이지 조회 실패", "error")

    model_ids = [m[1] for m in MODEL_CATALOG]
    try:
        resp = get_client().messages.create(
            model="claude-haiku-4-5-20251001", max_tokens=300,
            messages=[{"role": "user", "content":
                f"다음 문서에서 이 모델들의 입력/출력 가격($/MTok)을 JSON으로만 답하라. "
                f'모델: {", ".join(model_ids)}\n'
                f'형식: {{"model_id": [입력단가, 출력단가], ...}}\n\n{page_text}'}],
        )
        raw = resp.content[0].text.strip()
        m = re.search(r'\{.*\}', raw, re.DOTALL)
        new_prices = json.loads(m.group()) if m else {}
    except Exception as e:
        set_setting("_sync_result", json.dumps({"error": f"가격 파싱 실패: {e}"}))
        return redirect_with_msg("/admin/sync-prices/diff", "가격 파싱 실패", "error")

    # 정규화
    normalized = {}
    for k, v in new_prices.items():
        try:
            if isinstance(v, (list, tuple)) and len(v) >= 2:
                normalized[k] = [float(v[0]), float(v[1])]
            elif isinstance(v, dict):
                normalized[k] = [float(v.get("input", v.get("input_price", 0))),
                                 float(v.get("output", v.get("output_price", 0)))]
        except (ValueError, TypeError):
            continue

    set_setting("_sync_result", json.dumps({"prices": normalized}))
    return redirect_with_msg("/admin/sync-prices/diff", "가격 조회 완료")


@app.get("/admin/sync-prices/diff", response_class=HTMLResponse)
async def admin_sync_prices_diff():
    """단가 조회 결과 diff 표시 (GET 페이지)."""
    raw_result = get_setting("_sync_result", "{}")
    try:
        result = json.loads(raw_result)
    except json.JSONDecodeError:
        result = {"error": "결과 데이터 파싱 실패"}

    if "error" in result:
        return HTMLResponse(f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<style>body{{font-family:sans-serif;max-width:600px;margin:40px auto;padding:0 16px}}h2{{color:#1f3a5f}}</style>
</head><body><h2>조회 실패</h2><p>{_html.escape(result['error'])}</p>
<p><a href="/admin/sync-prices">&larr; 돌아가기 (수동 입력 사용)</a></p>{toast_html()}</body></html>""")

    new_prices = result.get("prices", {})
    model_ids = [m[1] for m in MODEL_CATALOG]
    diff_rows = ""
    has_change = False

    for mid in model_ids:
        cur_in, cur_out = get_model_prices(mid)
        if mid in new_prices:
            new_in, new_out = new_prices[mid][0], new_prices[mid][1]
            changed_in = abs(new_in - cur_in) > 0.001
            changed_out = abs(new_out - cur_out) > 0.001
            if changed_in or changed_out:
                has_change = True
            label = [m[0] for m in MODEL_CATALOG if m[1] == mid][0]
            warn_s = '<span style="color:#c0392b;font-weight:bold">'
            warn_e = '</span>'
            in_cell = f"{warn_s}${cur_in} → ${new_in}{warn_e}" if changed_in else f"${cur_in} → ${new_in}"
            out_cell = f"{warn_s}${cur_out} → ${new_out}{warn_e}" if changed_out else f"${cur_out} → ${new_out}"
            diff_rows += f"<tr><td>{label}</td><td>{in_cell}</td><td>{out_cell}</td></tr>"

    if not diff_rows:
        return HTMLResponse(f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<style>body{{font-family:sans-serif;max-width:600px;margin:40px auto;padding:0 16px}}h2{{color:#1f3a5f}}</style>
</head><body><h2>파싱 결과 없음</h2><p>가격 정보를 추출하지 못했습니다. 수동 입력을 사용해 주세요.</p>
<p><a href="/admin/sync-prices">&larr; 돌아가기</a></p>{toast_html()}</body></html>""")

    prices_json_escaped = _html.escape(json.dumps(new_prices), quote=False)
    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>가격 변경 확인 — 로마드</title>
<style>
 body{{font-family:sans-serif;max-width:700px;margin:24px auto;padding:0 16px}}
 h2{{color:#1f3a5f}} table{{border-collapse:collapse;width:100%;margin:12px 0;font-size:14px}}
 th,td{{border:1px solid #dde3e9;padding:8px;text-align:left}} th{{background:#1f3a5f;color:#fff}}
 .btn{{background:#27ae60;color:#fff;border:none;border-radius:6px;padding:10px 20px;cursor:pointer;font-size:14px}}
</style></head><body>
<h2>단가 변경 확인</h2>
<p>{'변경 사항이 감지되었습니다.' if has_change else '현재 단가와 동일합니다.'}</p>
<table><tr><th>모델</th><th>입력 단가 ($/1M)</th><th>출력 단가 ($/1M)</th></tr>{diff_rows}</table>
<form method="post" action="/admin/sync-prices/apply">
 <input type="hidden" name="prices_json" value='{json.dumps(new_prices)}'>
 <button class="btn" {'disabled' if not has_change else ''}>
 {'적용하기' if has_change else '변경 없음'}</button>
</form>
<p style="margin-top:16px"><a href="/admin/sync-prices">&larr; 돌아가기</a></p>
{toast_html()}</body></html>"""


@app.post("/admin/sync-prices/fetch-krw")
async def admin_sync_prices_fetch_krw():
    """무료 환율 API → 결과 저장 → diff 페이지 리다이렉트."""
    import urllib.request as _ur
    try:
        req = _ur.Request("https://open.er-api.com/v6/latest/USD",
                          headers={"User-Agent": "Mozilla/5.0"})
        data = json.loads(_ur.urlopen(req, timeout=10).read())
        new_krw = data["rates"]["KRW"]
        set_setting("_sync_krw_result", json.dumps({"krw": new_krw}))
    except Exception as e:
        set_setting("_sync_krw_result", json.dumps({"error": str(e)}))
    return redirect_with_msg("/admin/sync-prices/diff-krw", "환율 조회 완료")


@app.get("/admin/sync-prices/diff-krw", response_class=HTMLResponse)
async def admin_sync_prices_diff_krw():
    """환율 조회 결과 diff 표시 (GET 페이지)."""
    raw = get_setting("_sync_krw_result", "{}")
    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        result = {"error": "결과 파싱 실패"}

    if "error" in result:
        return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<style>body{{font-family:sans-serif;max-width:600px;margin:40px auto;padding:0 16px}}h2{{color:#1f3a5f}}</style>
</head><body><h2>환율 조회 실패</h2><p>{_html.escape(result['error'])}</p>
<p><a href="/admin/sync-prices">&larr; 돌아가기 (수동 입력)</a></p>{toast_html()}</body></html>"""

    new_krw = result["krw"]
    cur_krw = get_usd_to_krw()
    changed = abs(new_krw - cur_krw) > 1

    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>환율 확인 — 로마드</title>
<style>body{{font-family:sans-serif;max-width:600px;margin:40px auto;padding:0 16px}}
h2{{color:#1f3a5f}}
.btn{{background:#27ae60;color:#fff;border:none;border-radius:6px;padding:10px 20px;cursor:pointer;font-size:14px}}</style>
</head><body>
<h2>환율 조회 결과</h2>
<p>현재: <b>₩{cur_krw:,.0f}</b> → 최신: <b style="{'color:#c0392b;font-weight:bold' if changed else ''}">₩{new_krw:,.0f}</b></p>
<form method="post" action="/admin/sync-prices/apply-krw">
 <input type="hidden" name="krw" value="{new_krw:.2f}">
 <button class="btn" {'disabled' if not changed else ''}>
 {'적용하기' if changed else '변경 없음'}</button>
</form>
<p style="margin-top:16px"><a href="/admin/sync-prices">&larr; 돌아가기</a></p>
{toast_html()}</body></html>"""


@app.post("/admin/sync-prices/apply")
async def admin_sync_prices_apply(prices_json: str = Form(...)):
    """조회된 단가를 DB에 적용"""
    con = db()
    con.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES ('model_prices', ?, datetime('now','localtime')) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (prices_json,),
    )
    con.commit()
    con.close()
    return redirect_with_msg("/admin/sync-prices", "가격 변경 적용 완료")


@app.post("/admin/sync-prices/apply-krw")
async def admin_sync_prices_apply_krw(krw: str = Form(...)):
    """환율을 DB에 적용"""
    con = db()
    con.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES ('usd_to_krw', ?, datetime('now','localtime')) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (krw,),
    )
    con.commit()
    con.close()
    return redirect_with_msg("/admin/sync-prices", "원화 가격 적용 완료")


@app.post("/admin/sync-prices/manual")
async def admin_sync_prices_manual(request: Request):
    """수동 입력된 단가/환율을 DB에 적용"""
    form = await request.form()
    prices = {}
    for mid_label, mid, _, _, _ in MODEL_CATALOG:
        in_key = f"in_{mid}"
        out_key = f"out_{mid}"
        if in_key in form and out_key in form:
            prices[mid] = [float(form[in_key]), float(form[out_key])]

    con = db()
    if prices:
        con.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES ('model_prices', ?, datetime('now','localtime')) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (json.dumps(prices),),
        )
    if "usd_to_krw" in form:
        con.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES ('usd_to_krw', ?, datetime('now','localtime')) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (form["usd_to_krw"],),
        )
    con.commit()
    con.close()
    return redirect_with_msg("/admin/sync-prices", "수동 가격 저장 완료")


@app.post("/admin/prompt/save")
async def admin_prompt_save(prompt: str = Form(...)):
    con = db()
    con.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES ('system_prompt', ?, datetime('now','localtime')) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (prompt,),
    )
    con.commit()
    con.close()
    # prompt.txt 파일에도 동기화
    with open("prompt.txt", "w", encoding="utf-8") as f:
        f.write(prompt)
    return redirect_with_msg("/admin/settings?tab=prompt", "프롬프트 저장 완료")


@app.post("/admin/prompt/rag-save")
async def admin_rag_prompt_save(rag_prompt: str = Form(...)):
    con = db()
    con.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES ('rag_prompt', ?, datetime('now','localtime')) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (rag_prompt,),
    )
    con.commit()
    con.close()
    # prompt_rag.txt 파일에도 동기화
    with open("prompt_rag.txt", "w", encoding="utf-8") as f:
        f.write(rag_prompt)
    return redirect_with_msg("/admin/settings?tab=prompt", "RAG 프롬프트 저장 완료")


@app.get("/admin", response_class=HTMLResponse)
async def admin(lpage: int = Query(1), cpage: int = Query(1), csearch: str = Query("")):
    con = db()
    total = con.execute("SELECT COUNT(*) FROM messages WHERE role='user'").fetchone()[0]
    lead_cnt = con.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
    high_cnt = con.execute("SELECT COUNT(*) FROM messages WHERE priority='high'").fetchone()[0]
    users = con.execute("SELECT COUNT(DISTINCT user_id) FROM messages").fetchone()[0]
    # 토큰/비용 집계 — 캐시 토큰 반영
    try:
        usage_rows = con.execute(
            "SELECT model, COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), COUNT(*),"
            " COALESCE(SUM(cache_write_tokens),0), COALESCE(SUM(cache_read_tokens),0)"
            " FROM usage GROUP BY model"
        ).fetchall()
    except sqlite3.OperationalError:
        usage_rows = []
    in_tok = sum(r[1] for r in usage_rows)
    out_tok = sum(r[2] for r in usage_rows)
    call_cnt = sum(r[3] for r in usage_rows)
    cache_w_total = sum(r[4] for r in usage_rows)
    cache_r_total = sum(r[5] for r in usage_rows)
    cost_usd = sum(calc_cost(r[0], r[1], r[2], r[4], r[5]) for r in usage_rows)
    cost_krw = cost_usd * get_usd_to_krw()
    # 모드별 비용 소계
    try:
        mode_usage = con.execute(
            "SELECT COALESCE(retrieval_mode,'unknown'), model, "
            "COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), "
            "COALESCE(SUM(cache_write_tokens),0), COALESCE(SUM(cache_read_tokens),0) "
            "FROM usage GROUP BY retrieval_mode, model"
        ).fetchall()
    except sqlite3.OperationalError:
        mode_usage = []
    mode_cost_map = {}
    for mode, model, in_t, out_t, cw, cr in mode_usage:
        mode_cost_map[mode] = mode_cost_map.get(mode, 0) + calc_cost(model, in_t, out_t, cw, cr)
    rag_cost = mode_cost_map.get("rag", 0)
    full_cost = mode_cost_map.get("full", 0)
    active_model = get_active_model()
    leads = con.execute(
        "SELECT created_at, user_id, phone, context FROM leads ORDER BY id DESC"
    ).fetchall()
    convos = con.execute(
        """SELECT user_id, MAX(created_at) last, COUNT(*) cnt,
                  MAX(CASE WHEN priority='high' THEN 1 ELSE 0 END) has_high
           FROM messages GROUP BY user_id ORDER BY last DESC"""
    ).fetchall()
    # 고객별 비용 계산
    try:
        user_usage = con.execute(
            "SELECT user_id, model, SUM(input_tokens), SUM(output_tokens),"
            " COALESCE(SUM(cache_write_tokens),0), COALESCE(SUM(cache_read_tokens),0)"
            " FROM usage GROUP BY user_id, model"
        ).fetchall()
    except sqlite3.OperationalError:
        user_usage = []
    con.close()
    user_cost_map = {}
    for uid, model, in_t, out_t, cw, cr in user_usage:
        user_cost_map[uid] = user_cost_map.get(uid, 0) + calc_cost(model, in_t, out_t, cw, cr)

    if csearch.strip():
        _cs = csearch.strip().lower()
        convos = [c for c in convos if _cs in c[0].lower() or _cs in (get_chat_name(c[0]) or '').lower()]

    def esc(x):
        return _html.escape(str(x if x is not None else ""))

    paged_leads, lead_nav = paginate(leads, lpage, base_url=f"/admin?cpage={cpage}&csearch={quote_plus(csearch)}", param_name="lpage")
    lead_rows = "".join(
        f"<tr><td>{esc(c)}</td><td><b>{esc(p)}</b></td><td>{esc(u)}</td><td>{esc(ctx)}</td>"
        f"<td style='white-space:nowrap'><a href='/admin/chat-test?id={esc(u)}' class='viewbtn'>채팅하기</a> "
        f"<form method='post' action='/admin/lead/delete' style='margin:0;display:inline'"
        f" onsubmit=\"return confirm('이 리드를 삭제할까요?')\">"
        f"<input type='hidden' name='user_id' value='{esc(u)}'><input type='hidden' name='phone' value='{esc(p)}'>"
        f"<button class='delbtn'>삭제</button></form></td></tr>"
        for c, u, p, ctx in paged_leads
    ) or "<tr><td colspan=5 style='color:#888'>아직 전화번호를 남긴 고객이 없습니다.</td></tr>"

    def _convo_tr(u, last, cnt, hh):
        esc_u = esc(u)
        cname = get_chat_name(u)
        display = esc(cname) if cname else esc_u
        ucost = user_cost_map.get(u, 0)
        cost_str = f"${ucost:.4f} (₩{ucost * get_usd_to_krw():,.0f})" if ucost > 0 else "-"
        return (
            f"<tr><td><input type='checkbox' name='user_ids' value='{esc_u}' class='convo-chk' form='convoSelForm'></td>"
            f"<td><a href='/admin/user?id={esc_u}'>{display}</a>"
            f"<button style='border:none;background:none;cursor:pointer;font-size:11px;color:#999;margin-left:4px' "
            f"onclick='renameChat(\"{esc_u}\",this)'>✏</button></td>"
            f"<td>{esc(last)}</td><td>{cnt}</td>"
            f"<td>{'🔴 중요' if hh else ''}</td>"
            f"<td>{cost_str}</td>"
            f"<td style='white-space:nowrap'>"
            f"<a href='/admin/chat-test?id={esc_u}' class='viewbtn'>채팅하기</a> "
            f"<a href='/admin/history/usage/user?id={esc_u}' class='viewbtn' style='background:#27ae60'>비용보기</a> "
            f"<form method='post' action='/admin/convo/delete' style='margin:0;display:inline'"
            " onsubmit=\"return confirm('이 고객의 상담 내역을 모두 삭제할까요?')\">"
            f"<input type='hidden' name='user_id' value='{esc_u}'>"
            f"<button class='delbtn'>삭제</button></form></td></tr>"
        )

    paged_convos, convo_nav = paginate(convos, cpage, base_url=f"/admin?lpage={lpage}&csearch={quote_plus(csearch)}", param_name="cpage")
    convo_rows = "".join(
        _convo_tr(u, last, cnt, hh) for u, last, cnt, hh in paged_convos
    ) or "<tr><td colspan=6 style='color:#888'>아직 상담 내역이 없습니다.</td></tr>"

    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>상담 관리자 — 로마드(LOMAD)</title>
<style>
 body{{font-family:sans-serif;max-width:900px;margin:24px auto;padding:0 16px;color:#222}}
 h2{{color:#1f3a5f}} a{{color:#2456a6;text-decoration:none}}
 .cards{{display:flex;gap:12px;margin:16px 0;flex-wrap:wrap}}
 .card{{flex:1;min-width:120px;background:#f4f6f8;border-radius:8px;padding:14px;text-align:center;cursor:pointer;transition:background .15s}}
 .card:hover{{background:#e4e9ef}}
 .card .n{{font-size:24px;font-weight:bold;color:#1f3a5f}} .card .l{{font-size:12px;color:#666}}
 table{{border-collapse:collapse;width:100%;margin:8px 0 28px;font-size:13px}}
 th,td{{border:1px solid #dde3e9;padding:7px 9px;text-align:left;vertical-align:top}}
 th{{background:#1f3a5f;color:#fff}} tr:nth-child(even) td{{background:#f7f9fb}}
 .refresh{{float:right;font-size:13px}}
 .delbtn{{background:#c0392b;color:#fff;border:none;border-radius:5px;padding:4px 10px;cursor:pointer;font-size:12px}}
 .viewbtn{{background:#2980b9;color:#fff;border-radius:5px;padding:4px 10px;font-size:12px;text-decoration:none;margin-right:4px}}
</style></head><body>
<a class="refresh" href="/admin">↻ 새로고침</a>
<h2>상담 관리자 대시보드</h2>
{_admin_nav('dashboard')}
<p><a href="/admin/sync-prices">⚙ 가격 동기화</a> &nbsp;·&nbsp; <a href="/admin/batch-extract">⚙ Q&A 추출</a> &nbsp;·&nbsp; <a href="/admin/crawl-logs">⚙ 크롤링 로그</a></p>
<div class="cards">
 <div class="card" onclick="location.href='/admin/history/messages'"><div class="n">{total}</div><div class="l">총 질문 수</div></div>
 <div class="card" onclick="location.href='/admin/history/users'"><div class="n">{users}</div><div class="l">상담 고객 수</div></div>
 <div class="card" onclick="location.href='/admin/history/leads'"><div class="n">{lead_cnt}</div><div class="l">전화번호 수집</div></div>
 <div class="card" onclick="location.href='/admin/history/important'"><div class="n">{high_cnt}</div><div class="l">중요 표시</div></div>
</div>
<div class="cards">
 <div class="card" onclick="location.href='/admin/history/usage'"><div class="n">{call_cnt}</div><div class="l">LLM 호출 수</div></div>
 <div class="card" onclick="location.href='/admin/history/usage'"><div class="n">{in_tok:,}</div><div class="l">입력 토큰</div></div>
 <div class="card" onclick="location.href='/admin/history/usage'"><div class="n">{out_tok:,}</div><div class="l">출력 토큰</div></div>
 <div class="card" onclick="location.href='/admin/history/usage'" style="background:#eaf2ea">
   <div class="n">${cost_usd:,.3f} (₩{cost_krw:,.0f})</div>
   <div class="l">누적 비용 (≈ ₩{cost_krw:,.0f})</div></div>
 <div class="card" style="background:#e8f5e9">
   <div class="n">₩{rag_cost * get_usd_to_krw():,.0f}</div>
   <div class="l">RAG 모드 비용</div></div>
 <div class="card" style="background:#fff3e0">
   <div class="n">₩{full_cost * get_usd_to_krw():,.0f}</div>
   <div class="l">FULL 모드 비용</div></div>
</div>
<p style="font-size:12px;color:#888">
 * 현재 모델: {active_model} · 모델별 단가 적용. <a href="/admin/settings?tab=chatbot">모델 변경</a>
 · 실제 청구액은 console.anthropic.com에서 확인하세요.</p>

<h3>📞 리드 (전화번호 남긴 고객) — {len(leads)}건</h3>
{lead_nav}
<table><tr><th>시각</th><th>전화번호</th><th>고객ID</th><th>남긴 내용</th><th></th></tr>
{lead_rows}</table>
{lead_nav}

<h3>💬 상담 목록 (고객별) — {len(convos)}건</h3>
{_search_form("/admin", csearch, "고객ID 또는 이름 검색", param_name="csearch")}
<form id='convoSelForm' method='post' action='/admin/convo/delete-selected'
 onsubmit="return confirm('선택한 고객의 상담 내역을 모두 삭제할까요?')"></form>
<div style="display:flex;gap:8px;margin-bottom:8px;align-items:center">
 <button class='delbtn' id='convoSelBtn' style="display:none;padding:6px 14px"
  onclick="document.getElementById('convoSelForm').submit()">선택 삭제 (<span id='convoCnt'>0</span>건)</button>
 <form method='post' action='/admin/convo/delete-all'
  onsubmit="return confirm('전체 상담 내역을 삭제할까요? (messages + usage 모두 삭제)')">
  <button class='delbtn' style="padding:6px 14px">전체 삭제</button></form>
</div>
{convo_nav}
<table><tr><th><input type='checkbox' id='convoAll'></th><th>고객ID</th><th>최근 대화</th><th>메시지 수</th><th>우선순위</th><th>비용</th><th></th></tr>
{convo_rows}</table>
{convo_nav}
<script>
(function(){{
  var all=document.getElementById('convoAll');
  var chks=document.querySelectorAll('.convo-chk');
  var btn=document.getElementById('convoSelBtn');
  var cnt=document.getElementById('convoCnt');
  function upd(){{var n=document.querySelectorAll('.convo-chk:checked').length;
    cnt.textContent=n;btn.style.display=n>0?'inline-block':'none';}}
  all.addEventListener('change',function(){{chks.forEach(function(c){{c.checked=all.checked;}});upd();}});
  chks.forEach(function(c){{c.addEventListener('change',upd);}});
}})();
function renameChat(uid,btn){{
 var cur=btn.parentElement.querySelector('a').textContent;
 var name=prompt('상담방 이름을 입력하세요',cur);
 if(name===null)return;
 fetch('/api/chat-name',{{method:'POST',headers:{{'Content-Type':'application/json'}},
  body:JSON.stringify({{user_id:uid,name:name.trim()}})}}).then(function(){{location.reload();}});
}}
</script>
<p><a href="/admin/history/messages/csv">채팅 내역 CSV 내려받기</a></p>
{toast_html()}</body></html>"""

# ── 히스토리 상세 페이지들 ────────────────────────────────────────

_HIST_STYLE = """<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>{title} — 로마드(LOMAD)</title>
<style>
 body{{font-family:sans-serif;max-width:900px;margin:24px auto;padding:0 16px;color:#222}}
 h2{{color:#1f3a5f}} a{{color:#2456a6;text-decoration:none}}
 table{{border-collapse:collapse;width:100%;margin:8px 0 28px;font-size:13px}}
 th,td{{border:1px solid #dde3e9;padding:7px 9px;text-align:left;vertical-align:top}}
 th{{background:#1f3a5f;color:#fff}} tr:nth-child(even) td{{background:#f7f9fb}}
 .delbtn{{background:#c0392b;color:#fff;border:none;border-radius:5px;padding:4px 10px;cursor:pointer;font-size:12px}}
 .viewbtn{{background:#2980b9;color:#fff;border-radius:5px;padding:4px 10px;font-size:12px;text-decoration:none;margin-right:4px}}
 .delall{{background:#c0392b;color:#fff;border:none;border-radius:6px;padding:8px 16px;cursor:pointer;font-size:13px;margin-bottom:16px}}
</style></head><body>
<h2>{title}</h2>"""

_HIST_FOOTER = f"""<p style="margin-top:24px"><a href="/admin">&larr; 대시보드</a></p>{toast_html()}</body></html>"""


@app.get("/admin/history/messages", response_class=HTMLResponse)
async def hist_messages(page: int = Query(1), search: str = Query("")):
    con = db()
    all_rows = con.execute(
        "SELECT id, user_id, role, content, priority, created_at FROM messages ORDER BY id DESC"
    ).fetchall()
    con.close()
    if search.strip():
        _s = search.strip().lower()
        all_rows = [r for r in all_rows if _s in str(r[1]).lower() or _s in str(r[3]).lower()]
    rows, nav = paginate(all_rows, page, base_url=f"/admin/history/messages?search={quote_plus(search)}")

    def esc(x):
        return _html.escape(str(x if x is not None else ""))

    trs = "".join(
        f"<tr><td><input type='checkbox' name='msg_ids' value='{mid}' class='sel-chk' form='selDelForm'></td>"
        f"<td>{mid}</td><td>{esc(ts)}</td><td><a href='/admin/user?id={esc(uid)}'>{esc(uid)}</a></td>"
        f"<td>{esc(role)}</td><td>{esc(content[:100])}</td><td>{esc(pri)}</td>"
        f"<td><form method='post' action='/admin/history/messages/delete' style='margin:0'"
        f" onsubmit=\"return confirm('삭제할까요?')\">"
        f"<input type='hidden' name='msg_id' value='{mid}'>"
        f"<button class='delbtn'>삭제</button></form></td></tr>"
        for mid, uid, role, content, pri, ts in rows
    ) or "<tr><td colspan=8 style='color:#888'>메시지가 없습니다.</td></tr>"

    return (_HIST_STYLE.format(title=f"전체 메시지 ({len(all_rows)}건)" + (f" — '{_html.escape(search)}' 검색 결과" if search else ""))
        + _search_form("/admin/history/messages", search, "고객ID 또는 내용 검색")
        + f"""<form id='selDelForm' method='post' action='/admin/history/messages/delete-selected'
         onsubmit="return confirm('선택한 메시지를 삭제할까요?')"></form>
        <div style="display:flex;gap:8px;margin-bottom:12px;align-items:center">
        <a href="/admin/history/messages/csv" class="viewbtn" style="padding:8px 16px;font-size:13px">CSV 내려받기</a>
        <button class='delall' id='selDelBtn' style="display:none"
         onclick="document.getElementById('selDelForm').submit()">선택 삭제 (<span id='selCnt'>0</span>건)</button>
        <form method='post' action='/admin/history/messages/delete-all'
        onsubmit="return confirm('전체 메시지를 삭제할까요?')">
        <button class='delall'>전체 삭제</button></form></div>
        {nav}
        <table><tr><th><input type='checkbox' id='selAll'></th><th>#</th><th>시각</th><th>고객ID</th><th>역할</th><th>내용</th><th>우선순위</th><th></th></tr>
        {trs}</table>{nav}
        <script>
        (function(){{
          var all=document.getElementById('selAll');
          var chks=document.querySelectorAll('.sel-chk');
          var btn=document.getElementById('selDelBtn');
          var cnt=document.getElementById('selCnt');
          function upd(){{var n=document.querySelectorAll('.sel-chk:checked').length;
            cnt.textContent=n;btn.style.display=n>0?'inline-block':'none';}}
          all.addEventListener('change',function(){{chks.forEach(function(c){{c.checked=all.checked;}});upd();}});
          chks.forEach(function(c){{c.addEventListener('change',upd);}});
        }})();
        </script>""" + _HIST_FOOTER)


@app.get("/admin/history/messages/csv")
async def hist_messages_csv():
    con = db()
    rows = con.execute(
        "SELECT id, user_id, role, content, priority, created_at FROM messages ORDER BY id"
    ).fetchall()
    con.close()
    output = io.StringIO()
    w = csv.writer(output)
    w.writerow(["id", "user_id", "role", "content", "priority", "created_at"])
    for row in rows:
        w.writerow(row)
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue().encode("utf-8-sig")]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=chat_history.csv"},
    )


@app.post("/admin/history/messages/delete-selected")
async def hist_msg_delete_selected(request: Request):
    form = await request.form()
    ids = form.getlist("msg_ids")
    int_ids = []
    for i in ids:
        try:
            int_ids.append(int(i))
        except (ValueError, TypeError):
            pass
    if int_ids:
        con = db()
        placeholders = ",".join("?" * len(int_ids))
        con.execute(f"DELETE FROM messages WHERE id IN ({placeholders})", int_ids)
        con.commit()
        con.close()
    return redirect_with_msg("/admin/history/messages", "메시지 삭제 완료")


@app.post("/admin/history/messages/delete")
async def hist_msg_delete(msg_id: int = Form(...)):
    con = db()
    con.execute("DELETE FROM messages WHERE id=?", (msg_id,))
    con.commit()
    con.close()
    return redirect_with_msg("/admin/history/messages", "메시지 삭제 완료")


@app.post("/admin/history/messages/delete-all")
async def hist_msg_delete_all():
    auto_backup("메시지 전체 삭제")
    con = db()
    con.execute("DELETE FROM messages")
    con.commit()
    con.close()
    return redirect_with_msg("/admin/history/messages", "전체 메시지 삭제 완료")


@app.get("/admin/history/users", response_class=HTMLResponse)
async def hist_users(page: int = Query(1), search: str = Query("")):
    con = db()
    rows = con.execute(
        """SELECT user_id, MIN(created_at) first, MAX(created_at) last, COUNT(*) cnt,
                  SUM(CASE WHEN role='user' THEN 1 ELSE 0 END) q_cnt,
                  MAX(CASE WHEN priority='high' THEN 1 ELSE 0 END) has_high
           FROM messages GROUP BY user_id ORDER BY last DESC"""
    ).fetchall()
    try:
        u_usage = con.execute(
            "SELECT user_id, model, SUM(input_tokens), SUM(output_tokens),"
            " COALESCE(SUM(cache_write_tokens),0), COALESCE(SUM(cache_read_tokens),0)"
            " FROM usage GROUP BY user_id, model"
        ).fetchall()
    except sqlite3.OperationalError:
        u_usage = []
    con.close()
    if search.strip():
        _s = search.strip().lower()
        rows = [r for r in rows if _s in str(r[0]).lower() or _s in (get_chat_name(r[0]) or '').lower()]
    ucost_map = {}
    for uid, model, in_t, out_t, cw, cr in u_usage:
        ucost_map[uid] = ucost_map.get(uid, 0) + calc_cost(model, in_t, out_t, cw, cr)

    def esc(x):
        return _html.escape(str(x if x is not None else ""))

    def _user_tr(uid, first, last, cnt, qcnt, hh):
        esc_uid = esc(uid)
        cname = get_chat_name(uid)
        display = esc(cname) if cname else esc_uid
        ucost = ucost_map.get(uid, 0)
        cost_str = f"${ucost:.4f} (₩{ucost * get_usd_to_krw():,.0f})" if ucost > 0 else "-"
        return (
            f"<tr><td><a href='/admin/user?id={esc_uid}'>{display}</a></td>"
            f"<td>{esc(first)}</td><td>{esc(last)}</td><td>{qcnt}</td><td>{cnt}</td>"
            f"<td>{'🔴' if hh else ''}</td><td>{cost_str}</td>"
            f"<td style='white-space:nowrap'><a href='/admin/chat-test?id={esc_uid}' class='viewbtn'>채팅하기</a>"
            f"<a href='/admin/history/usage/user?id={esc_uid}' class='viewbtn' style='background:#27ae60'>비용보기</a>"
            f"<form method='post' action='/admin/convo/delete' style='margin:0;display:inline'"
            " onsubmit=\"return confirm('이 고객의 상담 내역을 모두 삭제할까요?')\">"
            f"<input type='hidden' name='user_id' value='{esc_uid}'>"
            f"<button class='delbtn'>삭제</button></form></td></tr>"
        )

    paged, nav = paginate(rows, page, base_url=f"/admin/history/users?search={quote_plus(search)}")
    trs = "".join(
        _user_tr(uid, first, last, cnt, qcnt, hh)
        for uid, first, last, cnt, qcnt, hh in paged
    ) or "<tr><td colspan=8 style='color:#888'>상담 고객이 없습니다.</td></tr>"

    return (_HIST_STYLE.format(title=f"상담 고객 ({len(rows)}명)" + (f" — '{_html.escape(search)}' 검색 결과" if search else ""))
        + _search_form("/admin/history/users", search, "고객ID 또는 이름 검색")
        + f"""{nav}<table><tr><th>고객ID</th><th>첫 상담</th><th>최근 상담</th><th>질문 수</th><th>총 메시지</th><th>중요</th><th>비용</th><th></th></tr>
        {trs}</table>{nav}""" + _HIST_FOOTER)


@app.get("/admin/history/leads", response_class=HTMLResponse)
async def hist_leads(page: int = Query(1), search: str = Query("")):
    con = db()
    all_rows = con.execute(
        "SELECT id, created_at, user_id, phone, context FROM leads ORDER BY id DESC"
    ).fetchall()
    con.close()
    if search.strip():
        _s = search.strip().lower()
        all_rows = [r for r in all_rows if _s in str(r[2]).lower() or _s in str(r[3]).lower() or _s in str(r[4]).lower()]
    rows, nav = paginate(all_rows, page, base_url=f"/admin/history/leads?search={quote_plus(search)}")

    def esc(x):
        return _html.escape(str(x if x is not None else ""))

    trs = "".join(
        f"<tr><td>{lid}</td><td>{esc(ts)}</td><td><a href='/admin/user?id={esc(uid)}'>{esc(uid)}</a></td>"
        f"<td><b>{esc(phone)}</b></td><td>{esc(ctx)}</td>"
        f"<td style='white-space:nowrap'><a href='/admin/chat-test?id={esc(uid)}' class='viewbtn'>채팅하기</a>"
        f"<form method='post' action='/admin/history/leads/delete' style='margin:0;display:inline'"
        f" onsubmit=\"return confirm('이 리드를 삭제할까요?')\">"
        f"<input type='hidden' name='lead_id' value='{lid}'>"
        f"<button class='delbtn'>삭제</button></form></td></tr>"
        for lid, ts, uid, phone, ctx in rows
    ) or "<tr><td colspan=6 style='color:#888'>리드가 없습니다.</td></tr>"

    return (_HIST_STYLE.format(title=f"전화번호 수집 ({len(all_rows)}건)" + (f" — '{_html.escape(search)}' 검색 결과" if search else ""))
        + f"""<form method='post' action='/admin/history/leads/delete-all'
        onsubmit="return confirm('전체 리드를 삭제할까요?')">
        <button class='delall'>전체 삭제</button></form>
        {_search_form("/admin/history/leads", search, "전화번호 또는 고객ID 검색")}
        {nav}
        <table><tr><th>#</th><th>시각</th><th>고객ID</th><th>전화번호</th><th>남긴 내용</th><th></th></tr>
        {trs}</table>{nav}""" + _HIST_FOOTER)


@app.post("/admin/history/leads/delete")
async def hist_lead_delete(lead_id: int = Form(...)):
    con = db()
    con.execute("DELETE FROM leads WHERE id=?", (lead_id,))
    con.commit()
    con.close()
    return redirect_with_msg("/admin/history/leads", "리드 삭제 완료")


@app.post("/admin/history/leads/delete-all")
async def hist_leads_delete_all():
    auto_backup("리드 전체 삭제")
    con = db()
    con.execute("DELETE FROM leads")
    con.commit()
    con.close()
    return redirect_with_msg("/admin/history/leads", "전체 리드 삭제 완료")


@app.get("/admin/history/important", response_class=HTMLResponse)
async def hist_important(page: int = Query(1)):
    con = db()
    all_rows = con.execute(
        """SELECT m.id, m.created_at, m.user_id, m.role, m.content
           FROM messages m WHERE m.priority='high' ORDER BY m.id DESC"""
    ).fetchall()
    con.close()
    rows, nav = paginate(all_rows, page, base_url="/admin/history/important")

    def esc(x):
        return _html.escape(str(x if x is not None else ""))

    trs = "".join(
        f"<tr><td>{mid}</td><td>{esc(ts)}</td><td><a href='/admin/user?id={esc(uid)}'>{esc(uid)}</a></td>"
        f"<td>{esc(role)}</td><td>{esc(content[:120])}</td>"
        f"<td style='white-space:nowrap'><a href='/admin/chat-test?id={esc(uid)}' class='viewbtn'>채팅하기</a>"
        f"<form method='post' action='/admin/history/messages/delete' style='margin:0;display:inline'"
        f" onsubmit=\"return confirm('삭제할까요?')\">"
        f"<input type='hidden' name='msg_id' value='{mid}'>"
        f"<button class='delbtn'>삭제</button></form></td></tr>"
        for mid, ts, uid, role, content in rows
    ) or "<tr><td colspan=6 style='color:#888'>중요 표시된 메시지가 없습니다.</td></tr>"

    return (_HIST_STYLE.format(title=f"중요 표시 ({len(all_rows)}건)")
        + f"""{nav}<table><tr><th>#</th><th>시각</th><th>고객ID</th><th>역할</th><th>내용</th><th></th></tr>
        {trs}</table>{nav}""" + _HIST_FOOTER)


@app.get("/admin/history/usage", response_class=HTMLResponse)
async def hist_usage(page: int = Query(1), search: str = Query("")):
    con = db()
    try:
        rows = con.execute(
            "SELECT id, user_id, model, input_tokens, output_tokens, created_at,"
            " COALESCE(cache_write_tokens,0), COALESCE(cache_read_tokens,0),"
            " COALESCE(retrieval_mode,'')"
            " FROM usage ORDER BY id DESC"
        ).fetchall()
        summary = con.execute(
            "SELECT model, COUNT(*), SUM(input_tokens), SUM(output_tokens),"
            " COALESCE(SUM(cache_write_tokens),0), COALESCE(SUM(cache_read_tokens),0)"
            " FROM usage GROUP BY model"
        ).fetchall()
        user_summary = con.execute(
            "SELECT user_id, COUNT(*), SUM(input_tokens), SUM(output_tokens), MIN(created_at), MAX(created_at),"
            " COALESCE(SUM(cache_write_tokens),0), COALESCE(SUM(cache_read_tokens),0)"
            " FROM usage GROUP BY user_id ORDER BY SUM(input_tokens)+SUM(output_tokens) DESC"
        ).fetchall()
        mode_summary = con.execute(
            "SELECT COALESCE(retrieval_mode,'unknown'), COUNT(*), "
            "COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0),"
            " COALESCE(SUM(cache_write_tokens),0), COALESCE(SUM(cache_read_tokens),0)"
            " FROM usage GROUP BY retrieval_mode"
        ).fetchall()
    except sqlite3.OperationalError:
        rows, summary, user_summary, mode_summary = [], [], [], []
    con.close()

    def esc(x):
        return _html.escape(str(x if x is not None else ""))

    # 모델별 요약
    summary_html = ""
    total_cost = 0
    for model, cnt, in_t, out_t, cw, cr in summary:
        cost = calc_cost(model, in_t, out_t, cw, cr)
        total_cost += cost
        cache_info = f" (캐시W:{cw:,}/R:{cr:,})" if cw or cr else ""
        summary_html += (
            f"<tr><td>{esc(model)}</td><td>{cnt}</td><td>{in_t:,}</td><td>{out_t:,}</td>"
            f"<td>{cw:,}</td><td>{cr:,}</td>"
            f"<td><b>₩{cost * get_usd_to_krw():,.0f}</b> (${cost:.4f})</td></tr>"
        )

    # 고객별 비용 정밀 계산
    user_cost_map = {}
    for uid, user, model, in_t, out_t, ts, cw, cr, _mode in rows:
        cost = calc_cost(model, in_t, out_t, cw, cr)
        user_cost_map[user] = user_cost_map.get(user, 0) + cost

    # 고객별 요약
    user_trs = ""
    for uid, cnt, in_t, out_t, first, last, cw, cr in user_summary:
        ucost = user_cost_map.get(uid, 0)
        user_trs += (
            f"<tr><td><a href='/admin/history/usage/user?id={esc(uid)}'>{esc(uid)}</a></td>"
            f"<td>{cnt}</td><td>{in_t:,}</td><td>{out_t:,}</td>"
            f"<td>₩{ucost * get_usd_to_krw():,.0f} (${ucost:.4f})</td>"
            f"<td>{esc(first)}</td><td>{esc(last)}</td></tr>"
        )
    user_trs = user_trs or "<tr><td colspan=7 style='color:#888'>사용 기록이 없습니다.</td></tr>"

    # 모드별 집계
    mode_summary_html = ""
    mode_total_cost = 0
    _mode_colors = {"rag": "#e8f5e9", "full": "#fff3e0", "batch": "#e3f2fd", "unknown": "#f5f5f5"}
    for mode, cnt, in_t, out_t, cw, cr in mode_summary:
        cost = calc_cost("claude-haiku-4-5-20251001", in_t, out_t, cw, cr)
        # 모드별 비용은 모델별로 정밀 계산 불가하므로 row별 합산
        mode_summary_html += (
            f"<tr style='background:{_mode_colors.get(mode, '#fff')}'>"
            f"<td>{esc(mode)}</td><td>{cnt}</td><td>{in_t:,}</td><td>{out_t:,}</td>"
            f"<td>{cw:,}</td><td>{cr:,}</td></tr>"
        )
    # 모드별 비용 정밀 계산 (row별)
    mode_cost_precise = {}
    for uid, user, model, in_t, out_t, ts, cw, cr, mode in rows:
        m = mode or "unknown"
        mode_cost_precise[m] = mode_cost_precise.get(m, 0) + calc_cost(model, in_t, out_t, cw, cr)
    mode_cost_html = ""
    for mode, cnt, in_t, out_t, cw, cr in mode_summary:
        mcost = mode_cost_precise.get(mode, 0)
        mode_cost_html += (
            f"<tr style='background:{_mode_colors.get(mode, '#fff')}'>"
            f"<td>{esc(mode)}</td><td>{cnt}</td><td>{in_t:,}</td><td>{out_t:,}</td>"
            f"<td>{cw:,}</td><td>{cr:,}</td>"
            f"<td><b>₩{mcost * get_usd_to_krw():,.0f}</b> (${mcost:.4f})</td></tr>"
        )

    detail_rows = rows
    if search.strip():
        _s = search.strip().lower()
        detail_rows = [r for r in rows if _s in str(r[1]).lower()]
    paged_rows, detail_nav = paginate(detail_rows, page, base_url=f"/admin/history/usage?search={quote_plus(search)}")

    def _usage_tr(uid, user, model, in_t, out_t, ts, cw, cr, mode):
        esc_user = esc(user)
        mode_bg = _mode_colors.get(mode, "") if mode else _mode_colors.get("unknown", "")
        mode_label = mode or "unknown"
        return (
            f"<tr><td>{uid}</td><td>{esc(ts)}</td>"
            f"<td><a href='/admin/history/usage/user?id={esc_user}'>{esc_user}</a></td>"
            f"<td>{esc(model)}</td><td>{in_t:,}</td><td>{out_t:,}</td>"
            f"<td>{cw:,}</td><td>{cr:,}</td>"
            f"<td style='background:{mode_bg}'>{esc(mode_label)}</td>"
            f"<td><form method='post' action='/admin/history/usage/delete' style='margin:0'"
            " onsubmit=\"return confirm('삭제할까요?')\">"
            f"<input type='hidden' name='usage_id' value='{uid}'>"
            f"<button class='delbtn'>삭제</button></form></td></tr>"
        )

    detail_trs = "".join(
        _usage_tr(uid, user, model, in_t, out_t, ts, cw, cr, mode)
        for uid, user, model, in_t, out_t, ts, cw, cr, mode in paged_rows
    ) or "<tr><td colspan=10>사용 기록이 없습니다.</td></tr>"

    return (_HIST_STYLE.format(title=f"LLM 사용량 ({len(rows)}건)")
        + f"""<h3>모델별 집계</h3>
        <table><tr><th>모델</th><th>호출 수</th><th>입력 토큰</th><th>출력 토큰</th><th>캐시 쓰기</th><th>캐시 읽기</th><th>비용</th></tr>
        {summary_html}
        <tr style="font-weight:bold"><td colspan=6>합계</td><td>₩{total_cost * get_usd_to_krw():,.0f} (${total_cost:.4f})</td></tr>
        </table>

        <h3>모드별 집계</h3>
        <table><tr><th>모드</th><th>호출 수</th><th>입력 토큰</th><th>출력 토큰</th><th>캐시 쓰기</th><th>캐시 읽기</th><th>비용</th></tr>
        {mode_cost_html}</table>

        <h3>고객별 집계</h3>
        <table><tr><th>고객ID</th><th>호출 수</th><th>입력 토큰</th><th>출력 토큰</th><th>비용</th><th>첫 사용</th><th>마지막 사용</th></tr>
        {user_trs}</table>

        <h3>전체 상세 기록 ({len(detail_rows)}건)</h3>
        <form method='post' action='/admin/history/usage/delete-all'
        onsubmit="return confirm('전체 사용 기록을 삭제할까요?')">
        <button class='delall'>전체 삭제</button></form>
        {_search_form("/admin/history/usage", search, "고객ID 검색")}
        {detail_nav}
        <table><tr><th>#</th><th>시각</th><th>고객ID</th><th>모델</th><th>입력</th><th>출력</th><th>캐시W</th><th>캐시R</th><th>모드</th><th></th></tr>
        {detail_trs}</table>{detail_nav}""" + _HIST_FOOTER)


@app.get("/admin/history/usage/user", response_class=HTMLResponse)
async def hist_usage_user(id: str, page: int = Query(1)):
    con = db()
    try:
        rows = con.execute(
            "SELECT u.id, u.model, u.input_tokens, u.output_tokens, u.created_at,"
            " COALESCE(u.cache_write_tokens,0), COALESCE(u.cache_read_tokens,0),"
            " COALESCE(u.retrieval_mode,'')"
            " FROM usage u WHERE u.user_id=? ORDER BY u.id DESC", (id,)
        ).fetchall()
        total = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0),"
            " COALESCE(SUM(cache_write_tokens),0), COALESCE(SUM(cache_read_tokens),0)"
            " FROM usage WHERE user_id=?", (id,)
        ).fetchone()
    except sqlite3.OperationalError:
        rows, total = [], (0, 0, 0, 0, 0)
    con.close()

    def esc(x):
        return _html.escape(str(x if x is not None else ""))

    cnt, in_total, out_total, cw_total, cr_total = total
    cost_total = 0
    mode_cost_map = {}
    for _, model, in_t, out_t, _, cw, cr, mode in rows:
        c = calc_cost(model, in_t, out_t, cw, cr)
        cost_total += c
        m = mode or "unknown"
        mode_cost_map[m] = mode_cost_map.get(m, 0) + c

    paged_rows, u_nav = paginate(rows, page, base_url=f"/admin/history/usage/user?id={id}")
    _mode_colors = {"rag": "#e8f5e9", "full": "#fff3e0", "batch": "#e3f2fd", "unknown": "#f5f5f5"}
    trs = "".join(
        f"<tr><td>{uid}</td><td>{esc(ts)}</td><td>{esc(model)}</td>"
        f"<td>{in_t:,}</td><td>{out_t:,}</td><td>{cw:,}</td><td>{cr:,}</td>"
        f"<td style='background:{_mode_colors.get(mode or 'unknown', '')}'>{esc(mode or 'unknown')}</td>"
        f"<td><form method='post' action='/admin/history/usage/delete' style='margin:0'"
        " onsubmit=\"return confirm('삭제할까요?')\">"
        f"<input type='hidden' name='usage_id' value='{uid}'>"
        f"<button class='delbtn'>삭제</button></form></td></tr>"
        for uid, model, in_t, out_t, ts, cw, cr, mode in paged_rows
    ) or "<tr><td colspan=9 style='color:#888'>사용 기록이 없습니다.</td></tr>"

    return (_HIST_STYLE.format(title=f"고객 사용량 상세")
        + f"""<p style="font-size:13px">고객ID: <b>{esc(id)}</b> &nbsp;·&nbsp;
        <a href='/admin/chat-test?id={esc(id)}' class='viewbtn' style='padding:6px 12px'>채팅 보기</a></p>
        <div style="display:flex;gap:12px;margin:12px 0;flex-wrap:wrap">
         <div style="background:#f4f6f8;border-radius:8px;padding:12px 18px;text-align:center">
          <div style="font-size:22px;font-weight:bold;color:#1f3a5f">{cnt}</div><div style="font-size:12px;color:#666">호출 수</div></div>
         <div style="background:#f4f6f8;border-radius:8px;padding:12px 18px;text-align:center">
          <div style="font-size:22px;font-weight:bold;color:#1f3a5f">{in_total:,}</div><div style="font-size:12px;color:#666">입력 토큰</div></div>
         <div style="background:#f4f6f8;border-radius:8px;padding:12px 18px;text-align:center">
          <div style="font-size:22px;font-weight:bold;color:#1f3a5f">{out_total:,}</div><div style="font-size:12px;color:#666">출력 토큰</div></div>
         <div style="background:#eaf2ea;border-radius:8px;padding:12px 18px;text-align:center">
          <div style="font-size:22px;font-weight:bold;color:#1f3a5f">₩{cost_total * get_usd_to_krw():,.0f}</div>
          <div style="font-size:12px;color:#666">${cost_total:.4f}</div></div>
         <div style="background:#e8f5e9;border-radius:8px;padding:12px 18px;text-align:center">
          <div style="font-size:22px;font-weight:bold;color:#2e7d32">₩{mode_cost_map.get('rag', 0) * get_usd_to_krw():,.0f}</div>
          <div style="font-size:12px;color:#666">RAG 비용</div></div>
         <div style="background:#fff3e0;border-radius:8px;padding:12px 18px;text-align:center">
          <div style="font-size:22px;font-weight:bold;color:#e65100">₩{mode_cost_map.get('full', 0) * get_usd_to_krw():,.0f}</div>
          <div style="font-size:12px;color:#666">FULL 비용</div></div>
        </div>
        {u_nav}
        <table><tr><th>#</th><th>시각</th><th>모델</th><th>입력</th><th>출력</th><th>캐시W</th><th>캐시R</th><th>모드</th><th></th></tr>
        {trs}</table>{u_nav}
        <p><a href="/admin/history/usage">&larr; 전체 사용량</a></p>"""
        + _HIST_FOOTER)


@app.post("/admin/history/usage/delete")
async def hist_usage_delete(usage_id: int = Form(...)):
    con = db()
    con.execute("DELETE FROM usage WHERE id=?", (usage_id,))
    con.commit()
    con.close()
    return redirect_with_msg("/admin/history/usage", "사용량 기록 삭제 완료")


@app.post("/admin/history/usage/delete-all")
async def hist_usage_delete_all():
    auto_backup("사용량 전체 삭제")
    con = db()
    con.execute("DELETE FROM usage")
    con.commit()
    con.close()
    return redirect_with_msg("/admin/history/usage", "전체 사용량 삭제 완료")


@app.post("/admin/lead/delete")
async def admin_lead_delete(user_id: str = Form(...), phone: str = Form(...)):
    con = db()
    con.execute("DELETE FROM leads WHERE user_id=? AND phone=?", (user_id, phone))
    con.commit()
    con.close()
    return redirect_with_msg("/admin", "리드 삭제 완료")


@app.post("/admin/convo/delete-selected")
async def admin_convo_delete_selected(request: Request):
    form = await request.form()
    user_ids = form.getlist("user_ids")
    if user_ids:
        con = db()
        for uid in user_ids:
            con.execute("DELETE FROM messages WHERE user_id=?", (uid,))
            con.execute("DELETE FROM usage WHERE user_id=?", (uid,))
        con.commit()
        con.close()
    return redirect_with_msg("/admin", "대화 삭제 완료")


@app.post("/admin/convo/delete-all")
async def admin_convo_delete_all():
    auto_backup("상담 전체 삭제")
    con = db()
    con.execute("DELETE FROM messages")
    con.execute("DELETE FROM usage")
    con.commit()
    con.close()
    return redirect_with_msg("/admin", "전체 대화 삭제 완료")


@app.post("/admin/convo/delete")
async def admin_convo_delete(user_id: str = Form(...)):
    con = db()
    con.execute("DELETE FROM messages WHERE user_id=?", (user_id,))
    con.execute("DELETE FROM usage WHERE user_id=?", (user_id,))
    con.commit()
    con.close()
    return redirect_with_msg("/admin", "대화 삭제 완료")


@app.get("/admin/user", response_class=HTMLResponse)
async def admin_user(id: str):
    con = db()
    rows = con.execute(
        "SELECT role, content, priority, created_at FROM messages WHERE user_id=? ORDER BY id",
        (id,),
    ).fetchall()
    con.close()

    def esc(x):
        return _html.escape(str(x if x is not None else ""))

    def linkify_server(text):
        escaped = esc(text)
        return re.sub(
            r'(https?://[^\s<\)\]]+)',
            r'<a href="\1" target="_blank" style="color:#2456a6">\1</a>',
            escaped,
        )

    bubbles = ""
    for role, content, priority, ts in rows:
        side = "u" if role == "user" else "b"
        tag = " <span style='color:#c00;font-size:11px'>[중요]</span>" if priority == "high" else ""
        body = linkify_server(content) if side == "b" else esc(content)
        bubbles += (
            f"<div class='row {side}'><div class='bubble {side}'>{body}"
            f"<div class='meta'>{esc(ts)}{tag}</div></div></div>"
        )
    bubbles = bubbles or "<p style='color:#888'>대화 내역이 없습니다.</p>"

    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>상담 상세 — {esc(id)}</title>
<style>
 body{{font-family:sans-serif;max-width:640px;margin:24px auto;padding:0 16px;background:#b2c7da}}
 h3{{color:#1f3a5f}} a{{color:#2456a6}}
 .row{{display:flex;margin:6px 0}} .row.u{{justify-content:flex-end}}
 .bubble{{max-width:75%;padding:8px 12px;border-radius:12px;white-space:pre-wrap;line-height:1.5}}
 .bubble.u{{background:#fee500}} .bubble.b{{background:#fff}}
 .meta{{font-size:10px;color:#888;margin-top:4px}}
</style></head><body>
<p><a href="/admin">&larr; 목록으로</a></p>
<h3>{esc(get_chat_name(id)) + ' (' + esc(id) + ')' if get_chat_name(id) else esc(id)} 상담 내역</h3>
{bubbles}
{toast_html()}</body></html>"""


# ── 상담 품질 분석 (QA Analysis) ─────────────────────────────────

def _ensure_qa_analysis_tables():
    """QA 분석 테이블 자동 생성 (없을 때만)."""
    con = db()
    con.execute("""CREATE TABLE IF NOT EXISTS qa_analysis (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id TEXT NOT NULL,
        channel TEXT,
        customer_name TEXT,
        question TEXT NOT NULL,
        counselor_answer TEXT,
        bot_answer TEXT,
        similarity TEXT,
        similarity_reason TEXT,
        search_score REAL,
        route TEXT,
        cost_usd REAL DEFAULT 0,
        created_at TEXT DEFAULT (datetime('now','localtime'))
    )""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_qa_analysis_batch ON qa_analysis(batch_id)")
    con.execute("""CREATE TABLE IF NOT EXISTS qa_analysis_batch (
        batch_id TEXT PRIMARY KEY,
        filename TEXT,
        channel TEXT,
        total_pairs INTEGER DEFAULT 0,
        processed INTEGER DEFAULT 0,
        status TEXT DEFAULT 'pending',
        stats_json TEXT,
        pairs_json TEXT,
        created_at TEXT DEFAULT (datetime('now','localtime'))
    )""")
    # 마이그레이션: 기존 테이블에 새 컬럼 추가
    for col, default in [("pairs_json", "TEXT"), ("retry_total", "INTEGER DEFAULT 0"), ("retry_processed", "INTEGER DEFAULT 0")]:
        try:
            con.execute("SELECT %s FROM qa_analysis_batch LIMIT 1" % col)
        except sqlite3.OperationalError:
            con.execute("ALTER TABLE qa_analysis_batch ADD COLUMN %s %s" % (col, default))
    con.commit()
    con.close()


def parse_counselor_qa(csv_text: str) -> list:
    """CSV에서 고객 질문-상담사 답변 쌍을 추출.

    반환: [{"customer_name": str, "question": str, "answer": str, "channel": str}, ...]

    매칭 규칙:
    - 연속된 customer 발화는 하나의 질문으로 합침 (멀티턴 질문)
    - customer 뒤에 오는 첫 agent 발화(들)를 답변으로 합침
    - 봇 발화는 이미 _parse_chat_csv에서 제외됨
    """
    lines = _parse_chat_csv(csv_text)
    if not lines:
        return []

    # 채널 타입 감지 (헤더 기반)
    reader = csv.reader(io.StringIO(csv_text))
    header = next(reader)
    header_lower = [h.strip().lower().replace("\ufeff", "") for h in header]
    channel = "kakao" if ("채팅id" in header_lower or "채팅ID" in [h.strip() for h in header]) else "channeltalk"

    # 고객명 추출
    name_map = {}  # thread_id -> customer_name
    reader2 = csv.reader(io.StringIO(csv_text))
    header2 = next(reader2)
    if channel == "kakao":
        name_idx = next((i for i, h in enumerate(header_lower) if h == "고객명"), None)
        id_idx = next((i for i, h in enumerate(header_lower) if "채팅" in h and "id" in h), None)
        if name_idx is None or id_idx is None:
            return []
        for row in reader2:
            if len(row) > max(name_idx, id_idx):
                name_map.setdefault(row[id_idx].strip(), row[name_idx].strip())
    else:
        # 채널톡: 첫 번째 컬럼이 고객명
        for row in reader2:
            if len(row) > 0:
                name_map.setdefault(row[0].strip(), row[0].strip())

    # 스레드별 그룹핑
    from collections import OrderedDict
    threads = OrderedDict()
    for tid, stype, content in lines:
        threads.setdefault(tid, []).append((stype, content))

    pairs = []
    for tid, msgs in threads.items():
        customer_name = name_map.get(tid, tid)
        # 마스킹 적용 (mask 함수 존재 확인)
        try:
            customer_name = _ingest.mask(customer_name)
        except Exception:
            pass
        i = 0
        while i < len(msgs):
            # customer 발화 수집
            if msgs[i][0] != "customer":
                i += 1
                continue
            q_parts = []
            while i < len(msgs) and msgs[i][0] == "customer":
                q_parts.append(msgs[i][1])
                i += 1
            # 바로 뒤 agent 발화 수집
            a_parts = []
            while i < len(msgs) and msgs[i][0] == "agent":
                a_parts.append(msgs[i][1])
                i += 1
            if q_parts and a_parts:
                pairs.append({
                    "customer_name": customer_name,
                    "question": "\n".join(q_parts),
                    "answer": "\n".join(a_parts),
                    "channel": channel,
                })

    return pairs


def _answer_for_analysis(question: str) -> dict:
    """QA 분석용 챗봇 답변 생성. 부수효과(메시지/리드/긴급) 없음.
    반환: {"reply": str, "route": str, "search_score": float, "cost_usd": float}
    """
    retrieval_mode = get_setting("retrieval_mode", "rag")
    active_model = get_active_model()
    messages = [{"role": "user", "content": question}]
    route = "full"
    search_score = 0.0
    cost_usd = 0.0

    if retrieval_mode == "rag" and INDEX["matrix"] is not None:
        results = search_faq(question)
        search_score = results[0][0] if results else 0.0
        _rag_th = get_rag_threshold()
        _rag_top_k = get_rag_top_k()
        hits_above = [(s, fid, q, a, src) for s, fid, q, a, src in results if s >= _rag_th]

        if hits_above:
            route = "rag"
            knowledge_lines = []
            for s, fid, q, a, src in hits_above[:_rag_top_k]:
                tag = "[수동]" if src == "manual" else "[크롤링]"
                knowledge_lines.append(f"{tag} Q: {q}\nA: {a}\n(유사도: {s:.2f})")
            knowledge_text = "\n\n".join(knowledge_lines)
            static_prompt = load_rag_prompt()
            system_blocks = [
                {"type": "text", "text": static_prompt, "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": f"## 참고 지식 ({len(hits_above)}건)\n\n{knowledge_text}"},
            ]
        else:
            route = "fallback"
            static_prompt = load_rag_prompt()
            system_blocks = [
                {"type": "text", "text": static_prompt, "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": "## 참고 지식\n해당 질문과 관련된 FAQ가 없습니다. "
                 "\"해당 내용은 확인 후 안내드리겠습니다\"로 답하고 연락처를 요청하세요."},
            ]
    else:
        system_text = load_system_prompt().replace("{FAQ}", load_faq_text())
        system_blocks = [
            {"type": "text", "text": system_text, "cache_control": {"type": "ephemeral"}},
        ]

    try:
        resp = get_client().messages.create(
            model=active_model, max_tokens=1024,
            system=system_blocks,
            messages=messages,
        )
        text_blocks = [b.text for b in resp.content if getattr(b, "type", None) == "text"]
        raw = text_blocks[0].strip() if text_blocks else ""
        reply, _, _ = _parse_llm_json(raw)
        cost_usd = calc_cost(
            active_model, resp.usage.input_tokens, resp.usage.output_tokens,
            getattr(resp.usage, "cache_creation_input_tokens", 0),
            getattr(resp.usage, "cache_read_input_tokens", 0))
        save_usage("_qa_analysis", active_model,
            resp.usage.input_tokens, resp.usage.output_tokens,
            getattr(resp.usage, "cache_creation_input_tokens", 0),
            getattr(resp.usage, "cache_read_input_tokens", 0),
            retrieval_mode="qa_analysis")
    except Exception as e:
        reply = f"[오류] {e}"
        route = "error"

    return {"reply": reply, "route": route, "search_score": search_score, "cost_usd": cost_usd}


SIMILARITY_PROMPT = """두 답변의 내용이 실질적으로 같은 안내를 하는지 판단하세요.

## 판단 기준
- "same": 핵심 정보(가격, 정책, 절차, 연락처 등)가 동일하고 결론이 같다
- "similar": 핵심 정보는 대체로 같지만, 일부 세부사항(표현 방식, 부가 안내)이 다르다
- "different": 핵심 정보나 결론이 다르다 (예: 다른 가격, 다른 정책, 다른 절차 안내)

## 주의
- 말투, 어조, 인사말 차이는 무시하세요
- "확인 후 안내드리겠습니다" 같은 회피 답변은 구체적 답변과 "different"로 판단하세요
- 연락처 요청 여부 차이만으로는 "different"로 판단하지 마세요

## 상담사 답변
{counselor_answer}

## 챗봇 답변
{bot_answer}

## 출력 (JSON만, 다른 텍스트 없이)
{{"similarity": "same|similar|different", "reason": "판단 이유 1줄"}}"""


def _judge_similarity(counselor_answer: str, bot_answer: str):
    """유사성 판단. (similarity, reason, cost_usd) 반환."""
    active_model = get_active_model()
    prompt = SIMILARITY_PROMPT.format(
        counselor_answer=counselor_answer,
        bot_answer=bot_answer
    )
    try:
        resp = get_client().messages.create(
            model=active_model, max_tokens=200,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = resp.content[0].text.strip()
        m = re.search(r'\{.*\}', raw, re.DOTALL)
        data = json.loads(m.group()) if m else {}
        similarity = data.get("similarity", "different")
        reason = data.get("reason", "")
        cost = calc_cost(
            active_model, resp.usage.input_tokens, resp.usage.output_tokens,
            getattr(resp.usage, "cache_creation_input_tokens", 0),
            getattr(resp.usage, "cache_read_input_tokens", 0))
        save_usage("_qa_analysis", active_model,
            resp.usage.input_tokens, resp.usage.output_tokens,
            getattr(resp.usage, "cache_creation_input_tokens", 0),
            getattr(resp.usage, "cache_read_input_tokens", 0),
            retrieval_mode="qa_analysis_judge")
        return similarity, reason, cost
    except Exception as e:
        return "error", str(e), 0.0


def _process_single_pair(batch_id, pair):
    """단일 QA 쌍 처리. 각 worker 스레드에서 호출. DB 쓰기 없이 결과만 반환."""
    bot_result = _answer_for_analysis(pair["question"])
    similarity, reason, judge_cost = _judge_similarity(
        pair["answer"], bot_result["reply"]
    )
    item_cost = bot_result["cost_usd"] + judge_cost
    return {
        "customer_name": pair["customer_name"],
        "question": pair["question"],
        "channel": pair.get("channel", ""),
        "counselor_answer": pair["answer"],
        "bot_answer": bot_result["reply"],
        "similarity": similarity,
        "reason": reason,
        "search_score": bot_result["search_score"],
        "route": bot_result["route"],
        "cost_usd": item_cost,
    }


def _run_qa_batch(batch_id, pairs, start_index=0):
    """백그라운드에서 QA 배치 분석 실행.

    Args:
        batch_id: 배치 ID
        pairs: 전체 QA 쌍 리스트
        start_index: 이어가기 시 시작 위치 (이미 처리된 건수)
    """
    MAX_WORKERS = 5
    stats = {"same": 0, "similar": 0, "different": 0, "error": 0}
    total_cost = 0.0
    processed = start_index
    total = len(pairs)
    t0 = time.time()

    # 이어가기 시: 기존 통계 로드
    if start_index > 0:
        con = db()
        existing = con.execute(
            "SELECT similarity, cost_usd FROM qa_analysis WHERE batch_id=?",
            (batch_id,)
        ).fetchall()
        con.close()
        for sim, cost in existing:
            stats[sim] = stats.get(sim, 0) + 1
            total_cost += (cost or 0.0)

    remaining_pairs = pairs[start_index:]

    try:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            CHUNK_SIZE = MAX_WORKERS * 2  # 10건씩 제출

            for chunk_start in range(0, len(remaining_pairs), CHUNK_SIZE):
                # 중지 체크
                with _QA_LOCK:
                    if _QA_STOP_FLAGS.get(batch_id, False):
                        break

                chunk = remaining_pairs[chunk_start:chunk_start + CHUNK_SIZE]
                futures = {
                    executor.submit(_process_single_pair, batch_id, pair): pair
                    for pair in chunk
                }

                for future in as_completed(futures):
                    # 매 건 완료 시 중지 체크
                    with _QA_LOCK:
                        if _QA_STOP_FLAGS.get(batch_id, False):
                            for f in futures:
                                f.cancel()
                            break

                    try:
                        result = future.result()
                    except Exception as e:
                        print("[QA분석] pair 처리 오류: %s" % e)
                        result = {
                            "customer_name": futures[future].get("customer_name", ""),
                            "question": futures[future].get("question", ""),
                            "channel": futures[future].get("channel", ""),
                            "counselor_answer": futures[future].get("answer", ""),
                            "bot_answer": "[오류] %s" % e,
                            "similarity": "error",
                            "reason": str(e),
                            "search_score": 0.0,
                            "route": "error",
                            "cost_usd": 0.0,
                        }

                    # DB 저장 (직렬 — 메인 루프 스레드에서만)
                    processed += 1
                    stats[result["similarity"]] = stats.get(result["similarity"], 0) + 1
                    total_cost += result["cost_usd"]

                    con = db()
                    con.execute(
                        "INSERT INTO qa_analysis (batch_id, channel, customer_name, question, "
                        "counselor_answer, bot_answer, similarity, similarity_reason, "
                        "search_score, route, cost_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (batch_id, result["channel"], result["customer_name"],
                         result["question"], result["counselor_answer"],
                         result["bot_answer"], result["similarity"], result["reason"],
                         result["search_score"], result["route"], result["cost_usd"]))
                    con.execute(
                        "UPDATE qa_analysis_batch SET processed=? WHERE batch_id=?",
                        (processed, batch_id))
                    con.commit()
                    con.close()

                else:
                    # for-else: break 없이 정상 완료 → 다음 chunk로
                    continue
                break  # inner for가 break된 경우 outer for도 break

    except Exception as e:
        print("[QA분석] 배치 오류: %s" % e)

    # 최종 상태 결정
    with _QA_LOCK:
        stopped = _QA_STOP_FLAGS.pop(batch_id, False)
        _QA_ACTIVE_THREADS.pop(batch_id, None)

    if stopped:
        final_status = "stopped"
    elif processed >= total:
        final_status = "done"
    else:
        final_status = "error"

    # 통계 저장
    match_rate = (stats["same"] + stats["similar"]) / total * 100 if total else 0
    stats_summary = {
        "same": stats["same"],
        "similar": stats["similar"],
        "different": stats["different"],
        "error": stats["error"],
        "total": total,
        "match_rate": round(match_rate, 1),
        "total_cost_usd": round(total_cost, 4),
        "elapsed_sec": round(time.time() - t0, 1),
    }
    con = db()
    con.execute(
        "UPDATE qa_analysis_batch SET status=?, processed=?, stats_json=? WHERE batch_id=?",
        (final_status, processed, json.dumps(stats_summary, ensure_ascii=False), batch_id))
    con.commit()
    con.close()
    print("[QA분석] batch=%s %s: %s" % (batch_id, final_status, stats_summary))


@app.get("/admin/qa-analysis", response_class=HTMLResponse)
async def admin_qa_analysis(request: Request, page: int = Query(1), search: str = Query("")):
    """상담 품질 분석 -- 업로드 폼 + 배치 목록."""
    _ensure_qa_analysis_tables()
    def esc(x):
        return _html.escape(str(x)) if x else ""

    con = db()
    if search.strip():
        batches = con.execute(
            "SELECT batch_id, filename, channel, total_pairs, processed, status, stats_json, created_at "
            "FROM qa_analysis_batch WHERE filename LIKE ? ORDER BY created_at DESC",
            (f"%{search.strip()}%",)
        ).fetchall()
    else:
        batches = con.execute(
            "SELECT batch_id, filename, channel, total_pairs, processed, status, stats_json, created_at "
            "FROM qa_analysis_batch ORDER BY created_at DESC"
        ).fetchall()
    con.close()
    paged_batches, batch_nav = paginate(batches, page, base_url=f"/admin/qa-analysis?search={quote_plus(search)}")

    batch_rows = ""
    for b in paged_batches:
        bid, fname, ch, total, proc, status, stats_json, created = b
        status_label = {"pending": "대기", "running": "진행중 (%d/%d)" % (proc, total),
                        "done": "완료", "error": "오류",
                        "stopped": "중지됨 (%d/%d)" % (proc, total)}.get(status, status)
        status_color = {"pending": "#888", "running": "#2980b9",
                        "done": "#27ae60", "error": "#c0392b",
                        "stopped": "#e67e22"}.get(status, "#333")

        # 액션 버튼
        actions = ""
        if status == "running":
            link = '<a href="/admin/qa-analysis/result/%s">%s</a>' % (esc(bid), esc(bid))
            actions = (
                '<form action="/admin/qa-analysis/stop/%s" method="post" style="display:inline">'
                '<button type="submit" class="btn-sm" style="background:#c0392b;color:#fff;border:none;'
                'border-radius:4px;padding:3px 10px;cursor:pointer;font-size:12px">'
                '중지</button></form>' % esc(bid)
            )
        elif status == "stopped":
            link = '<a href="/admin/qa-analysis/result/%s">%s</a>' % (esc(bid), esc(bid))
            actions = (
                '<form action="/admin/qa-analysis/resume/%s" method="post" style="display:inline">'
                '<button type="submit" class="btn-sm" style="background:#27ae60;color:#fff;border:none;'
                'border-radius:4px;padding:3px 10px;cursor:pointer;font-size:12px">'
                '이어가기</button></form>' % esc(bid)
            )
        elif status == "done":
            link = '<a href="/admin/qa-analysis/result/%s">%s</a>' % (esc(bid), esc(bid))
        else:
            link = esc(bid)

        # 삭제 버튼 (running 아닌 경우만)
        if status != "running":
            actions += (
                ' <form action="/admin/qa-analysis/delete/%s" method="post" style="display:inline">'
                '<button type="submit" class="btn-sm" style="background:#888;color:#fff;border:none;'
                'border-radius:4px;padding:3px 10px;cursor:pointer;font-size:12px"'
                ' onclick="return confirm(\'이 분석 결과를 삭제할까요?\')">삭제</button></form>' % esc(bid)
            )

        batch_rows += (
            "<tr><td>%s</td><td>%s</td><td>%s</td>"
            "<td>%d</td><td style='color:%s;font-weight:bold'>%s</td>"
            "<td>%s</td><td>%s</td></tr>"
            % (link, esc(fname), esc(ch or '-'), total, status_color, status_label, esc(created), actions)
        )

    if not batch_rows:
        batch_rows = '<tr><td colspan="7" style="text-align:center;color:#888">분석 이력이 없습니다</td></tr>'

    qa_search_form = _search_form("/admin/qa-analysis", search, "파일명 검색")
    usd_to_krw_val = get_setting("usd_to_krw", str(_DEFAULT_USD_TO_KRW))

    page_html = """<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>상담 품질 분석</title>
<style>
 body{font-family:sans-serif;max-width:960px;margin:24px auto;padding:0 16px;background:#f4f6f8}
 h2{color:#1f3a5f} a{color:#2456a6}
 table{border-collapse:collapse;width:100%%;margin-top:12px;font-size:14px}
 th,td{border:1px solid #dde3e9;padding:7px 9px;text-align:left}
 th{background:#1f3a5f;color:#fff} tr:nth-child(even) td{background:#f7f9fb}
 .upload-box{background:#fff;border:2px dashed #aab;border-radius:10px;padding:24px;margin:16px 0;text-align:center}
 .upload-box input[type=file]{margin:8px 0}
 .btn{background:#1f3a5f;color:#fff;border:none;border-radius:6px;padding:8px 20px;cursor:pointer;font-size:14px}
 .btn:hover{background:#2a4f7f}
 .info{color:#666;font-size:13px;margin-top:8px}
</style></head><body>
<h2>상담 품질 분석</h2>
%s
<p class="info">상담사 CSV를 업로드하면 챗봇 답변과 비교하여 품질을 분석합니다.</p>

<form action="/admin/qa-analysis/run" method="post" enctype="multipart/form-data" id="qaForm">
<div class="upload-box">
  <p><strong>상담 CSV 업로드</strong></p>
  <input type="file" name="file" accept=".csv" id="csvFile" required>
  <br>
  <button type="submit" class="btn" id="submitBtn">분석 시작</button>
  <p class="info">지원 형식: 카카오 상담톡 CSV, 채널톡 CSV</p>
  <p class="info" id="costEstimate" style="display:none"></p>
</div>
</form>

<h3>이전 분석 결과</h3>
%s
%s
<table>
<tr><th>배치 ID</th><th>파일명</th><th>채널</th><th>QA쌍</th><th>상태</th><th>일시</th><th>액션</th></tr>
%s
</table>
%s

<script>
document.getElementById('csvFile').addEventListener('change', function(e) {
  var file = e.target.files[0];
  if (!file) return;
  var reader = new FileReader();
  reader.onload = function(ev) {
    var text = ev.target.result;
    var lineCount = text.split('\\n').filter(function(l){return l.trim().length > 0}).length - 1;
    var estPairs = Math.max(1, Math.floor(lineCount / 3));
    var costPerPair = 0.0034;
    var krw = parseFloat('%s');
    var totalUsd = (estPairs * costPerPair).toFixed(4);
    var totalKrw = Math.round(estPairs * costPerPair * krw);
    var el = document.getElementById('costEstimate');
    el.textContent = '예상: 약 ' + estPairs + '쌍, 비용 약 \\u20a9' + totalKrw + ' ($' + totalUsd + ')';
    el.style.display = 'block';
  };
  reader.readAsText(file);
});
document.getElementById('qaForm').addEventListener('submit', function(e) {
  var estEl = document.getElementById('costEstimate');
  if (estEl.style.display !== 'none' && estEl.textContent) {
    if (!confirm(estEl.textContent + '\\n진행할까요?')) {
      e.preventDefault();
      return false;
    }
  }
  document.getElementById('submitBtn').disabled = true;
  document.getElementById('submitBtn').textContent = '분석 중...';
});
</script>
%s</body></html>""" % (_admin_nav('analysis'), qa_search_form, batch_nav, batch_rows, batch_nav, usd_to_krw_val, toast_html())
    return page_html


@app.post("/admin/qa-analysis/run")
async def admin_qa_analysis_run(file: UploadFile = File(...)):
    """상담 품질 분석 시작 — 백그라운드 실행 후 즉시 리다이렉트."""
    import uuid

    _ensure_qa_analysis_tables()
    content = await file.read()
    text = content.decode("utf-8-sig")
    batch_id = uuid.uuid4().hex[:12]
    filename = file.filename or "unknown.csv"

    # 1. QA 쌍 추출 (동기, 빠름)
    pairs = parse_counselor_qa(text)
    if not pairs:
        con = db()
        con.execute(
            "INSERT INTO qa_analysis_batch (batch_id, filename, total_pairs, status) "
            "VALUES (?,?,0,'error')",
            (batch_id, filename))
        con.commit()
        con.close()
        return redirect_with_msg("/admin/qa-analysis",
            "QA 쌍을 추출할 수 없습니다. CSV 형식을 확인하세요.", "error")

    channel = pairs[0]["channel"]

    # 2. 배치 등록 (pairs_json 포함)
    con = db()
    con.execute(
        "INSERT INTO qa_analysis_batch "
        "(batch_id, filename, channel, total_pairs, status, pairs_json) "
        "VALUES (?,?,?,?,?,?)",
        (batch_id, filename, channel, len(pairs), "running",
         json.dumps(pairs, ensure_ascii=False)))
    con.commit()
    con.close()

    # 3. 백그라운드 스레드 시작
    t = threading.Thread(
        target=_run_qa_batch,
        args=(batch_id, pairs),
        daemon=True
    )
    with _QA_LOCK:
        _QA_ACTIVE_THREADS[batch_id] = t
    t.start()

    # 4. 즉시 리다이렉트
    return redirect_with_msg(
        "/admin/qa-analysis/result/%s" % batch_id,
        "분석 시작 (%d건). 백그라운드에서 진행됩니다." % len(pairs))


@app.post("/admin/qa-analysis/stop/{batch_id}")
async def admin_qa_analysis_stop(batch_id: str):
    """진행 중인 QA 분석 중지."""
    with _QA_LOCK:
        if batch_id in _QA_ACTIVE_THREADS:
            _QA_STOP_FLAGS[batch_id] = True
            return redirect_with_msg(
                "/admin/qa-analysis/result/%s" % batch_id,
                "중지 요청을 보냈습니다. 현재 처리 중인 건 완료 후 멈춥니다.")
    return redirect_with_msg(
        "/admin/qa-analysis/result/%s" % batch_id,
        "실행 중인 분석이 없습니다.", "error")


@app.post("/admin/qa-analysis/resume/{batch_id}")
async def admin_qa_analysis_resume(batch_id: str):
    """중지/오류 배치 이어가기."""
    _ensure_qa_analysis_tables()

    # 이중 실행 방지
    with _QA_LOCK:
        if batch_id in _QA_ACTIVE_THREADS:
            return redirect_with_msg(
                "/admin/qa-analysis/result/%s" % batch_id,
                "이미 실행 중입니다.", "error")

    con = db()
    batch = con.execute(
        "SELECT status, pairs_json, processed, total_pairs "
        "FROM qa_analysis_batch WHERE batch_id=?", (batch_id,)
    ).fetchone()

    if not batch:
        con.close()
        return redirect_with_msg("/admin/qa-analysis",
            "배치를 찾을 수 없습니다.", "error")

    status, pairs_json, processed, total_pairs = batch

    if status not in ("stopped", "error"):
        con.close()
        return redirect_with_msg(
            "/admin/qa-analysis/result/%s" % batch_id,
            "이어가기 불가 (상태: %s)" % status, "error")

    if not pairs_json:
        con.close()
        return redirect_with_msg(
            "/admin/qa-analysis/result/%s" % batch_id,
            "원본 데이터가 없어 이어가기 불가합니다. 오류 건은 개별 재분석으로 처리하세요.", "error")

    pairs = json.loads(pairs_json)

    # 이미 처리된 건수 = qa_analysis 테이블의 해당 batch 행 수
    already_done = con.execute(
        "SELECT COUNT(*) FROM qa_analysis WHERE batch_id=?", (batch_id,)
    ).fetchone()[0]

    # status -> running
    con.execute(
        "UPDATE qa_analysis_batch SET status='running' WHERE batch_id=?",
        (batch_id,))
    con.commit()
    con.close()

    remaining = total_pairs - already_done
    if remaining <= 0:
        con = db()
        con.execute(
            "UPDATE qa_analysis_batch SET status='done' WHERE batch_id=?",
            (batch_id,))
        con.commit()
        con.close()
        return redirect_with_msg(
            "/admin/qa-analysis/result/%s" % batch_id,
            "모든 건이 이미 처리되었습니다.")

    # 백그라운드 스레드 시작
    t = threading.Thread(
        target=_run_qa_batch,
        args=(batch_id, pairs, already_done),
        daemon=True
    )
    with _QA_LOCK:
        _QA_STOP_FLAGS.pop(batch_id, None)  # 이전 중지 플래그 제거
        _QA_ACTIVE_THREADS[batch_id] = t
    t.start()

    return redirect_with_msg(
        "/admin/qa-analysis/result/%s" % batch_id,
        "이어가기 시작 (잔여 %d건)" % remaining)


@app.get("/admin/qa-analysis/status/{batch_id}")
async def admin_qa_analysis_status(batch_id: str):
    """진행 상황 JSON 반환 (JS polling용)."""
    _ensure_qa_analysis_tables()
    con = db()
    batch = con.execute(
        "SELECT total_pairs, processed, status, stats_json, retry_total, retry_processed "
        "FROM qa_analysis_batch WHERE batch_id=?", (batch_id,)
    ).fetchone()
    con.close()

    if not batch:
        return {"error": "not_found"}

    total, processed, status, stats_json, retry_total, retry_processed = batch

    # 재분석 진행 중이면 retry 진행 정보 반환 (메모리 우선, DB 폴백)
    retry_info = _QA_RETRY_PROGRESS.get(batch_id)
    if status == "running" and (retry_info or (retry_total and retry_total > 0)):
        r_total = retry_info["total"] if retry_info else (retry_total or 0)
        r_done = retry_info["done"] if retry_info else (retry_processed or 0)
        pct = round(r_done / r_total * 100, 1) if r_total else 0
        return {
            "batch_id": batch_id,
            "total": r_total,
            "processed": r_done,
            "status": status,
            "percent": pct,
            "mode": "retry",
        }

    pct = round(processed / total * 100, 1) if total else 0

    result = {
        "batch_id": batch_id,
        "total": total,
        "processed": processed,
        "status": status,
        "percent": pct,
    }

    if stats_json and status in ("done", "stopped", "error"):
        try:
            result["stats"] = json.loads(stats_json)
        except (json.JSONDecodeError, TypeError):
            pass

    return result


@app.get("/admin/qa-analysis/result/{batch_id}", response_class=HTMLResponse)
async def admin_qa_analysis_result(batch_id: str, request: Request, filter: str = Query("all")):
    """상담 품질 분석 결과 조회."""
    _ensure_qa_analysis_tables()
    def esc(x):
        return _html.escape(str(x)) if x else ""

    con = db()
    batch = con.execute(
        "SELECT filename, channel, total_pairs, processed, status, stats_json, created_at, "
        "retry_total, retry_processed "
        "FROM qa_analysis_batch WHERE batch_id=?", (batch_id,)
    ).fetchone()
    if not batch:
        con.close()
        return redirect_with_msg("/admin/qa-analysis", "배치를 찾을 수 없습니다.", "error")

    filename, channel, total_pairs, processed_count, status, stats_json, created_at, \
        db_retry_total, db_retry_processed = batch

    # 필터 적용
    if filter != "all":
        rows = con.execute(
            "SELECT id, customer_name, question, counselor_answer, bot_answer, similarity, "
            "similarity_reason, search_score, route, cost_usd "
            "FROM qa_analysis WHERE batch_id=? AND similarity=? ORDER BY id",
            (batch_id, filter)
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT id, customer_name, question, counselor_answer, bot_answer, similarity, "
            "similarity_reason, search_score, route, cost_usd "
            "FROM qa_analysis WHERE batch_id=? ORDER BY id",
            (batch_id,)
        ).fetchall()
    con.close()

    # 통계
    if stats_json:
        try:
            sj = json.loads(stats_json)
            same_cnt = sj.get("same", 0)
            similar_cnt = sj.get("similar", 0)
            diff_cnt = sj.get("different", 0)
            err_cnt = sj.get("error", 0)
            match_rate = sj.get("match_rate", 0)
            total_cost_usd = sj.get("total_cost_usd", 0)
        except (json.JSONDecodeError, TypeError):
            same_cnt = similar_cnt = diff_cnt = err_cnt = 0
            match_rate = total_cost_usd = 0
    else:
        same_cnt = similar_cnt = diff_cnt = err_cnt = 0
        match_rate = total_cost_usd = 0

    krw_rate = float(get_setting("usd_to_krw", str(_DEFAULT_USD_TO_KRW)))
    total_cost_krw = round(total_cost_usd * krw_rate)
    all_count = total_pairs

    # 색상 매핑
    sim_colors = {"same": "#d4edda", "similar": "#fff3cd", "different": "#f8d7da", "error": "#e2e3e5"}
    sim_labels = {"same": "같다", "similar": "비슷하다", "different": "다르다", "error": "오류"}

    # 결과 테이블 행 생성
    result_rows = ""
    for idx, r in enumerate(rows, 1):
        qa_id, cname, question, c_answer, b_answer, sim, sim_reason, score, route, cost = r
        bg = sim_colors.get(sim, "#fff")
        score_val = score if score is not None else 0.0
        # 오류 건에만 재분석 버튼 표시
        if sim == "error":
            action_cell = (
                '<form action="/admin/qa-analysis/retry/%s" method="post" style="display:inline">'
                '<input type="hidden" name="qa_id" value="%d">'
                '<button type="submit" style="background:#e67e22;color:#fff;border:none;'
                'border-radius:4px;padding:3px 10px;cursor:pointer;font-size:12px">'
                '재분석</button></form>' % (esc(batch_id), qa_id)
            )
        else:
            action_cell = ""
        result_rows += (
            "<tr style='background:%s'>"
            "<td>%d</td>"
            "<td>%s</td>"
            "<td><div class='cell-text'>%s</div></td>"
            "<td><div class='cell-text'>%s</div></td>"
            "<td><div class='cell-text'>%s</div></td>"
            "<td><strong>%s</strong></td>"
            "<td>%s</td>"
            "<td>%.2f</td>"
            "<td>%s</td>"
            "<td>%s</td>"
            "</tr>" % (bg, idx, esc(cname), esc(question), esc(c_answer), esc(b_answer),
                       esc(sim_labels.get(sim, sim)), esc(sim_reason), score_val, esc(route),
                       action_cell)
        )

    if not result_rows:
        result_rows = '<tr><td colspan="10" style="text-align:center;color:#888">결과가 없습니다</td></tr>'

    # 필터 버튼
    def fbtn(label, val, count):
        active = "font-weight:bold;background:#1f3a5f;color:#fff" if filter == val else ""
        return '<a href="/admin/qa-analysis/result/%s?filter=%s" class="fbtn" style="%s">%s (%d)</a>' % (
            esc(batch_id), val, active, label, count)

    filter_html = (
        fbtn("전체", "all", all_count) + " " +
        fbtn("같다", "same", same_cnt) + " " +
        fbtn("비슷하다", "similar", similar_cnt) + " " +
        fbtn("다르다", "different", diff_cnt) + " " +
        fbtn("오류", "error", err_cnt)
    )

    same_pct = round(same_cnt / all_count * 100, 1) if all_count else 0
    similar_pct = round(similar_cnt / all_count * 100, 1) if all_count else 0
    diff_pct = round(diff_cnt / all_count * 100, 1) if all_count else 0

    # 상태별 배너 (진행중 / 중지됨)
    status_banner = ""
    if status == "running":
        retry_info = _QA_RETRY_PROGRESS.get(batch_id)
        _db_retry = (db_retry_total or 0) > 0
        if retry_info:
            _prog_done = retry_info["done"]
            _prog_total = retry_info["total"]
            _prog_label = "오류 재분석 중..."
        elif _db_retry:
            _prog_done = db_retry_processed or 0
            _prog_total = db_retry_total
            _prog_label = "오류 재분석 중..."
        else:
            _prog_done = processed_count
            _prog_total = total_pairs
            _prog_label = "분석 진행중..."
        pct = round(_prog_done / _prog_total * 100, 1) if _prog_total else 0
        status_banner = (
            '<div id="progressArea" style="margin:16px 0;padding:16px;background:#fff;border-radius:8px;'
            'box-shadow:0 1px 4px rgba(0,0,0,.08)">'
            '<div style="display:flex;align-items:center;gap:12px;margin-bottom:8px">'
            '<strong>%s</strong>'
            '<span id="progressText">%d / %d</span>'
            '<form action="/admin/qa-analysis/stop/%s" method="post" style="margin-left:auto">'
            '<button type="submit" class="btn"'
            ' style="background:#c0392b;color:#fff;border:none;border-radius:6px;padding:8px 20px;cursor:pointer"'
            ' onclick="return confirm(\'분석을 중지할까요?\')">'
            '중지</button></form></div>'
            '<div style="background:#e0e0e0;border-radius:4px;height:24px;overflow:hidden">'
            '<div id="progressBar" style="background:#2980b9;height:100%%;width:%.1f%%;'
            'transition:width 0.5s;border-radius:4px;display:flex;align-items:center;'
            'justify-content:center;color:#fff;font-size:12px;font-weight:bold">'
            '%.1f%%</div></div></div>'
            '<script>'
            '(function(){'
            'var pollInterval=setInterval(function(){'
            'fetch("/admin/qa-analysis/status/%s")'
            '.then(function(r){return r.json();})'
            '.then(function(d){'
            'var pct=d.percent||0;'
            'document.getElementById("progressText").textContent=d.processed+" / "+d.total;'
            'var bar=document.getElementById("progressBar");'
            'bar.style.width=pct+"%%";'
            'bar.textContent=pct.toFixed(1)+"%%";'
            'if(d.status!=="running"){'
            'clearInterval(pollInterval);'
            'setTimeout(function(){location.reload();},1000);}'
            '}).catch(function(){});'
            '},5000);'
            '})();'
            '</script>'
        ) % (_prog_label, _prog_done, _prog_total, esc(batch_id), pct, pct, esc(batch_id))
    elif status == "stopped":
        remaining = total_pairs - processed_count
        status_banner = (
            '<div style="margin:16px 0;padding:16px;background:#fff3cd;border-radius:8px;'
            'border:1px solid #ffc107">'
            '<strong>분석 중지됨</strong> (%d / %d 처리완료)'
            '<form action="/admin/qa-analysis/resume/%s" method="post" style="display:inline;margin-left:12px">'
            '<button type="submit" class="btn" style="background:#27ae60;color:#fff;border:none;'
            'border-radius:6px;padding:8px 20px;cursor:pointer">'
            '이어가기 (잔여 %d건)</button></form></div>'
        ) % (processed_count, total_pairs, esc(batch_id), remaining)

    # 오류 전체 재분석 버튼 (err_cnt > 0이고 running 아닐 때만)
    bulk_retry_html = ""
    if err_cnt > 0 and status != "running":
        bulk_retry_html = (
            '&nbsp;&nbsp;'
            '<form action="/admin/qa-analysis/retry-errors/%s" method="post" style="display:inline">'
            '<button type="submit" class="dl-btn" style="background:#e67e22"'
            ' onclick="return confirm(\'오류 %d건을 재분석할까요?\')">'
            '오류 전체 재분석 (%d건)</button></form>'
        ) % (esc(batch_id), err_cnt, err_cnt)

    page_html = """<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>품질 분석 결과 - %s</title>
<style>
 body{font-family:sans-serif;max-width:1200px;margin:24px auto;padding:0 16px;background:#f4f6f8}
 h2{color:#1f3a5f} a{color:#2456a6}
 .stats{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}
 .stat-card{background:#fff;border-radius:8px;padding:14px 18px;box-shadow:0 1px 4px rgba(0,0,0,.08);min-width:120px;text-align:center}
 .stat-card .n{font-size:24px;font-weight:bold;color:#1f3a5f}
 .stat-card .l{font-size:12px;color:#666;margin-top:4px}
 .stat-card.green .n{color:#27ae60} .stat-card.yellow .n{color:#f39c12} .stat-card.red .n{color:#c0392b}
 table{border-collapse:collapse;width:100%%;margin-top:12px;font-size:13px}
 th,td{border:1px solid #dde3e9;padding:6px 8px;text-align:left;vertical-align:top}
 th{background:#1f3a5f;color:#fff;position:sticky;top:0}
 .cell-text{max-height:120px;overflow-y:auto;white-space:pre-wrap;word-break:break-word}
 .fbtn{display:inline-block;padding:6px 14px;border-radius:6px;text-decoration:none;margin:2px;
   background:#e8ecf1;color:#333;font-size:13px}
 .fbtn:hover{background:#cdd5e0}
 .dl-btn{background:#27ae60;color:#fff;border:none;border-radius:6px;padding:8px 16px;cursor:pointer;
   font-size:13px;text-decoration:none;display:inline-block;margin:8px 0}
 .dl-btn:hover{background:#219a52}
 .nav{margin:12px 0}
</style></head><body>
<div class="nav">
  <a href="/admin/qa-analysis">&larr; 분석 목록</a> &nbsp;|&nbsp; <a href="/admin">&larr; 대시보드</a>
</div>
<h2>품질 분석 결과 &mdash; %s</h2>
<p style="color:#666;font-size:13px">배치: %s | 채널: %s | %s</p>

%s

<div class="stats">
  <div class="stat-card"><div class="n">%d</div><div class="l">총 QA쌍</div></div>
  <div class="stat-card green"><div class="n">%d <small>(%.1f%%)</small></div><div class="l">같다</div></div>
  <div class="stat-card yellow"><div class="n">%d <small>(%.1f%%)</small></div><div class="l">비슷하다</div></div>
  <div class="stat-card red"><div class="n">%d <small>(%.1f%%)</small></div><div class="l">다르다</div></div>
  <div class="stat-card" style="border-left:3px solid #888"><div class="n" style="color:#888">%d</div><div class="l">오류</div></div>
  <div class="stat-card"><div class="n">%s%%</div><div class="l">일치율</div></div>
  <div class="stat-card"><div class="n">\u20a9%s <small>($%.4f)</small></div><div class="l">총 비용</div></div>
</div>

<div>
  %s
  &nbsp;&nbsp;
  <a href="/admin/qa-analysis/result/%s/csv" class="dl-btn">CSV 다운로드</a>
  %s
</div>

<table>
<tr><th>#</th><th>고객명</th><th style="min-width:150px">질문</th><th style="min-width:150px">상담사 답변</th>
<th style="min-width:150px">챗봇 답변</th><th>유사성</th><th>사유</th><th>RAG점수</th><th>경로</th><th>액션</th></tr>
%s
</table>

%s</body></html>""" % (
        esc(filename), esc(filename), esc(batch_id), esc(channel or '-'), esc(created_at),
        status_banner,
        all_count,
        same_cnt, same_pct,
        similar_cnt, similar_pct,
        diff_cnt, diff_pct,
        err_cnt,
        match_rate,
        "{:,}".format(total_cost_krw), total_cost_usd,
        filter_html,
        esc(batch_id),
        bulk_retry_html,
        result_rows,
        toast_html()
    )
    return page_html


@app.get("/admin/qa-analysis/result/{batch_id}/csv")
async def admin_qa_analysis_csv(batch_id: str):
    """품질 분석 결과 CSV 다운로드 (BOM + UTF-8)."""
    _ensure_qa_analysis_tables()
    con = db()
    batch = con.execute(
        "SELECT filename FROM qa_analysis_batch WHERE batch_id=?", (batch_id,)
    ).fetchone()
    rows = con.execute(
        "SELECT customer_name, question, counselor_answer, bot_answer, similarity, "
        "similarity_reason, search_score, route, cost_usd "
        "FROM qa_analysis WHERE batch_id=? ORDER BY id",
        (batch_id,)
    ).fetchall()
    con.close()

    if not batch:
        return redirect_with_msg("/admin/qa-analysis", "배치를 찾을 수 없습니다.", "error")

    output = io.StringIO()
    # BOM for Excel compatibility
    output.write("\ufeff")
    writer = csv.writer(output)
    writer.writerow(["번호", "고객명", "질문", "상담사답변", "챗봇답변", "유사성", "사유", "RAG점수", "경로", "비용(USD)"])
    for idx, r in enumerate(rows, 1):
        cname, question, c_answer, b_answer, sim, reason, score, route, cost = r
        sim_label = {"same": "같다", "similar": "비슷하다", "different": "다르다", "error": "오류"}.get(sim, sim)
        score_str = "%.2f" % score if score is not None else ""
        cost_str = "%.4f" % cost if cost is not None else ""
        writer.writerow([idx, cname or "", question or "", c_answer or "", b_answer or "",
                         sim_label, reason or "", score_str, route or "", cost_str])

    csv_content = output.getvalue()
    dl_filename = "qa_analysis_%s.csv" % batch_id
    return StreamingResponse(
        iter([csv_content]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="%s"' % dl_filename}
    )


@app.post("/admin/qa-analysis/delete/{batch_id}")
async def admin_qa_analysis_delete(batch_id: str):
    """분석 배치 삭제 (running 중이면 거부)."""
    _ensure_qa_analysis_tables()
    con = db()
    batch = con.execute(
        "SELECT status FROM qa_analysis_batch WHERE batch_id=?", (batch_id,)
    ).fetchone()
    if not batch:
        con.close()
        return redirect_with_msg("/admin/qa-analysis", "배치를 찾을 수 없습니다.", "error")
    if batch[0] == "running":
        con.close()
        return redirect_with_msg("/admin/qa-analysis", "실행 중인 분석은 삭제할 수 없습니다.", "error")
    con.execute("DELETE FROM qa_analysis WHERE batch_id=?", (batch_id,))
    con.execute("DELETE FROM qa_analysis_batch WHERE batch_id=?", (batch_id,))
    con.commit()
    con.close()
    return redirect_with_msg("/admin/qa-analysis", "분석 결과 삭제 완료")


@app.post("/admin/qa-analysis/retry/{batch_id}")
async def admin_qa_analysis_retry(batch_id: str, qa_id: int = Form(...)):
    """오류 건 개별 재분석."""
    from starlette.concurrency import run_in_threadpool

    _ensure_qa_analysis_tables()
    con = db()
    row = con.execute(
        "SELECT question, counselor_answer FROM qa_analysis WHERE id=? AND batch_id=?",
        (qa_id, batch_id)
    ).fetchone()
    con.close()

    if not row:
        return redirect_with_msg(
            "/admin/qa-analysis/result/%s" % batch_id,
            "항목을 찾을 수 없습니다.", "error")

    question, counselor_answer = row

    def do_retry():
        bot_result = _answer_for_analysis(question)
        similarity, reason, judge_cost = _judge_similarity(counselor_answer, bot_result["reply"])
        item_cost = bot_result["cost_usd"] + judge_cost

        con2 = db()
        con2.execute(
            "UPDATE qa_analysis SET bot_answer=?, similarity=?, similarity_reason=?, "
            "search_score=?, route=?, cost_usd=? WHERE id=?",
            (bot_result["reply"], similarity, reason,
             bot_result["search_score"], bot_result["route"], item_cost, qa_id))
        con2.commit()

        # stats_json 재계산
        stats = {}
        for r in con2.execute(
            "SELECT similarity, COUNT(*) FROM qa_analysis WHERE batch_id=? GROUP BY similarity",
            (batch_id,)
        ).fetchall():
            stats[r[0]] = r[1]
        total = sum(stats.values())
        match_rate = round(
            (stats.get("same", 0) + stats.get("similar", 0)) / total * 100, 1
        ) if total else 0
        total_cost = con2.execute(
            "SELECT SUM(cost_usd) FROM qa_analysis WHERE batch_id=?", (batch_id,)
        ).fetchone()[0] or 0
        stats_summary = {
            "same": stats.get("same", 0), "similar": stats.get("similar", 0),
            "different": stats.get("different", 0), "error": stats.get("error", 0),
            "total": total, "match_rate": match_rate,
            "total_cost_usd": round(total_cost, 4),
        }
        con2.execute(
            "UPDATE qa_analysis_batch SET stats_json=? WHERE batch_id=?",
            (json.dumps(stats_summary, ensure_ascii=False), batch_id))
        con2.commit()
        con2.close()

    await run_in_threadpool(do_retry)
    return redirect_with_msg(
        "/admin/qa-analysis/result/%s" % batch_id, "재분석 완료")


@app.post("/admin/qa-analysis/retry-errors/{batch_id}")
async def admin_qa_analysis_retry_errors(batch_id: str):
    """오류 건 전체 백그라운드 재분석."""
    _ensure_qa_analysis_tables()
    con = db()
    error_rows = con.execute(
        "SELECT id, question, counselor_answer FROM qa_analysis "
        "WHERE batch_id=? AND similarity='error'", (batch_id,)
    ).fetchall()
    con.close()

    if not error_rows:
        return redirect_with_msg(
            "/admin/qa-analysis/result/%s" % batch_id,
            "재분석할 오류 건이 없습니다.")

    # 배치 상태를 running으로 변경 + retry 진행 정보 DB 저장
    con = db()
    con.execute(
        "UPDATE qa_analysis_batch SET status='running', retry_total=?, retry_processed=0 "
        "WHERE batch_id=?",
        (len(error_rows), batch_id))
    con.commit()
    con.close()

    def retry_errors():
        MAX_WORKERS = 5
        processed = 0
        _QA_RETRY_PROGRESS[batch_id] = {"total": len(error_rows), "done": 0}

        def retry_single(qa_id, question, counselor_answer):
            bot_result = _answer_for_analysis(question)
            similarity, reason, judge_cost = _judge_similarity(
                counselor_answer, bot_result["reply"])
            return qa_id, bot_result, similarity, reason, judge_cost

        try:
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                futures = {
                    executor.submit(retry_single, r[0], r[1], r[2]): r[0]
                    for r in error_rows
                }

                for future in as_completed(futures):
                    # 중지 체크
                    with _QA_LOCK:
                        if _QA_STOP_FLAGS.get(batch_id, False):
                            for f in futures:
                                f.cancel()
                            break

                    try:
                        qa_id, bot_result, similarity, reason, judge_cost = future.result()
                        item_cost = bot_result["cost_usd"] + judge_cost

                        con2 = db()
                        con2.execute(
                            "UPDATE qa_analysis SET bot_answer=?, similarity=?, "
                            "similarity_reason=?, search_score=?, route=?, cost_usd=? "
                            "WHERE id=?",
                            (bot_result["reply"], similarity, reason,
                             bot_result["search_score"], bot_result["route"],
                             item_cost, qa_id))
                        processed += 1
                        _QA_RETRY_PROGRESS[batch_id] = {"total": len(error_rows), "done": processed}
                        con2.execute(
                            "UPDATE qa_analysis_batch SET retry_processed=? WHERE batch_id=?",
                            (processed, batch_id))
                        con2.commit()
                        con2.close()
                    except Exception as e:
                        print("[QA재분석] 오류: %s" % e)
                        processed += 1
                        _QA_RETRY_PROGRESS[batch_id] = {"total": len(error_rows), "done": processed}
        except Exception as e:
            print("[QA재분석] 배치 오류: %s" % e)

        # 최종 stats 재계산
        con2 = db()
        stats = {}
        for r in con2.execute(
            "SELECT similarity, COUNT(*) FROM qa_analysis WHERE batch_id=? GROUP BY similarity",
            (batch_id,)
        ).fetchall():
            stats[r[0]] = r[1]
        total_all = con2.execute(
            "SELECT COUNT(*) FROM qa_analysis WHERE batch_id=?", (batch_id,)
        ).fetchone()[0]
        match_rate = round(
            (stats.get("same", 0) + stats.get("similar", 0)) / total_all * 100, 1
        ) if total_all else 0
        total_cost = con2.execute(
            "SELECT SUM(cost_usd) FROM qa_analysis WHERE batch_id=?", (batch_id,)
        ).fetchone()[0] or 0

        with _QA_LOCK:
            stopped = _QA_STOP_FLAGS.pop(batch_id, False)
            _QA_ACTIVE_THREADS.pop(batch_id, None)
        _QA_RETRY_PROGRESS.pop(batch_id, None)

        final_status = "stopped" if stopped else "done"
        stats_summary = {
            "same": stats.get("same", 0), "similar": stats.get("similar", 0),
            "different": stats.get("different", 0), "error": stats.get("error", 0),
            "total": total_all, "match_rate": match_rate,
            "total_cost_usd": round(total_cost, 4),
        }
        con2.execute(
            "UPDATE qa_analysis_batch SET status=?, total_pairs=?, processed=?, stats_json=?, "
            "retry_total=0, retry_processed=0 "
            "WHERE batch_id=?",
            (final_status, total_all, total_all,
             json.dumps(stats_summary, ensure_ascii=False), batch_id))
        con2.commit()
        con2.close()
        print("[QA재분석] batch=%s %s: %s" % (batch_id, final_status, stats_summary))

    t = threading.Thread(target=retry_errors, daemon=True)
    with _QA_LOCK:
        _QA_ACTIVE_THREADS[batch_id] = t
    t.start()

    return redirect_with_msg(
        "/admin/qa-analysis/result/%s" % batch_id,
        "오류 %d건 재분석 시작 (백그라운드)" % len(error_rows))

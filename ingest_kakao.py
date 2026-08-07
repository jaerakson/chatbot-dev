# -*- coding: utf-8 -*-
"""카카오톡 상담 데이터를 로컬 DB(SQLite)에 넣는 스크립트.

사용법:
  python ingest_kakao.py init                   # ① DB와 테이블 생성 (최초 1회)
  python ingest_kakao.py faq data/faq.csv       # ② FAQ(질문,답변 CSV) 적재
  python ingest_kakao.py kakao data/export.txt  # ③ 카톡 내보내기 원문 적재(개인정보 마스킹 포함)
  python ingest_kakao.py show                   # ④ 적재 결과 확인
"""
import csv
import os
import re
import sqlite3
import sys

DB = os.environ.get("DB_PATH", "chatbot.db")

# ── 개인정보 마스킹 규칙 ─────────────────────────────────────────
PHONE_RE = re.compile(r"01[016789][-\s.]?\d{3,4}[-\s.]?\d{4}")
RRN_RE = re.compile(r"\d{6}[-\s]?[1-4]\d{6}")  # 주민등록번호 형태

def mask(text: str) -> str:
    text = PHONE_RE.sub("010-****-****", text)
    text = RRN_RE.sub("******-*******", text)
    return text

# ── DB 초기화 ────────────────────────────────────────────────────
def init_db():
    con = sqlite3.connect(DB)
    con.executescript(
        """
        -- 원장님 승인 표준답변 (챗봇이 참고하는 지식)
        CREATE TABLE IF NOT EXISTS faq (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question TEXT NOT NULL,
            answer   TEXT NOT NULL,
            active   INTEGER DEFAULT 1,  -- 1=사용, 0=미사용
            source   TEXT DEFAULT 'manual',  -- manual=수동, crawl=크롤링
            status   TEXT DEFAULT 'approved'  -- approved=승인, pending=대기
        );
        -- 과거 카톡 상담 원문 (Phase 2 RAG 재료)
        CREATE TABLE IF NOT EXISTS raw_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            msg_date TEXT,      -- 날짜 구분선에서 추출
            speaker  TEXT,      -- 보낸 사람
            msg_time TEXT,      -- 오전/오후 시:분
            content  TEXT       -- 마스킹된 메시지
        );
        -- 챗봇 대화 로그 (봇 운영 중 쌓이는 데이터)
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            role    TEXT,       -- user / assistant
            content TEXT,
            priority TEXT,      -- high / low (assistant 턴에 기록)
            created_at TEXT DEFAULT (datetime('now','localtime'))
        );
        -- 토큰 사용량/비용 기록 (Claude 호출 1건당 1행)
        CREATE TABLE IF NOT EXISTS usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            model   TEXT,
            input_tokens  INTEGER,
            output_tokens INTEGER,
            created_at TEXT DEFAULT (datetime('now','localtime'))
        );
        -- 전화번호 남긴 고객 (가장 중요한 산출물)
        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            phone   TEXT,
            context TEXT,
            created_at TEXT DEFAULT (datetime('now','localtime'))
        );
        -- 설정 (시스템 프롬프트 등 — 관리자 페이지에서 수정 가능)
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT DEFAULT (datetime('now','localtime'))
        );
        -- 동의어 (크롤링 FAQ 임베딩 보강용, 관리자 페이지에서 관리)
        CREATE TABLE IF NOT EXISTS synonyms (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            keyword  TEXT NOT NULL UNIQUE,
            synonyms TEXT NOT NULL,
            updated_at TEXT DEFAULT (datetime('now','localtime'))
        );
        """
    )
    con.commit()
    con.close()
    print(f"[OK] {DB} 테이블 생성 완료")

# ── FAQ CSV 적재 ─────────────────────────────────────────────────
def load_faq(path: str):
    con = sqlite3.connect(DB)
    con.execute("DELETE FROM faq")  # 재적재 시 중복 방지
    n = 0
    with open(path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            con.execute(
                "INSERT INTO faq (question, answer) VALUES (?, ?)",
                (row["question"].strip(), row["answer"].strip()),
            )
            n += 1
    con.commit()
    con.close()
    print(f"[OK] FAQ {n}건 적재 완료")

# ── 카카오톡 내보내기 txt 적재 ───────────────────────────────────
# 지원 형식: "[이름] [오전 7:22] 메시지내용"  /  날짜줄 "---- 2026년 7월 10일 금요일 ----"
LINE_RE = re.compile(r"^\[([^\]]+)\] \[(오전|오후) (\d{1,2}:\d{2})\] (.*)$")
DATE_RE = re.compile(r"^-+ (\d{4}년 \d{1,2}월 \d{1,2}일 .+?) -+$")

def load_kakao(path: str):
    con = sqlite3.connect(DB)
    cur_date, n = None, 0
    last_id = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            d = DATE_RE.match(line)
            if d:
                cur_date = d.group(1)
                continue
            m = LINE_RE.match(line)
            if m:
                speaker, ampm, t, content = m.groups()
                cur = con.execute(
                    "INSERT INTO raw_messages (msg_date, speaker, msg_time, content) VALUES (?,?,?,?)",
                    (cur_date, speaker, f"{ampm} {t}", mask(content)),
                )
                last_id = cur.lastrowid
                n += 1
            elif line.strip() and last_id:
                # 줄바꿈으로 이어지는 멀티라인 메시지 → 직전 메시지에 붙임
                con.execute(
                    "UPDATE raw_messages SET content = content || char(10) || ? WHERE id = ?",
                    (mask(line), last_id),
                )
    con.commit()
    con.close()
    print(f"[OK] 카톡 메시지 {n}건 적재 완료 (전화번호·주민번호 마스킹 적용)")

def show():
    con = sqlite3.connect(DB)
    for table in ["faq", "raw_messages", "messages", "leads", "usage"]:
        cnt = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        print(f"  {table}: {cnt}건")
    for q, a in con.execute("SELECT question, answer FROM faq LIMIT 3"):
        print(f"  [FAQ 예시] Q: {q[:30]} → A: {a[:30]}...")
    con.close()

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "init":
        init_db()
    elif cmd == "faq" and len(sys.argv) > 2:
        load_faq(sys.argv[2])
    elif cmd == "kakao" and len(sys.argv) > 2:
        load_kakao(sys.argv[2])
    elif cmd == "show":
        show()
    else:
        print(__doc__)

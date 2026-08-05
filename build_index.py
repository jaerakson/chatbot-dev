# -*- coding: utf-8 -*-
"""FAQ 임베딩 인덱스 빌더.

사용법:
  python3 build_index.py              # embedding IS NULL인 FAQ만 인코딩
  python3 build_index.py --rebuild    # 전체 재인코딩 (모델 교체 후)
  python3 build_index.py --show       # 현재 상태 확인
"""
import os
import sqlite3
import sys
import time

import numpy as np

DB = os.environ.get("DB_PATH", "chatbot.db")
MODEL_NAME = "nlpai-lab/KURE-v1"


def ensure_column():
    con = sqlite3.connect(DB)
    try:
        con.execute("SELECT embedding FROM faq LIMIT 1")
    except sqlite3.OperationalError:
        con.execute("ALTER TABLE faq ADD COLUMN embedding BLOB")
        con.commit()
        print("[DB] embedding 컬럼 추가")
    con.close()


def build(rebuild=False):
    ensure_column()
    con = sqlite3.connect(DB)

    if rebuild:
        rows = con.execute("SELECT id, question FROM faq WHERE active=1").fetchall()
        print(f"[전체 재인코딩] active FAQ {len(rows)}건")
    else:
        rows = con.execute(
            "SELECT id, question FROM faq WHERE active=1 AND embedding IS NULL"
        ).fetchall()
        if not rows:
            print("[OK] 인코딩할 FAQ 없음 (모두 완료)")
            con.close()
            return
        print(f"[신규 인코딩] {len(rows)}건")

    print(f"[모델 로드] {MODEL_NAME} ...")
    t0 = time.time()
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL_NAME)
    print(f"[모델 로드] {time.time() - t0:.1f}초")

    t1 = time.time()
    texts = [f"passage: {q}" for _, q in rows]
    vecs = model.encode(texts, normalize_embeddings=True, show_progress_bar=True, batch_size=32)
    print(f"[인코딩] {len(rows)}건 · {time.time() - t1:.1f}초")

    for (fid, _), v in zip(rows, vecs):
        con.execute(
            "UPDATE faq SET embedding=? WHERE id=?",
            (v.astype(np.float32).tobytes(), fid),
        )
    con.commit()
    con.close()
    print(f"[완료] {len(rows)}건 임베딩 저장 · 총 {time.time() - t0:.1f}초")


def show():
    con = sqlite3.connect(DB)
    total = con.execute("SELECT COUNT(*) FROM faq WHERE active=1").fetchone()[0]
    with_emb = con.execute(
        "SELECT COUNT(*) FROM faq WHERE active=1 AND embedding IS NOT NULL"
    ).fetchone()[0]
    without = total - with_emb
    con.close()
    print(f"active FAQ: {total}건 (임베딩 완료: {with_emb}, 미완료: {without})")


if __name__ == "__main__":
    if "--rebuild" in sys.argv:
        build(rebuild=True)
    elif "--show" in sys.argv:
        show()
    else:
        build(rebuild=False)

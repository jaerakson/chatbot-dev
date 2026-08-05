# -*- coding: utf-8 -*-
"""embedding BLOB 확인 도구 — KURE-v1 모델 로드 없이 저장된 벡터만 조회.

사용법:
  python3 inspect_embedding.py                  # 전체 요약 (서버 메모리에 올라가는 것과 동일한 목록)
  python3 inspect_embedding.py --id 3           # 특정 FAQ의 벡터 내용 보기
  python3 inspect_embedding.py --compare 3 7    # 두 FAQ 간 유사도 계산
  python3 inspect_embedding.py --similar 3      # 특정 FAQ와 비슷한 FAQ 톱 10
"""
import argparse
import os
import sqlite3

import numpy as np

DB = os.environ.get("DB_PATH", "chatbot.db")


def load_index():
    """app.py의 reload_index()와 동일한 조건으로 로드.
    → 서버 메모리 INDEX에 올라가는 것과 정확히 같은 내용."""
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT id, question, source, embedding FROM faq "
        "WHERE active=1 AND (status='approved' OR status IS NULL) AND embedding IS NOT NULL"
    ).fetchall()
    con.close()
    ids = [r[0] for r in rows]
    questions = [r[1] for r in rows]
    sources = [r[2] for r in rows]
    matrix = np.vstack([np.frombuffer(r[3], dtype=np.float32) for r in rows]) if rows else None
    return ids, questions, sources, matrix


def summary():
    ids, questions, sources, matrix = load_index()
    if matrix is None:
        print("임베딩된 FAQ가 없습니다.")
        return
    print(f"서버 메모리 INDEX에 올라가는 내용 (reload_index 조건 동일)")
    print(f"  건수: {len(ids)}건")
    print(f"  행렬: {matrix.shape[0]}행 × {matrix.shape[1]}열 (float32)")
    print(f"  용량: {matrix.nbytes / 1024 / 1024:.2f} MB")
    from collections import Counter
    for src, cnt in Counter(sources).most_common():
        print(f"  source={src}: {cnt}건")
    norms = np.linalg.norm(matrix, axis=1)
    print(f"  벡터 길이(정규화 확인): min={norms.min():.4f} max={norms.max():.4f} (1.0이면 정상)")
    print()
    print("  행번호  id   question")
    for i in range(min(10, len(ids))):
        print(f"  {i:>4}  {ids[i]:>4}   {questions[i][:40]}")
    if len(ids) > 10:
        print(f"  ... 외 {len(ids) - 10}건")


def show_one(faq_id: int):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    row = con.execute("SELECT question, embedding FROM faq WHERE id=?", (faq_id,)).fetchone()
    con.close()
    if not row or row[1] is None:
        print(f"id={faq_id}: 없거나 임베딩이 없습니다.")
        return
    vec = np.frombuffer(row[1], dtype=np.float32)
    print(f"id={faq_id}  질문: {row[0]}")
    print(f"  BLOB 크기: {len(row[1])} 바이트 → 숫자 {len(vec)}개")
    print(f"  앞 12개: {np.round(vec[:12], 4).tolist()}")
    print(f"  벡터 길이: {np.linalg.norm(vec):.4f}")


def compare(id_a: int, id_b: int):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = {r[0]: (r[1], r[2]) for r in con.execute(
        "SELECT id, question, embedding FROM faq WHERE id IN (?,?)", (id_a, id_b))}
    con.close()
    for i in (id_a, id_b):
        if i not in rows or rows[i][1] is None:
            print(f"id={i}: 없거나 임베딩이 없습니다.")
            return
    va = np.frombuffer(rows[id_a][1], dtype=np.float32)
    vb = np.frombuffer(rows[id_b][1], dtype=np.float32)
    print(f"A (id={id_a}): {rows[id_a][0][:40]}")
    print(f"B (id={id_b}): {rows[id_b][0][:40]}")
    print(f"코사인 유사도: {float(va @ vb):.4f}")


def similar(faq_id: int, top: int = 10):
    ids, questions, sources, matrix = load_index()
    if matrix is None or faq_id not in ids:
        print(f"id={faq_id}: 인덱스에 없습니다.")
        return
    i = ids.index(faq_id)
    scores = matrix @ matrix[i]  # search_faq와 같은 원리
    order = np.argsort(scores)[::-1]
    print(f"기준 (id={faq_id}): {questions[i][:40]}")
    print(f"{'순위':>3} {'유사도':>7} {'id':>5}  질문")
    rank = 0
    for j in order:
        if j == i:
            continue
        rank += 1
        if rank > top:
            break
        print(f"{rank:>3} {scores[j]:>7.4f} {ids[j]:>5}  {questions[j][:40]}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--id", type=int, help="특정 FAQ 벡터 보기")
    p.add_argument("--compare", type=int, nargs=2, metavar=("A", "B"), help="두 FAQ 유사도")
    p.add_argument("--similar", type=int, help="비슷한 FAQ 톱 10")
    args = p.parse_args()
    if args.id:
        show_one(args.id)
    elif args.compare:
        compare(*args.compare)
    elif args.similar:
        similar(args.similar)
    else:
        summary()

# -*- coding: utf-8 -*-
"""임베딩 모델 비교 스크립트 — 실제 로마드 톡 질문 vs FAQ 199건 매칭 품질 측정.

사용법:
  pip install sentence-transformers
  python compare_embeddings.py                     # 3개 모델 순차 비교 (최초 실행 시 모델 다운로드)
  python compare_embeddings.py nlpai-lab/KURE-v1   # 특정 모델 하나만

출력: 모델별로 실제 고객 질문 30개의 top-3 FAQ 매칭 + 점수, 요약 통계
판단 기준: top1 매칭이 사람 눈에 맞는 비율, 즉답 후보(≥0.95)·주입 후보(≥0.70) 분포
"""
import csv, re, sqlite3, sys, random

MODELS = [
    "nlpai-lab/KURE-v1",             # 한국어 검색 특화 (추천 후보 1)
    "jhgan/ko-sroberta-multitask",   # 경량 한국어 (후보 2)
    "intfloat/multilingual-e5-small" # 경량 다국어 (후보 3)
]
SAMPLE = 30
random.seed(42)

def load_questions():
    qs = []
    with open("../kakao_chats_lomad_전체_2026-07-24.csv", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if r["구분"] == "고객":
                qs.append(r["내용"].strip().replace("\n", " "))
    with open("../channeltalk_lomad_전체_2026-07-23.csv", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if r["발신유형"] == "고객":
                qs.append(r["내용"].strip().replace("\n", " "))
    # 질문형 + 적정 길이만 (버튼 클릭 반복 질문 중복 제거)
    qs = [q for q in qs if 8 < len(q) < 120 and
          any(k in q for k in ["?", "나요", "까요", "되나요", "어떻게", "얼마", "언제"])]
    return sorted(set(qs))

def main():
    from sentence_transformers import SentenceTransformer
    import numpy as np

    con = sqlite3.connect("chatbot.db")
    faq = con.execute("SELECT id, question, answer FROM faq WHERE active=1").fetchall()
    questions = load_questions()
    sample = random.sample(questions, min(SAMPLE, len(questions)))
    print(f"FAQ {len(faq)}건 · 고객 질문 풀 {len(questions)}건 · 샘플 {len(sample)}건\n")

    models = sys.argv[1:] or MODELS
    for name in models:
        print(f"{'='*70}\n모델: {name}\n{'='*70}")
        model = SentenceTransformer(name)
        pre_q, pre_p = ("query: ", "passage: ") if "e5" in name.lower() or "kure" in name.lower() else ("", "")
        fvecs = model.encode([pre_p + q for _, q, _ in faq], normalize_embeddings=True)
        qvecs = model.encode([pre_q + q for q in sample], normalize_embeddings=True)
        sims = qvecs @ fvecs.T
        top1s = []
        for i, q in enumerate(sample):
            order = sims[i].argsort()[::-1]
            top1s.append(sims[i][order[0]])
            print(f"\nQ: {q}")
            for rank in order[:3]:
                print(f"   {sims[i][rank]:.3f}  {faq[rank][1][:50]}")
        arr = np.array(top1s)
        print(f"\n[요약] top1 평균 {arr.mean():.3f} · ≥0.95 즉답후보 {(arr>=0.95).sum()}건"
              f" · ≥0.70 주입후보 {(arr>=0.70).sum()}건 · <0.70 폴백 {(arr<0.70).sum()}건\n")

if __name__ == "__main__":
    main()

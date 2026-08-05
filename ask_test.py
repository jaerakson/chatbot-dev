# -*- coding: utf-8 -*-
"""특정 질문을 직접 넣어 FAQ 매칭 결과를 확인하는 테스트 도구.

사용법 (chatbot-dev 안에서):
  python3 ask_test.py <모델명> "질문1" "질문2" ...

예시:
  python3 ask_test.py jhgan/ko-sroberta-multitask "다음주 월요일에 다시 연락드리면 될까요?"
  python3 ask_test.py nlpai-lab/KURE-v1 "옷걸이 있는거죠?" "토고 재고 있나요?"

질문 인자 없이 실행하면 대화형 모드: 질문을 한 줄씩 입력 (종료: 엔터만)
"""
import sqlite3, sys

def main():
    if len(sys.argv) < 2:
        print(__doc__); return
    from sentence_transformers import SentenceTransformer
    name = sys.argv[1]
    questions = sys.argv[2:]

    con = sqlite3.connect("chatbot.db")
    faq = con.execute("SELECT question FROM faq WHERE active=1").fetchall()
    faq = [q for (q,) in faq]

    print(f"모델 로딩: {name} ...")
    model = SentenceTransformer(name)
    pre_q, pre_p = ("query: ", "passage: ") if "e5" in name.lower() or "kure" in name.lower() else ("", "")
    fvecs = model.encode([pre_p + q for q in faq], normalize_embeddings=True)

    def show(q):
        v = model.encode([pre_q + q], normalize_embeddings=True)[0]
        scores = fvecs @ v
        order = scores.argsort()[::-1]
        print(f"\nQ: {q}")
        for r in order[:3]:
            print(f"   {scores[r]:.3f}  {faq[r][:60]}")

    if questions:
        for q in questions:
            show(q)
    else:
        print("질문을 입력하세요 (빈 줄 입력 시 종료):")
        while True:
            q = input("> ").strip()
            if not q: break
            show(q)

if __name__ == "__main__":
    main()

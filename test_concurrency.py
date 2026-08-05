# -*- coding: utf-8 -*-
"""동시 요청 부하 테스트.

사용법: python3 test_concurrency.py [동시수, 기본 5]
주의: 실제 Claude API 호출 발생 → 비용 발생
"""
import json
import sys
import threading
import time
import urllib.request

URL = "http://localhost:8000/skill"
CONCURRENT = int(sys.argv[1]) if len(sys.argv) > 1 else 5

QUESTIONS = [
    "배송 얼마나 걸려요?",
    "카드 변경하고 싶어요",
    "에어론 의자 가격 알려줘",
    "AS 신청하고 싶어요",
    "인기 상품 추천해줘",
]

results = [None] * CONCURRENT


def send_request(idx):
    q = QUESTIONS[idx % len(QUESTIONS)]
    body = json.dumps({
        "userRequest": {"utterance": q, "user": {"id": f"concurrency-test-{idx}"}}
    }).encode("utf-8")

    t0 = time.time()
    try:
        req = urllib.request.Request(URL, data=body, headers={"Content-Type": "application/json"})
        resp = urllib.request.urlopen(req, timeout=60)
        d = json.loads(resp.read())
        elapsed = int((time.time() - t0) * 1000)
        meta = d.get("_meta", {})
        results[idx] = {
            "idx": idx, "ok": True, "elapsed_ms": elapsed,
            "route": meta.get("route", "?"),
            "total_ms": meta.get("total_ms", 0),
            "question": q[:20],
        }
    except Exception as e:
        elapsed = int((time.time() - t0) * 1000)
        results[idx] = {"idx": idx, "ok": False, "elapsed_ms": elapsed, "error": str(e)}


if __name__ == "__main__":
    print(f"=== 동시 {CONCURRENT}건 부하 테스트 ===")
    print(f"URL: {URL}")
    print()

    threads = []
    t_start = time.time()
    for i in range(CONCURRENT):
        t = threading.Thread(target=send_request, args=(i,))
        threads.append(t)
        t.start()

    for t in threads:
        t.join(timeout=90)

    total_wall = int((time.time() - t_start) * 1000)

    print(f"{'#':>3} {'상태':>4} {'응답(ms)':>10} {'서버(ms)':>10} {'route':>10} 질문")
    print("-" * 70)
    for r in results:
        if r is None:
            print("  ? 타임아웃")
        elif r["ok"]:
            print(f'{r["idx"]:3} {"OK":>4} {r["elapsed_ms"]:10} {r["total_ms"]:10} {r["route"]:>10} {r["question"]}')
        else:
            print(f'{r["idx"]:3} {"FAIL":>4} {r["elapsed_ms"]:10} {"":>10} {"":>10} {r.get("error", "")[:40]}')

    print("-" * 70)
    ok_results = [r for r in results if r and r["ok"]]
    if ok_results:
        times = [r["elapsed_ms"] for r in ok_results]
        print(f"성공: {len(ok_results)}/{CONCURRENT}")
        print(f"전체 벽시계: {total_wall}ms")
        print(f"개별 응답: min={min(times)}ms max={max(times)}ms avg={sum(times)//len(times)}ms")
        serial_est = sum(times)
        print(f"직렬 추정: {serial_est}ms → 실제: {total_wall}ms (병렬 효과: {serial_est/max(total_wall,1):.1f}x)")
    else:
        print("모든 요청 실패")

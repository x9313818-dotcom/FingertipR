"""桌面版召回基线回归：对运行中的 sidecar 逐个跑 baseline.win23.jsonl 查询，
按 m3 口径统计卡片级 recall@5/@10、hit@1/@3、MRR。只读检索，不修改任何配置与索引。

基线语料采自 Windows 构建（win23 = 23 条查询），两平台通用：换平台后需用同一语料
重建一份基线再对照，不要跨平台直接比较绝对分数。

用法：
  python eval/win_desktop_recall.py --port 18346 --token <token> [--save m4-adapter-regression]
"""
import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

BASELINE = Path(__file__).with_name("baseline.win23.jsonl")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--token", required=True)
    ap.add_argument("--save", default="")  # 结果落 eval/results/<save>.json
    args = ap.parse_args()

    http = httpx.Client(base_url=f"http://127.0.0.1:{args.port}",
                        headers={"x-jiansuo-token": args.token}, timeout=60)
    cases = [json.loads(l) for l in BASELINE.read_text(encoding="utf-8").splitlines() if l.strip()]

    ranks = []
    misses = []
    for c in cases:
        t0 = time.time()
        r = http.post("/api/search", json={"query": c["query"], "top_k": 12, "image_k": 4})
        r.raise_for_status()
        cards = r.json()["cards"]
        expect = set(c["expect"])
        rank = next((i + 1 for i, card in enumerate(cards) if card["source"] in expect), None)
        ranks.append(rank)
        if rank is None:
            misses.append(c["query"])
        print(f"  rank={rank or '-':>2} ({time.time()-t0:.1f}s) {c['query']}", flush=True)

    n = len(cases)
    hit = lambda k: sum(1 for r in ranks if r is not None and r <= k)
    mrr = sum(1 / r for r in ranks if r) / n
    print(f"\n===== win23 桌面基线（卡片级，/api/search 三路召回）=====")
    print(f"recall@5: {hit(5)}/{n} = {hit(5)/n:.2%}   recall@10: {hit(10)}/{n} = {hit(10)/n:.2%}")
    print(f"hit@1: {hit(1)}/{n}   hit@3: {hit(3)}/{n}   MRR: {mrr:.4f}")
    if misses:
        print("完全未命中:", *misses, sep="\n  - ")

    if args.save:
        out = Path(__file__).with_name("results") / f"{args.save}.json"
        out.write_text(json.dumps({
            "ts": datetime.now(timezone.utc).isoformat(), "tag": args.save, "n": n,
            "recall@5": hit(5) / n, "recall@10": hit(10) / n,
            "hit@1": hit(1) / n, "hit@3": hit(3) / n, "mrr": round(mrr, 4),
            "misses": misses,
            "ranks": {c["query"]: r for c, r in zip(cases, ranks)},
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已保存 {out}")
    sys.exit(0 if not misses else 1)


if __name__ == "__main__":
    main()

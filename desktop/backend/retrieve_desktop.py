"""FingertipR 桌面版检索：三路召回（向量文本路 + 向量图像路 + 关键词路），输出结构
供 /api/search 聚合层与 MCP 智能体接入复用。

差异：向量走 sqlite-vec（store_vec），关键词路复用 ingest/store.py 的 LIKE 子串匹配。
rerank/hybrid/rewrite 三个 P6 增强（本机版实测无收益默认关）不带入桌面版。
"""
import base64
import re
import time
from datetime import datetime, timezone

from config import settings as cs
from config.settings import RECALL_MULTIPLIER
from ingest import store
from ingest.render import downscale_for_encode

from desktop.backend import log_maintenance, store_vec
from desktop.backend.embedders import BaseEmbedder

TOP_K_DEFAULT = 20
IMAGE_K_DEFAULT = 3


# 查询词提取（与 services/retrieve/app.py 同源逻辑；桌面版不依赖 qdrant 故不复用其模块）
_STOP_RUNS = {"的", "了", "是", "在", "和", "有", "的详细", "详细介绍"}

# 关键词路 term 上限：每 term 一次 children 全表 LIKE 扫描（25k 行），长查询按 4 字滑窗
# 爆出的 term 数线性放大耗时（14 词 831ms，2026-10-18 排查 P2-1）；超限时 latin 专名
# 优先保留，cjk 长词优先（更专、命中行更少），滑窗碎片最后。≤上限时原序不动。
_KEYWORD_TERM_CAP = 6


def _query_terms(query: str) -> list[str]:
    latin = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9_.\-]*", query.lower()) if len(w) >= 2]
    cjk: list[str] = []
    for run in re.findall(r"[一-鿿]+", query):
        if run in _STOP_RUNS or len(run) < 2:
            continue
        if len(run) <= 6:
            cjk.append(run)
        else:  # 长段按 4 字滑窗，避免整段子串匹配落空
            cjk.extend(run[i : i + 4] for i in range(0, len(run) - 3, 2))
    if len(latin) + len(cjk) > _KEYWORD_TERM_CAP:
        cjk.sort(key=len, reverse=True)
    return (latin + cjk)[:_KEYWORD_TERM_CAP]


def _log(entry: dict):
    # cs.RETRIEVE_LOG 运行时读：设置页改日志目录后立即生效（from-import 会早绑定旧路径）
    log_maintenance.append_jsonl(cs.RETRIEVE_LOG, entry)


def _assemble(ids: list[str], scores: dict[str, float | None]) -> list[dict]:
    """chunk_id 列表 → 完整 chunk 结构（children 文本 + chunk_meta 资产 + parents 父块）。"""
    children = {c["chunk_id"]: c for c in store.children_by_ids(ids)}
    meta = store_vec.get_meta(ids)
    out = []
    for cid in ids:
        child = children.get(cid)
        if not child:
            continue
        m = meta.get(cid, {})
        parent = store.get_parent(m.get("parent_id") or "") or {}
        out.append({
            "chunk_id": cid, "score": scores.get(cid),
            "text": child["text"], "parent_text": parent.get("text"),
            "source": child["source"], "page": child["page"], "modality": m.get("modality"),
            "file_hash": child["file_hash"],
            "thumb_path": m.get("thumb_path"), "page_img_path": m.get("page_img_path"),
        })
    return out


def retrieve(client: BaseEmbedder, query: str | None, image_b64: str | None,
             top_k: int = TOP_K_DEFAULT, image_k: int = IMAGE_K_DEFAULT) -> dict:
    t0 = time.time()
    # 与本机版一致：query 与 image_b64 同时给时 image 优先
    if image_b64:
        try:
            blob = downscale_for_encode(base64.b64decode(image_b64, validate=True))  # 大图先降采样
        except Exception as e:
            # 非法 base64 / 非图像字节：API 层转 400（原样上抛是 500，调用方无从纠正）
            raise ValueError(f"image_b64 非法（base64 或图像格式错误）: {e}") from e
        vec = client.embed_images([blob], stats_kind="query")[0]  # 纯本地分桶参数，不透传服务端
    else:
        vec = client.embed_texts([query], is_query=True)[0]

    text_hits = store_vec.search(vec, "text", top_k * RECALL_MULTIPLIER)
    img_hits = store_vec.search(vec, "image", image_k) if image_k > 0 else []
    scores: dict[str, float | None] = {cid: round(s, 4) for cid, s in text_hits + img_hits}
    ids = [cid for cid, _ in text_hits[:top_k]] + [cid for cid, _ in img_hits]
    chunks = _assemble(ids, scores)  # 文本路截 top_k；图像路附加尾部

    # 关键词路（仅文本 query）：向量检索对罕见专名不敏感，子串匹配补盲区
    no_exact = False
    if query:
        hits = store.keyword_search(_query_terms(query))
        kw_ids = [h["chunk_id"] for h in hits[:3] if h["chunk_id"] not in {c["chunk_id"] for c in chunks}]
        terms_by_id = {h["chunk_id"]: h["terms"] for h in hits[:3]}
        for c in chunks:
            if c["chunk_id"] in terms_by_id:
                c["keyword"] = True
                c["matched_terms"] = terms_by_id[c["chunk_id"]]
        for ch in _assemble(kw_ids, {}):
            ch["keyword"] = True
            ch["matched_terms"] = terms_by_id[ch["chunk_id"]]
            chunks.append(ch)
        no_exact = not hits

    _log({"ts": datetime.now(timezone.utc).isoformat(), "query": query or "[image]",
          "top_k": top_k, "hits": [{"chunk_id": c["chunk_id"], "score": c["score"]} for c in chunks],
          "elapsed_ms": round((time.time() - t0) * 1000, 1)})
    return {"query": query, "count": len(chunks), "chunks": chunks,
            "no_exact_match": no_exact}

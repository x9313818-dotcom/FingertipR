"""检索卡片聚合层（/api/search）分模态字段与排序的对抗性测试：不依赖真实向量服务，
monkeypatch retrieve_desktop.retrieve 注入构造 chunk，验证 2026-09-19 文/图 tab 改造的后端口径。

覆盖陷阱场景：
- 图像高分 + 文本低分的混合卡：vector_strong 不得被图像分抬成 True，weak 须按文本分判 True
- 关键词路命中「[图片] 文件名」的图像 chunk：image_score 不得被 None 分污染成 0.0
- 纯关键词卡（无向量分）：text_score=None、weak=False，且向量路无强命中时硬置顶
- 纯图像卡：不进文本尺度判定（weak=False）

用法：desktop/backend/.venv 的 python eval/test_search_cards.py（仓库根目录下运行）
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from desktop.backend import app as app_mod
from desktop.backend import retrieve_desktop


def _chunk(cid, fh, source, modality, score, page=None, keyword=False, terms=None):
    return {
        "chunk_id": cid, "file_hash": fh, "source": source, "page": page,
        "score": score, "modality": modality, "text": f"{source} 的 {cid} 文本",
        "parent_text": None, "thumb_path": None, "page_img_path": None,
        "keyword": keyword, "matched_terms": terms or [],
    }


# 场景：一次检索返回 5 个文件的命中
FAKE_CHUNKS = [
    # A 纯文本强命中
    _chunk("a1", "fh_a", "A纯文本.docx", "text", 0.62, page=3),
    # B 纯图像命中（渲染页图）
    _chunk("b1", "fh_b", "B纯图像.pptx", "image", 0.48, page=7),
    # C 混合卡陷阱：图像 0.66（best_score 高）+ 文本 0.30（低于 STRONG 0.55、低于 WEAK 0.35）
    _chunk("c1", "fh_c", "C混合.pptx", "text", 0.30, page=2),
    _chunk("c2", "fh_c", "C混合.pptx", "image", 0.66, page=5),
    # D 纯关键词卡（无向量分）
    _chunk("d1", "fh_d", "D关键词.docx", "text", None, page=1, keyword=True, terms=["专名"]),
    # E 关键词命中图像 chunk（「[图片] 文件名」含查询词）：score=None 的图像命中
    _chunk("e1", "fh_e", "E图关键词.png", "image", None, page=1, keyword=True, terms=["图"]),
    # F 对抗卡（review finding 1）：关键词文本命中（text_score=None）+ 图像 0.99，
    #   rank_score 若回退另一模态的分会在「全部」压过 A 的文本 0.62（跨尺度混排回潮）
    _chunk("f1", "fh_f", "F关键词加图高.pptx", "text", None, page=2, keyword=True, terms=["专名"]),
    _chunk("f2", "fh_f", "F关键词加图高.pptx", "image", 0.99, page=9),
    # G 对抗卡（review finding 4）：关键词路命中缺向量行的 chunk（自愈窗口期 meta 缺失），
    #   modality=None 不得误判为文本命中
    _chunk("g1", "fh_g", "G缺向量行.docx", None, None, page=4, keyword=True, terms=["专名"]),
]


def fake_retrieve(client, query, image_b64, top_k, image_k):
    return {"query": query, "count": len(FAKE_CHUNKS), "chunks": FAKE_CHUNKS,
            "no_exact_match": False}


def main():
    retrieve_desktop.retrieve = fake_retrieve
    app_mod._state["emb_client"] = object()  # 绕过 503 检查（fake_retrieve 不用它）
    http = TestClient(app_mod.app)

    r = http.post("/api/search", json={"query": "专名 图 测试"})
    assert r.status_code == 200, r.text
    d = r.json()
    cards = {c["source"]: c for c in d["cards"]}

    a, b, c, e = cards["A纯文本.docx"], cards["B纯图像.pptx"], cards["C混合.pptx"], cards["E图关键词.png"]
    dd = cards["D关键词.docx"]

    # --- 分模态字段 ---
    assert a["text_score"] == 0.62 and a["image_score"] is None, a
    assert b["text_score"] is None and b["image_score"] == 0.48, b
    assert c["text_score"] == 0.30 and c["image_score"] == 0.66 and c["best_score"] == 0.66, c
    assert dd["text_score"] is None and dd["keyword_hit"] and dd["has_text_hit"], dd
    # 陷阱 1：关键词命中的图像 chunk 无向量分，image_score 不得被污染成 0.0
    assert e["image_score"] is None and e["keyword_hit"] and not e["has_text_hit"], e

    # --- vector_strong / weak 口径（按文本分，不被图像分抬） ---
    # A 文本 0.62 ≥ 0.55 → vector_strong=True
    assert d["vector_strong"] is True, d
    # 陷阱 2：C 的 best_score=0.66 是图像分，文本只有 0.30 → weak=True
    assert c["weak"] is True, c
    assert b["weak"] is False and dd["weak"] is False and e["weak"] is False, (b, dd, e)

    # --- 「全部」排序：vector_strong 时关键词卡不硬置顶，仅小分倾斜 ---
    order = [x["source"] for x in d["cards"]]
    assert order[0] == "A纯文本.docx", order  # 文本强命中第一
    assert order.index("D关键词.docx") > order.index("C混合.pptx"), order  # 倾斜压不过文本 0.30
    # 陷阱 3（finding 1）：F 的图像 0.99 不得通过 rank_score 回退压过 A/C 的文本分
    f = cards["F关键词加图高.pptx"]
    assert f["text_score"] is None and f["image_score"] == 0.99 and f["keyword_hit"], f
    assert order.index("F关键词加图高.pptx") > order.index("C混合.pptx"), order
    # 陷阱 4：modality=None 只可能是关键词路命中（向量路 INNER JOIN chunk_meta 必有 modality），
    # 归文本路：has_text_hit=True 进「文本」tab，但无向量分不进 text_score、不算弱相关
    g = cards["G缺向量行.docx"]
    assert g["has_text_hit"] is True and g["text_score"] is None and g["image_score"] is None, g
    assert g["keyword_hit"] and g["weak"] is False, g
    # 响应随带排序常量（前端 tab 重排复用，避免双端漂移）
    assert d["kw_bonus"] == app_mod.KW_BONUS, d

    # --- 场景 2：全部命中都是弱文本 → vector_strong=False，关键词卡硬置顶 ---
    weak_chunks = [
        _chunk("w1", "fh_w", "W弱文本.docx", "text", 0.40, page=1),
        _chunk("k1", "fh_k", "K关键词.docx", "text", None, page=1, keyword=True, terms=["x"]),
        # 图像高分卡不得把 vector_strong 抬成 True
        _chunk("i1", "fh_i", "I图高分.pptx", "image", 0.90, page=2),
    ]
    retrieve_desktop.retrieve = lambda *a, **k: {
        "query": "x", "count": 3, "chunks": weak_chunks, "no_exact_match": False}
    d2 = http.post("/api/search", json={"query": "x"}).json()
    assert d2["vector_strong"] is False, d2
    order2 = [x["source"] for x in d2["cards"]]
    assert order2[0] == "K关键词.docx", order2  # 向量路无强文本命中 → 关键词硬置顶

    # --- 图搜（image_b64）不炸、字段齐全 ---
    d3 = http.post("/api/search", json={"image_b64": "QUJD"}).json()
    assert "vector_strong" in d3 and d3["cards"], d3

    print("全部断言通过：分模态字段 / vector_strong / weak / 关键词排序 / 图像关键词边界")


if __name__ == "__main__":
    main()

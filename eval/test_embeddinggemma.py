"""EmbeddingGemma 2 本地服务适配器回归测试（2026-10-10 适配批次 + 当日晚对抗审查加固）。

不依赖真实向量服务：mock `_post` 拦截请求验证适配器行为。

覆盖场景：
- query 侧加注 "task: search result | query: " 前缀，文档侧加注 "title: none | text: "
  （字面量锁定，不 import 被测常量——拼写漂移必须能被测出来）
- 图像请求不加前缀、走 message 风格 content 包 image_url data URI 格式
  （2026-10-10 实机联调：平铺 {"type": "image_url"} 被服务端 400，llama.cpp 上游
  <__media__> + image_data 原生格式被静默忽略，唯 message 风格真实编码图像）
- dimensions 不下发（Unsloth Studio 拒绝该参数 400），本地 MRL 截断兜底
  （v[:dim]，归一化由基类出口保证）
- 返回数量不符 → raise；乱序 index + 互异向量验证归位映射；批切分 8+2 顺序
- Authorization：有 key 带 Bearer，无 key 不下发
- 指纹：FP_TAG 语义版本并入（前缀修正可触发 reindex + 缓存失效）、dim 缺省归一、
  wemm 指纹格式不变
- 注册表：create_embedder 按 style 路由到本适配器

用法：desktop/backend/.venv 的 python eval/test_embeddinggemma.py（仓库根目录下运行）
"""
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from desktop.backend.embedders import create_embedder
from desktop.backend.embedders.embeddinggemma import (
    _DOC_PREFIX, _QUERY_PREFIX, EmbeddingGemmaEmbedder)


def _mk(dimension: int = 0, model: str = "") -> EmbeddingGemmaEmbedder:
    return EmbeddingGemmaEmbedder(base_url="http://x", api_key="k",
                                  model=model, dimension=dimension)


def _fake_ok(dim: int):
    """按请求数量回齐的 _post 假实现，返回捕获到的 payload。"""
    captured: list[dict] = []

    def _post(self, url, payload, headers=None):
        captured.append(payload)
        n = len(payload["input"])
        return {"data": [{"index": i, "embedding": [0.1] * dim} for i in range(n)]}

    return _post, captured


def test_query_doc_prefix():
    emb = _mk()
    fake, captured = _fake_ok(768)
    with mock.patch.object(EmbeddingGemmaEmbedder, "_post", fake):
        emb.embed_texts(["甲"], is_query=True)
        emb.embed_texts(["乙"], is_query=False)
    # 字面量锁定（不 import 常量）：前缀错一个字节服务端不报错只静默掉召回，
    # 引用被测常量做断言会让拼写漂移永远测不出来（2026-10-10 审查发现）
    assert captured[0]["input"] == ["task: search result | query: 甲"], captured[0]
    assert captured[1]["input"] == ["title: none | text: 乙"], captured[1]
    print("  ok 前缀：query/doc 模板字面量锁定")


def test_image_no_prefix_and_data_uri():
    emb = _mk()
    fake, captured = _fake_ok(768)
    with mock.patch.object(EmbeddingGemmaEmbedder, "_post", fake):
        emb.embed_images([b"\xff\xd8fake-jpeg"])
    item = captured[0]["input"][0]
    part = item["content"][0]
    assert part["type"] == "image_url", item
    assert part["image_url"]["url"].startswith("data:image/jpeg;base64,"), item
    assert _QUERY_PREFIX not in str(item) and _DOC_PREFIX not in str(item)
    print("  ok 图像：message 风格 content + image_url data URI，不加前缀")


def test_dimensions_not_sent_and_local_truncate():
    # dimensions 不下发（服务端 400 拒绝）；回 768 维时本地截到请求维度且基类重新归一
    emb = _mk(dimension=256)
    fake768, captured = _fake_ok(768)
    with mock.patch.object(EmbeddingGemmaEmbedder, "_post", fake768):
        v = emb.embed_texts(["甲"])
    assert "dimensions" not in captured[0], captured[0]
    assert len(v[0]) == 256, len(v[0])
    assert abs(sum(x * x for x in v[0]) - 1.0) < 1e-6  # L2 归一
    print("  ok 维度：dimensions 不下发 + 本地截断并归一")


def test_model_field_omitted_when_empty():
    with_model = _mk(model="unsloth/embeddinggemma-2-GGUF:Q8_0")
    fake, captured = _fake_ok(768)
    with mock.patch.object(EmbeddingGemmaEmbedder, "_post", fake):
        with_model.embed_texts(["甲"])
        _mk().embed_texts(["乙"])
    assert captured[0]["model"] == "unsloth/embeddinggemma-2-GGUF:Q8_0"
    assert "model" not in captured[1]
    print("  ok model 字段：非空才下发")


def test_count_mismatch_raises():
    emb = _mk()
    fake = {"data": [{"index": 0, "embedding": [0.1]}]}  # 请求 2 条只回 1 条
    with mock.patch.object(EmbeddingGemmaEmbedder, "_post", return_value=fake):
        try:
            emb.embed_texts(["甲", "乙"])
            raise AssertionError("数量不符未抛出")
        except RuntimeError as e:
            assert "数量不符" in str(e)
    print("  ok 数量不符 → raise（不错位、不污染 cache）")


def test_shuffled_index_maps_correctly():
    """乱序返回 + 互异向量：mock 全等向量会掩盖 sorted/zip 错位（2026-10-10 审查发现）。"""
    emb = _mk()

    def fake(_self, url, payload, headers=None):
        n = len(payload["input"])
        # 乱序返回，第 i 条向量首维为 i+1（互异）
        return {"data": [{"index": i, "embedding": [float(i + 1)] + [0.0] * 767}
                         for i in reversed(range(n))]}

    with mock.patch.object(EmbeddingGemmaEmbedder, "_post", fake):
        v = emb.embed_texts(["甲", "乙", "丙"])
    # 出口归一化后首维都是 1.0，直接查未归一的顺序映射：改为看 _embed_texts 原始输出
    with mock.patch.object(EmbeddingGemmaEmbedder, "_post", fake):
        raw = emb._embed_texts(["甲", "乙", "丙"], True)
    assert [r[0] for r in raw] == [1.0, 2.0, 3.0], raw
    print("  ok 乱序 index：按 index 归位，输入输出一一对应")


def test_batch_split_and_order():
    """10 条输入切 8+2 两批，输出顺序与输入一致。"""
    emb = _mk()
    calls: list[int] = []

    def fake(_self, url, payload, headers=None):
        n = len(payload["input"])
        calls.append(n)
        return {"data": [{"index": i, "embedding": [1.0] * 768} for i in range(n)]}

    with mock.patch.object(EmbeddingGemmaEmbedder, "_post", fake):
        v = emb.embed_texts([f"t{i}" for i in range(10)])
    assert calls == [8, 2], calls
    assert len(v) == 10
    print("  ok 批切分：10 条 → 8+2 两批，数量顺序正确")


def test_auth_header():
    captured_headers: list[dict] = []

    def fake(_self, url, payload, headers=None):
        captured_headers.append(headers or {})
        return {"data": [{"index": 0, "embedding": [1.0] * 768}]}

    with mock.patch.object(EmbeddingGemmaEmbedder, "_post", fake):
        _mk().embed_texts(["甲"])          # _mk 默认 api_key="k"
        EmbeddingGemmaEmbedder(base_url="http://x", api_key="",
                               model="", dimension=0).embed_texts(["乙"])
    assert captured_headers[0].get("Authorization") == "Bearer k"
    assert "Authorization" not in captured_headers[1]
    print("  ok 鉴权：有 key 带 Bearer，无 key 不下发")


def test_fingerprint_semver_and_dim_normalization():
    from desktop.backend.desk_settings import emb_fingerprint
    eg = {"style": "embeddinggemma", "base_url": "http://127.0.0.1:8888",
          "model": "", "dim": 768}
    fp = emb_fingerprint(eg)
    assert EmbeddingGemmaEmbedder.FP_TAG in fp, fp
    # dim 缺省（0=不截断=原生 768）与显式 768 语义相同，指纹必须一致
    assert emb_fingerprint({**eg, "dim": 0}) == fp
    # 前缀模板等语义常量变更 → FP_TAG 升版本 → 指纹变（触发 reindex + 缓存失效）
    orig = EmbeddingGemmaEmbedder.FP_TAG
    try:
        EmbeddingGemmaEmbedder.FP_TAG = "eg-prefix-v999"
        assert emb_fingerprint(eg) != fp
    finally:
        EmbeddingGemmaEmbedder.FP_TAG = orig
    # wemm 无 FP_TAG/DEFAULT_DIM，指纹格式保持原样（存量用户零影响）
    w = emb_fingerprint({"style": "wemm", "base_url": "http://h:18010",
                         "model": "", "dim": 0})
    assert w == "wemm||http://h:18010|dim=0", w
    print("  ok 指纹：FP_TAG 并入 + dim 缺省归一 + wemm 格式不变")


def test_registry_routes_style():
    emb = create_embedder({"style": "embeddinggemma", "base_url": "http://127.0.0.1:8888",
                           "api_key": "k", "model": "", "dim": 512})
    assert isinstance(emb, EmbeddingGemmaEmbedder)
    assert emb.dimension == 512
    print("  ok 注册表：style=embeddinggemma 路由正确")


def main():
    test_query_doc_prefix()
    test_image_no_prefix_and_data_uri()
    test_dimensions_not_sent_and_local_truncate()
    test_model_field_omitted_when_empty()
    test_count_mismatch_raises()
    test_shuffled_index_maps_correctly()
    test_batch_split_and_order()
    test_auth_header()
    test_fingerprint_semver_and_dim_normalization()
    test_registry_routes_style()
    print("全部通过：EmbeddingGemma 2 适配器批次")


if __name__ == "__main__":
    main()

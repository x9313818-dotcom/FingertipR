"""向量模型适配器注册表：新增模型 = 本包内加一个适配器文件 + 在 ADAPTERS 注册一行。

适配器契约见 base.BaseEmbedder；META 元数据经 GET /api/config/emb-adapters 下发，
设置页按 META 动态渲染表单——新增适配器前端零改动。
"""
from desktop.backend.embedders.base import BaseEmbedder, EmbError
from desktop.backend.embedders.embeddinggemma import EmbeddingGemmaEmbedder
from desktop.backend.embedders.qwen3vl import Qwen3VlEmbedder
from desktop.backend.embedders.wemm import WemmEmbedder

ADAPTERS: dict[str, type[BaseEmbedder]] = {
    # 注册顺序即设置页下拉顺序；EmbeddingGemma（本机 EG2）是默认推荐通路
    c.STYLE: c for c in (EmbeddingGemmaEmbedder, WemmEmbedder, Qwen3VlEmbedder)
}


def create_embedder(emb: dict | None) -> BaseEmbedder | None:
    """config.json 的 emb 段 → 适配器实例；未配置（无 base_url）返回 None。"""
    if not emb or not emb.get("base_url"):
        return None
    cls = ADAPTERS.get(emb.get("style", "wemm"))
    if cls is None:
        raise ValueError(f"未知向量模型风格: {emb.get('style')}")
    return cls(base_url=emb["base_url"], api_key=emb.get("api_key", ""),
               model=emb.get("model", ""), dimension=emb.get("dim", 0))


def adapters_meta() -> list[dict]:
    """设置页向量模型表单的渲染元数据（注册顺序即下拉顺序）。"""
    return [c.META for c in ADAPTERS.values()]


__all__ = ["ADAPTERS", "BaseEmbedder", "EmbError", "EmbeddingGemmaEmbedder", "Qwen3VlEmbedder",
           "WemmEmbedder", "adapters_meta", "create_embedder"]

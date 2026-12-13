"""千问 qwen3-vl-embedding 适配器（DashScope 原生多模态向量接口）。

POST {base_url}/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding
headers: Authorization: Bearer <api_key>
body: {"model": ..., "input": {"contents": [{"text": ...}] 或 [{"image": "data:image/jpeg;base64,..."}]},
       "parameters": {"dimension": N, "instruct": ...（仅查询侧）}}
    ← {"output": {"embeddings": [{"index": 0, "embedding": [...]}]}}

注意：该接口逐条调用（contents 单文本或单图产出独立向量），内部以小并发提速。
parameters.dimension 可调（256/512/768/1024/1536/2048/2560，默认 1024）；
查询侧带 parameters.instruct（官方文档：检索效果可提升 1–5%），摄入侧不带。

参考：https://platform.qianwenai.com/docs/api-reference/multimodal-embedding/dashscope-multimodal-embedding
（请求格式 2026-09-12 已用真实 API-Key 实测校准：文本/图像独立向量、dimension 生效）
"""
from desktop.backend.embedders.base import BaseEmbedder, b64_image_uri

DASHSCOPE_PATH = "/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding"
_QUERY_INSTRUCT = "Given a search query, retrieve relevant documents that answer the query"


class Qwen3VlEmbedder(BaseEmbedder):
    STYLE = "qwen3vl"
    # 逐条调用限制下用小并发压延迟；并发数保守取 4（限流由重试兜底）
    CONCURRENCY = 4
    DEFAULT_MODEL = "qwen3-vl-embedding"
    DEFAULT_DIM = 1024
    DIM_OPTIONS = [256, 512, 768, 1024, 1536, 2048, 2560]
    META = {
        "style": STYLE,
        "label": "千问 qwen3-vl-embedding（云端 API）",
        "fields": [
            {"key": "base_url", "label": "地址", "type": "text", "required": True,
             "default": "https://dashscope.aliyuncs.com",
             "placeholder": "https://dashscope.aliyuncs.com"},
            {"key": "api_key", "label": "密钥", "type": "password", "required": True,
             "placeholder": "千问平台 API Key（sk-...）"},
            {"key": "model", "label": "模型", "type": "text", "required": True,
             "default": DEFAULT_MODEL, "placeholder": DEFAULT_MODEL},
            {"key": "dim", "label": "维度", "type": "select", "required": True,
             "options": DIM_OPTIONS, "default": DEFAULT_DIM},
        ],
        "notes": "维度越高召回上限越高，存储与 API 耗时也越大；切换维度需重建向量索引。",
    }

    def _embed_texts(self, texts: list[str], is_query: bool) -> list[list[float]]:
        return self._ds_embed([{"text": t} for t in texts], is_query)

    def _embed_images(self, jpeg_blobs: list[bytes]) -> list[list[float]]:
        return self._ds_embed([{"image": b64_image_uri(b)} for b in jpeg_blobs], False)

    def _parameters(self, is_query: bool) -> dict:
        params: dict = {"dimension": self.dimension or self.DEFAULT_DIM}
        if is_query:
            params["instruct"] = _QUERY_INSTRUCT
        return params

    def _ds_embed(self, contents: list[dict], is_query: bool = False) -> list[list[float]]:
        model = self.model or self.DEFAULT_MODEL

        def one(_idx: int, content: dict) -> list[float]:
            payload: dict = {"model": model, "input": {"contents": [content]},
                             "parameters": self._parameters(is_query)}
            data = self._post(
                f"{self.base_url}{DASHSCOPE_PATH}", payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
            return data["output"]["embeddings"][0]["embedding"]

        return self._map_concurrent(contents, one)

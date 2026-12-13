"""WeMM 服务适配器（OpenAI 兼容 /v1/embeddings 接口，本地或自建远程部署均可）。

POST {base_url}/v1/embeddings
    文本：{"input": ["..."], "dimensions": N, "input_type": "query"}（文档侧省略 input_type）
    图像：{"input": [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,..."}}]}
    ← {"data": [{"index": 0, "embedding": [...]}, ...]}
鉴权：Authorization: Bearer <api_key>（2026-09-18 起换标准头，旧 x-embedding-token 服务端仍兼容）。
约束：单批 ≤16 条；dimensions 仅 MRL 档位 64/128/256/512/1024/2048。
注意：input_type 对 WeMM-2B 是接口语义占位（query/document 向量逐位相同）——该模型靠训练
学 query/doc 非对称性，无推理期指令前缀（不同于 BGE/E5 系），2026-09-18 服务端确认预期行为。
注：服务端旧 /embed 接口已于 2026-09-18 下线（返回 404），仅支持本适配器使用的 /v1/embeddings。
"""
from desktop.backend.embedders.base import BaseEmbedder, EmbError, b64_image_uri


class WemmEmbedder(BaseEmbedder):
    STYLE = "wemm"
    # 批间并发（2026-10-16 大规模批次）：远程服务吞吐余量大取 4，顺序由 index 归位保证；
    # httpx.Client 线程安全，限流/故障由 _post 重试与熔断器兜底
    CONCURRENCY = 4
    META = {
        "style": STYLE,
        "label": "WeMM 服务（自部署 /v1/embeddings 接口）",
        "fields": [
            {"key": "base_url", "label": "地址", "type": "text", "required": True,
             "placeholder": "http://<host>:18010"},
            {"key": "api_key", "label": "密钥", "type": "password", "required": False,
             "placeholder": "访问令牌（如服务端启用）"},
        ],
    }

    def _embed_texts(self, texts: list[str], is_query: bool) -> list[list[float]]:
        return self._embed(list(texts), is_query)

    def _embed_images(self, jpeg_blobs: list[bytes]) -> list[list[float]]:
        items = [{"type": "image_url", "image_url": {"url": b64_image_uri(b)}}
                 for b in jpeg_blobs]
        return self._embed(items, is_query=False)

    def _embed(self, items: list, is_query: bool) -> list[list[float]]:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        batches = [items[i : i + self.batch] for i in range(0, len(items), self.batch)]

        def one(_idx: int, batch: list) -> list[list[float]]:
            payload: dict = {"input": batch}
            if is_query:
                payload["input_type"] = "query"
            if self.dimension:
                payload["dimensions"] = self.dimension
            data = self._post(f"{self.base_url}/v1/embeddings", payload, headers=headers)
            got = sorted(data["data"], key=lambda d: d["index"])
            # OpenAI 兼容契约失守（服务端 bug/代理截断）时数量不符：静默 extend 会让
            # chunk i 配上 chunk j 的向量，且错位映射写进 embed_cache 持久污染（重摄入都
            # 修不回）。数量不符即抛（确定性失败），走 permanent 跳过路径（2026-09-28 审查）
            if len(got) != len(payload["input"]):
                raise EmbError(
                    f"embeddings 返回数量不符: 请求 {len(payload['input'])} 条，"
                    f"返回 {len(got)} 条", permanent=True)
            return [d["embedding"] for d in got]

        return [v for batch in self._map_concurrent(batches, one) for v in batch]

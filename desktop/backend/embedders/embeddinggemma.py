"""EmbeddingGemma 2 本地服务适配器（Unsloth Desktop / llama.cpp 系 OpenAI 兼容接口）。

POST {base_url}/v1/embeddings
    文本：{"input": ["<前缀>..."], "model": "..."}
    图像：{"input": [{"content": [{"type": "image_url",
                                   "image_url": {"url": "data:image/jpeg;base64,..."}}]}]}
    ← {"data": [{"index": 0, "embedding": [...]}, ...]}
鉴权：Authorization: Bearer <api_key>（Unsloth Desktop「API settings」里查看；未启用鉴权可留空）。

2026-10-10 实机联调排掉的三个坑（Unsloth Studio v0.1.905-beta 实测）：
1. 图像 input 格式必须是 message 风格 {"content": [image_url 部件]}——平铺的
   {"type": "image_url", ...} 直接 400（"prompt elements must be a string..."）；
   llama.cpp 上游的 <__media__> + image_data 原生格式在此服务端被静默忽略
   （图像不参与编码，不同图向量 cos=1.0），且 media_marker 每次启动随机化，不可用。
   验证方法：语义迥异图两两 cos 应 <1 且跨模态对角线最高。
2. 服务端拒绝 dimensions 参数（400 'dimensions' is not supported）——维度截断只能
   本地 v[:dim]（MRL 性质保证前 N 维合法，基类出口统一重新 L2 归一）。
3. query/document 非对称靠推理期前缀（EG 系官方模板）：查询侧
   "task: search result | query: "，文档侧 "title: none | text: "，图像不加。
   该通路召回异常先查这两个常量。

模型事实：EmbeddingGemma 2 多模态（文图共享 768 维向量空间），MRL 档位 768/512/256/128，
上下文 8192。参考：https://huggingface.co/unsloth/embeddinggemma-2-GGUF
"""
from desktop.backend.embedders.base import BaseEmbedder, EmbError, b64_image_uri

_QUERY_PREFIX = "task: search result | query: "
_DOC_PREFIX = "title: none | text: "


class EmbeddingGemmaEmbedder(BaseEmbedder):
    STYLE = "embeddinggemma"
    # 批间并发（2026-10-16 大规模批次）：本机 llama.cpp 系服务保守取 2——压 HTTP 开销
    # 又不给本地推理进程加压（楔死风险由熔断器兜底）；顺序由 index 归位保证
    CONCURRENCY = 2
    # 语义指纹：前缀模板等影响向量语义的常量变更时升版本——emb_fingerprint 并入此值，
    # 触发 reindex 确认流且 embed_cache 键失效，防旧前缀向量静默滞留（2026-10-10 审查发现）
    FP_TAG = "eg-prefix-v1"
    DEFAULT_DIM = 768
    DIM_OPTIONS = [128, 256, 512, 768]
    META = {
        "style": STYLE,
        "label": "EmbeddingGemma 2（本地服务）",
        "fields": [
            {"key": "base_url", "label": "地址", "type": "text", "required": True,
             "default": "http://127.0.0.1:8888"},
            {"key": "api_key", "label": "密钥", "type": "password", "required": False,
             "placeholder": "Unsloth「API settings」里的 API Key"},
            {"key": "model", "label": "模型", "type": "text", "required": False,
             "placeholder": "留空则不传（服务端固定模型时）"},
            {"key": "dim", "label": "维度", "type": "select", "required": False,
             "default": DEFAULT_DIM, "options": DIM_OPTIONS},
        ],
        "notes": "本机推理零成本、无网络延迟；图像检索路依赖服务端开启多模态输入；"
                 "切换维度需重建索引。",
    }

    def _embed_texts(self, texts: list[str], is_query: bool) -> list[list[float]]:
        prefix = _QUERY_PREFIX if is_query else _DOC_PREFIX
        return self._embed([prefix + t for t in texts])

    def _embed_images(self, jpeg_blobs: list[bytes]) -> list[list[float]]:
        items = [{"content": [{"type": "image_url",
                               "image_url": {"url": b64_image_uri(b)}}]}
                 for b in jpeg_blobs]
        return self._embed(items)

    def _embed(self, items: list) -> list[list[float]]:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        batches = [items[i : i + self.batch] for i in range(0, len(items), self.batch)]

        def one(_idx: int, batch: list) -> list[list[float]]:
            payload: dict = {"input": batch}
            if self.model:
                payload["model"] = self.model
            # 不发 dimensions：Unsloth Studio 拒绝该参数（400），截断全靠 _truncate 本地兜底
            data = self._post(f"{self.base_url}/v1/embeddings", payload, headers=headers)
            got = sorted(data["data"], key=lambda d: d["index"])
            # 数量不符即抛（同 wemm 口径，防 embed_cache 错位污染）
            if len(got) != len(payload["input"]):
                raise EmbError(
                    f"embeddings 返回数量不符: 请求 {len(payload['input'])} 条，"
                    f"返回 {len(got)} 条", permanent=True)
            return [self._truncate(d["embedding"]) for d in got]

        return [v for batch in self._map_concurrent(batches, one) for v in batch]

    def _truncate(self, vec: list[float]) -> list[float]:
        """MRL 本地截断兜底：服务端忽略 dimensions 参数时仍出请求维度。"""
        if self.dimension and len(vec) > self.dimension:
            return vec[: self.dimension]
        return vec

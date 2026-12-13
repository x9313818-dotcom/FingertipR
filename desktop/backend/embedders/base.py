"""向量模型适配器基类：统一接口 + 公共机制（统计 / 重试 / 归一化 / 连通性测试）。

子类只需实现 `_embed_texts` / `_embed_images`（调原始 API 返回向量），
L2 归一化由基类在出口统一保证。

延迟统计（统计页数据源）：embed_texts/embed_images 入口按 text/image/query 三桶
纯内存累计 {calls,items,total_ms,last_ms}（sidecar 生命周期，不落盘）。
stats_kind 是纯本地参数（"query" 覆盖分桶），不透传给服务端——检索行为零变化。
PUT /api/config 重建 client 时由 app 层 import_stats() 迁移计数，防保存配置清统计。

META 类属性是设置页表单渲染元数据（见 registry.adapters_meta）。
"""
import base64
import math
import threading
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx

_RETRY_STATUS = {429, 500, 502, 503, 504}


class EmbError(RuntimeError):
    """embed 调用失败的类型化分类（2026-10-16：熔断/永久判定的事实源）。

    permanent=True：确定性失败（HTTP 4xx 请求内容问题、服务端契约失守）——
    重试无意义、不计熔断；permanent=False：可恢复失败（连接级错误/5xx 打满重试）——
    服务故障形态，pipeline 计入熔断器。分类只在产生点（_post / 适配器数量校验）
    打标，上层一律 isinstance 判定，禁止按消息文本反解（字符串契约静默失效的
    方向恰恰是本批次要修的「服务死透队列空转」，三路审查共识）。"""

    def __init__(self, msg: str, permanent: bool = False):
        super().__init__(msg)
        self.permanent = permanent


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec] if norm > 0 else vec


def _solid_jpeg() -> bytes:
    """8x8 白图 JPEG（test_connection 用）。"""
    import io

    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(buf, "JPEG")
    return buf.getvalue()


def _noise_jpeg() -> bytes:
    """64x64 随机噪声图 JPEG（test_connection 与白图配对做图像编码分辨）。"""
    import io

    from PIL import Image
    img = Image.effect_noise((64, 64), 64).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    return buf.getvalue()


def _tcp_reachable(base_url: str, timeout: float = 3.0) -> bool:
    """原始 socket 探活（不假设服务端有任何 HTTP 端点）。"""
    import socket
    from urllib.parse import urlparse
    try:
        u = urlparse(base_url)
        port = u.port or (443 if u.scheme == "https" else 80)
        with socket.create_connection((u.hostname, port), timeout=timeout):
            return True
    except OSError:
        return False


class BaseEmbedder(ABC):
    STYLE: str = ""
    META: dict = {}

    def __init__(self, base_url: str, api_key: str = "", model: str = "",
                 dimension: int = 0, batch: int = 8, timeout: float = 120.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.dimension = dimension  # 0 = 适配器默认
        self.batch = batch
        self.timeout = timeout
        self._http = httpx.Client(timeout=timeout)
        self._lock = threading.Lock()
        self._stats = self._new_stats()

    @staticmethod
    def _new_stats() -> dict:
        bucket = lambda: {"calls": 0, "items": 0, "total_ms": 0.0, "last_ms": 0.0}
        return {"text": bucket(), "image": bucket(), "query": bucket(),
                "retries": 0, "since": datetime.now(timezone.utc).isoformat()}

    # ---------- 统一接口 ----------

    def embed_texts(self, texts: list[str], is_query: bool = False,
                    stats_kind: str | None = None) -> list[list[float]]:
        t0 = time.perf_counter()
        try:
            return [_normalize(v) for v in self._embed_texts(texts, is_query)]
        finally:
            self._record(stats_kind or ("query" if is_query else "text"),
                         len(texts), t0)

    def embed_images(self, jpeg_blobs: list[bytes],
                     stats_kind: str | None = None) -> list[list[float]]:
        t0 = time.perf_counter()
        try:
            return [_normalize(v) for v in self._embed_images(jpeg_blobs)]
        finally:
            self._record(stats_kind or "image", len(jpeg_blobs), t0)

    @abstractmethod
    def _embed_texts(self, texts: list[str], is_query: bool) -> list[list[float]]:
        """文本批量编码（未归一化，基类出口统一 L2 归一）。"""

    @abstractmethod
    def _embed_images(self, jpeg_blobs: list[bytes]) -> list[list[float]]:
        """图像批量编码（JPEG 字节流；未归一化）。"""

    def _record(self, bucket: str, items: int, t0: float):
        ms = (time.perf_counter() - t0) * 1000
        with self._lock:
            b = self._stats[bucket]
            b["calls"] += 1
            b["items"] += items
            b["total_ms"] += ms
            b["last_ms"] = ms

    def test_connection(self) -> dict:
        """向导页「测试连接」用：文本+图片各编码一次，验证连通性与维度。"""
        # 快速探活：服务不在时立即失败——完整重试退避（1+2+4+8s × 文/图两路）会把
        # 启动 configure 探针挂住 ~30s；本机服务（Unsloth Desktop）开关是日常动作
        if not _tcp_reachable(self.base_url):
            return {"ok": False, "detail": f"无法连接 {self.base_url}（服务未启动或地址不对）"}
        try:
            t0 = time.time()
            v1 = self.embed_texts(["连接测试"])
        except Exception as e:
            return {"ok": False, "detail": str(e)[:300]}
        text_dim = len(v1[0])
        # 两张内容迥异的图（纯白/随机噪声），向量必须可分——「200 + 维度合理」检不出
        # 图像输入被服务端静默忽略的假成功（2026-10-10 Unsloth Studio 实踩：
        # 错误格式的图像请求返回 200、768 维、任意两图 cos=1.0）
        try:
            va, vb = self.embed_images([_solid_jpeg(), _noise_jpeg()])
        except Exception as e:
            # 文本路已通但图像挂：必须带回 text_dim——「服务端被换成纯文本模型」正是
            # 文本通、图像 400 的场景（2026-10-11 bge-small 顶替 EG2 实踩），app 层靠它
            # 做维度错配浮出；只报 ok=False 会把唯一线索吞掉
            return {"ok": False, "text_dim": text_dim,
                    "detail": f"图像向量编码失败: {str(e)[:240]}"}
        try:
            sim = sum(x * y for x, y in zip(va, vb))  # 出口已归一，点积即余弦
            if sim > 0.999:
                return {"ok": False, "text_dim": text_dim,
                        "detail": f"图像编码疑似未生效：两张不同图向量几乎相同（cos={sim:.4f}），"
                                  f"服务端可能未开启多模态输入或图像格式不被支持"}
            return {"ok": True, "text_dim": text_dim, "image_dim": len(va),
                    "latency_s": round(time.time() - t0, 2)}
        except Exception as e:
            return {"ok": False, "text_dim": text_dim, "detail": str(e)[:300]}

    @property
    def stats(self) -> dict:
        """分桶统计快照（avg_ms 出口处计算）。纯内存，sidecar 生命周期。"""
        with self._lock:
            snap = {"text": dict(self._stats["text"]), "image": dict(self._stats["image"]),
                    "query": dict(self._stats["query"]),
                    "retries": self._stats["retries"], "since": self._stats["since"]}
        for b in ("text", "image", "query"):
            c = snap[b]["calls"]
            snap[b]["avg_ms"] = round(snap[b]["total_ms"] / c, 1) if c else 0.0
            snap[b]["last_ms"] = round(snap[b]["last_ms"], 1)
            del snap[b]["total_ms"]
        return snap

    def import_stats(self, prev: dict):
        """从旧 client 迁移累计计数（PUT /api/config 重建 client 时防清零）。"""
        if not prev or "text" not in prev:
            return
        with self._lock:
            for b in ("text", "image", "query"):
                for k in ("calls", "items", "total_ms", "last_ms"):
                    if k in prev[b]:
                        self._stats[b][k] = prev[b][k]
            self._stats["retries"] = prev.get("retries", 0)
            if prev.get("since"):
                self._stats["since"] = prev["since"]

    def raw_stats(self) -> dict:
        """供 import_stats 迁移用的原始结构（含 total_ms）。"""
        with self._lock:
            return {"text": dict(self._stats["text"]), "image": dict(self._stats["image"]),
                    "query": dict(self._stats["query"]),
                    "retries": self._stats["retries"], "since": self._stats["since"]}

    # ---------- 公共 ----------

    CONCURRENCY = 4  # 批间/条间并发数（适配器按服务形态覆盖：本机 llama.cpp 系保守取小值）

    def _map_concurrent(self, units: list, worker) -> list:
        """有序并发 map：units 逐个（或逐批）交 worker 执行，结果按下标归位保序。
        len==1 短路直跑（单批不建池）；异常由 pool.map 原样传播（EmbError 分类随之带上去）。
        三个适配器共用的唯一并发骨架——并发相关的修复只改这里（2026-10-16 审查共识）。"""
        if len(units) == 1:
            return [worker(0, units[0])]
        out: list = [None] * len(units)

        def run(i: int, u):
            out[i] = worker(i, u)

        with ThreadPoolExecutor(max_workers=self.CONCURRENCY) as pool:
            list(pool.map(lambda t: run(*t), enumerate(units)))
        return out

    def _post(self, url: str, payload: dict, headers: dict | None = None) -> dict:
        last: Exception | None = None
        for attempt in range(4):  # 1 + 3 次退避重试
            try:
                r = self._http.post(url, json=payload, headers=headers or {})
            except Exception as e:
                last = e  # 连接级错误：可重试
            else:
                if r.status_code in _RETRY_STATUS:
                    last = httpx.HTTPStatusError(f"HTTP {r.status_code}: {r.text[:200]}",
                                                 request=r.request, response=r)
                elif r.status_code >= 400:
                    # 4xx（除 429）是确定性错误不重试；必须带响应体——服务端拒绝原因
                    # （如 'dimensions' is not supported）是定位格式回归的唯一线索，
                    # raise_for_status 的消息不含 body（2026-10-10 实机踩坑）
                    raise EmbError(f"向量 API HTTP {r.status_code}: {r.text[:300]}",
                                   permanent=True)
                else:
                    return r.json()
            with self._lock:
                self._stats["retries"] += 1
            time.sleep(min(2 ** attempt, 8))
        raise EmbError(f"向量 API 调用失败（重试 3 次后）: {last}", permanent=False)


def b64_image_uri(jpeg_blob: bytes) -> str:
    """JPEG 字节流 → DashScope 系接口的 data URI。"""
    return "data:image/jpeg;base64," + base64.b64encode(jpeg_blob).decode()

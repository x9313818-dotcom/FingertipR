"""FingertipR MCP server：把 sidecar 检索能力以 MCP stdio 协议暴露给本机智能体。

生命周期：由 MCP 客户端（Claude Code / Cursor 等）按 stdio 拉起，客户端退出即死，无状态。
本进程是纯 HTTP 客户端，不含任何检索逻辑（检索链路零改动，召回基线不受影响）。

连接策略（对 tool 层透明）：
- attach：读 <数据目录>/runtime.json（桌面 app 在跑且开关打开时由 sidecar 落盘）→
  /health + 带 token /api/status 探活，全过则直连运行中的桌面实例（零额外进程）；
- spawn：探活失败则自起一个只读 sidecar（JIANSUO_READONLY=1 + NO_WATCH，动态端口 +
  握手行解析拿 port），本进程退出时 terminate 回收。
- attach 的桌面实例中途退出 → 下次调用连接失败时重决策（重 attach 或转 spawn）。

纪律（stdio 纯净是生命线）：
- 本进程 stdout 只走 MCP 协议字节，任何日志一律 stderr；
- spawn 的子进程 stdout 握手后持续 drain（子进程日志不停，64KB 管道撑满会卡死
  sidecar），且绝不透传到本进程 stdout；
- token 只进内存与请求头，不进日志、不进 tool 返回值。

接入闸门：每次 tool 调用前重读 config.json 的 agent.enabled（小文件开销忽略）——
设置页关开关即刻生效，attach/spawn 两模式同口径。
"""
import atexit
import base64
import json
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent

from desktop.backend import desk_settings

_DISABLED = ("FingertipR 智能体接入未开启：请在 FingertipR 桌面应用的「设置 → 智能体接入」"
             "中打开开关后重试。")

mcp = MCPServer("jiansuo")


def _enabled() -> bool:
    """每次调用重读 config.json：设置页关开关即刻生效，不留会话内缓存。"""
    try:
        return bool((desk_settings.load().get("agent") or {}).get("enabled"))
    except Exception:
        return False


class SidecarConn:
    """attach/spawn 双模式连接管理（惰性：首次 tool 调用时才决策，连接断开后重决策）。"""

    def __init__(self):
        self._client: httpx.Client | None = None
        self._child: subprocess.Popen | None = None  # spawn 模式的子进程（attach 为 None）

    @staticmethod
    def _mk_client(port: int, token: str) -> httpx.Client:
        return httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=120.0,
                            headers={"x-jiansuo-token": token,
                                     "x-jiansuo-client": "mcp"})

    @staticmethod
    def _probe(port: int, token: str, retries: int = 3) -> bool:
        """/health 通 + 带 token /api/status 200 才算活。retries 容忍桌面 app 启动竞态
        （runtime.json 先于 uvicorn 就绪落盘的 1-2s 窗口）。"""
        for i in range(retries):
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=3.0) as c:
                    if c.get("/health").status_code != 200:
                        return False
                    return c.get("/api/status",
                                 headers={"x-jiansuo-token": token}).status_code == 200
            except httpx.HTTPError:
                if i + 1 < retries:
                    time.sleep(0.5)
        return False

    def _attach(self) -> bool:
        try:
            info = json.loads(desk_settings.runtime_path().read_text(encoding="utf-8"))
            port, token = int(info["port"]), str(info["token"])
        except (OSError, ValueError, KeyError, TypeError):
            return False  # 文件不存在/损坏
        if not self._probe(port, token):
            # stale runtime.json（Windows 强杀退出后残留是常态）：按实例不在处理
            return False
        self._client = self._mk_client(port, token)
        print(f"[jiansuo-mcp] attach 到运行中的桌面实例 :{port}", file=sys.stderr)
        return True

    def _spawn(self) -> bool:
        token = secrets.token_urlsafe(24)
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--port", "0", "--token", token]
        else:
            # 按 __main__.py 绝对路径直跑（__main__ 自带 sys.path 就位，不依赖 cwd）
            cmd = [sys.executable, str(Path(__file__).resolve().parent / "__main__.py"),
                   "--port", "0", "--token", token]
        env = dict(os.environ)
        env.update(JIANSUO_NO_WATCH="1", JIANSUO_READONLY="1",
                   PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=env,
                                    text=True, encoding="utf-8", errors="replace")
        except OSError as e:
            print(f"[jiansuo-mcp] spawn sidecar 失败: {e}", file=sys.stderr)
            return False
        # 握手行逐行解析（跳过非 JSON 行，同 Electron main.ts 模式）；读到端口后
        # 本线程持续 drain 并丢弃——防管道撑满卡死 sidecar，且不透传到本进程 stdout
        q: queue.Queue[str | None] = queue.Queue()
        handshaken = threading.Event()

        def drain():
            try:
                for line in proc.stdout:
                    if not handshaken.is_set():
                        q.put(line)
            except (ValueError, OSError):
                pass
            finally:
                if not handshaken.is_set():
                    q.put(None)

        threading.Thread(target=drain, daemon=True).start()
        port = None
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                line = q.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                break
            if line is None:  # 子进程 stdout 关闭（启动失败退出）
                break
            try:
                hs = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(hs.get("port"), int) and hs.get("token"):
                port = hs["port"]
                break
        handshaken.set()
        if port is None:
            proc.kill()
            print("[jiansuo-mcp] sidecar 握手超时或启动失败", file=sys.stderr)
            return False
        # /health 就绪轮询（启动探针等动作可能要几秒，同 eval 隔离脚本口径）
        while time.time() < deadline:
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2.0) as c:
                    if c.get("/health").status_code == 200:
                        self._client = self._mk_client(port, token)
                        self._child = proc
                        print(f"[jiansuo-mcp] 已 spawn 只读实例 :{port}（pid {proc.pid}）",
                              file=sys.stderr)
                        return True
            except httpx.HTTPError:
                pass
            time.sleep(1.0)
        proc.kill()
        print("[jiansuo-mcp] sidecar 就绪超时", file=sys.stderr)
        return False

    def _reset(self):
        self._client = None
        if self._child is not None:
            if self._child.poll() is None:
                self._child.terminate()
                try:
                    self._child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self._child.kill()
            self._child = None

    def ensure(self) -> bool:
        if self._client is not None:
            return True
        return self._attach() or self._spawn()

    def request(self, method: str, path: str, tool: str = "", **kw) -> httpx.Response:
        """带一次重决策重试的请求：attach 的桌面实例中途退出 → 重 attach 或转 spawn。"""
        last_err: Exception | None = None
        for _ in range(2):
            if not self.ensure():
                raise RuntimeError("无法连接 FingertipR 检索服务"
                                   "（桌面实例探活失败，只读实例也启动失败）")
            try:
                r = self._client.request(method, path,
                                         headers={"x-jiansuo-tool": tool}, **kw)
                if r.status_code >= 400:
                    raise RuntimeError(f"FingertipR {path} 返回 {r.status_code}：{r.text[:200]}")
                return r
            except httpx.HTTPError as e:
                last_err = e
                self._reset()  # 连接断开：下轮重决策
        raise RuntimeError(f"FingertipR 服务连接失败：{last_err}")


CONN = SidecarConn()
atexit.register(CONN._reset)  # MCP 客户端退出 → 回收 spawn 的只读实例


# ---------- Tools ----------

@mcp.tool()
def jiansuo_search(query: str, top_k: int = 8, modality: str = "all") -> dict:
    """检索用户的 FingertipR 个人知识库（文档全文 + 渲染页图双模态召回）。

    何时用：问题涉及用户自己的文档、工作资料、合同、报告、产品规格、笔记等个人知识库
    内容时，先调本工具检索再回答，不要凭记忆猜测。返回每张卡片含 file（文件名）、
    file_hash、text_score/image_score（两路尺度不同，各自解读）、命中片段（text 截断）。
    需要完整段落 → jiansuo_get_chunk；命中 modality=image 或内容来自扫描件/复杂表格
    → jiansuo_get_page_image 直接看页面原貌。

    modality: "all"（默认，文本+图像两路）| "text"（只文本块）| "image"（只页图/图片）。
    以图搜图本期不暴露：MCP 工具入参传大 base64 体验差、场景少，留扩展位。
    """
    if not _enabled():
        return {"error": _DISABLED}
    top_k = max(1, min(int(top_k), 50))
    body = {"query": query, "top_k": top_k, "image_k": 0 if modality == "text" else 8}
    try:
        r = CONN.request("POST", "/api/search", tool="jiansuo_search", json=body).json()
    except RuntimeError as e:
        return {"error": str(e)}
    cards = []
    for c in r.get("cards", []):
        hits = c.get("hits", [])
        if modality == "image":
            hits = [h for h in hits if h.get("modality") == "image"]
        elif modality == "text":
            hits = [h for h in hits if h.get("modality") != "image"]
        if not hits:
            continue
        cards.append({
            "file": c.get("source"), "file_hash": c.get("file_hash"),
            "text_score": c.get("text_score"), "image_score": c.get("image_score"),
            "keyword_hit": c.get("keyword_hit"), "weak": c.get("weak"),
            "hits": [{"page": h.get("page"), "modality": h.get("modality"),
                      "text": (h.get("text") or "")[:300],
                      "chunk_id": h.get("chunk_id"),
                      "has_page_image": bool(h.get("page_img_path"))}
                     for h in hits[:5]],
        })
    return {"count": len(cards), "cards": cards,
            "no_exact_match": r.get("no_exact_match", False),
            "vector_strong": r.get("vector_strong", False)}


@mcp.tool()
def jiansuo_get_chunk(chunk_id: str) -> dict:
    """按 chunk_id 取检索命中片段的完整文本与父块上下文（chunk_id 来自 jiansuo_search
    结果）。命中片段被截断或需要更多上下文时用。"""
    if not _enabled():
        return {"error": _DISABLED}
    try:
        r = CONN.request("GET", f"/api/chunk/{chunk_id}", tool="jiansuo_get_chunk").json()
    except RuntimeError as e:
        return {"error": str(e)}
    return {k: r.get(k) for k in ("source", "page", "text", "parent_text",
                                  "file_hash", "modality", "chunk_id")}


@mcp.tool()
def jiansuo_get_page_image(file_hash: str, page: int):
    """取某文件某页的渲染页图（JPEG）。检索命中 modality=image，或内容来自扫描件、
    复杂表格、图纸时调用——直接看页面原貌（纯文本抽取会丢失版式与图片信息）。
    file_hash 与 page 来自 jiansuo_search 结果。"""
    if not _enabled():
        return {"error": _DISABLED}
    try:
        r = CONN.request("GET", f"/api/page/{file_hash}/{int(page)}",
                         tool="jiansuo_get_page_image")
    except RuntimeError as e:
        return {"error": str(e)}
    return ImageContent(type="image", data=base64.b64encode(r.content).decode(),
                        mime_type="image/jpeg")


@mcp.tool()
def jiansuo_open(file_hash: str, reveal: bool = False) -> dict:
    """用系统默认应用打开知识库原文件（reveal=True 打开所在目录并选中文件）。
    用户说「打开这份文件」「带我去原文件」时用；file_hash 来自 jiansuo_search 结果。"""
    if not _enabled():
        return {"error": _DISABLED}
    try:
        r = CONN.request("POST", "/api/open", tool="jiansuo_open",
                         json={"file_hash": file_hash, "reveal": bool(reveal)}).json()
    except RuntimeError as e:
        return {"error": str(e)}
    return {"ok": True, "path": r.get("path")}


@mcp.tool()
def jiansuo_status() -> dict:
    """查看 FingertipR 知识库索引状态（文件数、chunk 数、向量配置、异常标记与处置引导）。
    检索结果异常（空结果/怀疑索引过期/用户问「知识库现在什么状态」）时先调它诊断。"""
    if not _enabled():
        return {"error": _DISABLED}
    try:
        st = CONN.request("GET", "/api/status", tool="jiansuo_status").json()
    except RuntimeError as e:
        return {"error": str(e)}
    out = {k: st.get(k) for k in ("files", "chunks", "emb_configured", "needs_reindex",
                                  "root_missing", "emb_dim_mismatch", "knowledge_dir")}
    hint = None
    if not out["emb_configured"]:
        hint = "向量服务未配置：请提示用户打开 FingertipR 桌面应用，在设置页完成向量配置"
    elif out["root_missing"]:
        hint = "知识目录不存在（可能被改名/移动）：请提示用户打开 FingertipR 桌面应用处理"
    elif out["emb_dim_mismatch"]:
        hint = ("向量维度错配（服务端模型与索引不一致）：请提示用户在 FingertipR 设置页"
                "测试连接并重建索引")
    elif out["needs_reindex"]:
        hint = "向量模型已切换待重建：请提示用户在 FingertipR 设置页确认并重建索引"
    out["hint"] = hint
    return out


def main():
    print("[jiansuo-mcp] MCP server 启动（stdio）", file=sys.stderr)
    mcp.run()  # 默认 stdio 传输

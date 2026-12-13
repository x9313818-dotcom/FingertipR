"""MCP 智能体接入回归测试（2026-10-13 问答下线 MCP 化批次）。

真实进程级：隔离 JIANSUO_DATA_DIR 起宿主 sidecar（固定端口/token）+ spawn --mcp
子进程走 stdio 握手调工具。不依赖真实向量服务（jiansuo_status 不需要 emb；
search 精简映射用 mock 的 CONN.request）。

覆盖：
- runtime.json：开关开 → 落盘 {port,token,pid}；pid 匹配才删；开关关 → 启动清 stale
- attach：宿主在 → MCP 调 jiansuo_status 直连宿主（宿主侧 /api/agent/status 计到调用，
  且 SidecarConn._child 为 None 即未 spawn）
- spawn fallback：stale runtime.json（指向死端口）→ 自起只读实例，只读门生效（PUT 403）
- agent.enabled 闸门：关 → tool 返回引导文案（不发起连接）
- jiansuo_search 精简映射：mock /api/search 响应 → 卡片精简 + 文本截断 + modality 过滤

用法：用 desktop/backend/.venv 里的 python 跑 eval/test_mcp_server.py（仓库根目录下运行）
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # 中文 Windows 控制台 GBK
except (AttributeError, OSError):
    pass

import httpx

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable  # 当前解释器（即项目 venv 的 python），不硬编码平台路径
HOST_PORT = 18441
HOST_TOKEN = "mcp-test-host"

from desktop.backend import desk_settings  # noqa: E402


def _mk_data_dir(agent_enabled: bool) -> Path:
    d = Path(tempfile.mkdtemp(prefix="jiansuo-mcp-test-"))
    (d / "config.json").write_text(json.dumps({
        "version": 1, "knowledge_dir": "", "emb": None, "llm": None,
        "watch": {"enabled": True, "debounce_s": 2.0}, "log_dir": "",
        "expiry": {"months": 0}, "agent": {"enabled": agent_enabled},
    }), encoding="utf-8")
    return d


def _start_host(data_dir: Path) -> subprocess.Popen:
    env = dict(os.environ, JIANSUO_DATA_DIR=str(data_dir), JIANSUO_NO_WATCH="1",
               PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    proc = subprocess.Popen(
        [PY, "-m", "desktop.backend", "--port", str(HOST_PORT),
         "--token", HOST_TOKEN, "--no-watch"],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            if httpx.get(f"http://127.0.0.1:{HOST_PORT}/health", timeout=2).status_code == 200:
                return proc
        except httpx.TransportError:
            time.sleep(0.5)
    proc.kill()
    raise RuntimeError("宿主 sidecar 未起来")


def _stop(proc: subprocess.Popen):
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


async def _mcp_call(data_dir: Path, tool: str, args: dict) -> dict:
    """spawn 一个 --mcp 进程，initialize + 调一个 tool，返回结构化结果。"""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    env = dict(os.environ, JIANSUO_DATA_DIR=str(data_dir),
               PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    params = StdioServerParameters(
        command=PY, args=[str(ROOT / "desktop" / "backend" / "__main__.py"), "--mcp"],
        env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            r = await session.call_tool(tool, args)
            if r.structured_content is not None:
                return r.structured_content
            return json.loads(r.content[0].text)


def test_runtime_file():
    with tempfile.TemporaryDirectory() as td:
        os.environ["JIANSUO_DATA_DIR"] = td
        desk_settings.write_runtime(12345, "tok")
        info = json.loads(desk_settings.runtime_path().read_text(encoding="utf-8"))
        assert info["port"] == 12345 and info["token"] == "tok"
        assert info["pid"] == os.getpid()
        desk_settings.remove_runtime()  # pid 匹配 → 删
        assert not desk_settings.runtime_path().exists()
        # 别人的 pid → 不删（防误删后来者）
        desk_settings.write_runtime(12345, "tok")
        p = desk_settings.runtime_path()
        info = json.loads(p.read_text(encoding="utf-8"))
        info["pid"] = os.getpid() + 99999
        p.write_text(json.dumps(info), encoding="utf-8")
        desk_settings.remove_runtime()
        assert p.exists(), "pid 不匹配时不应删除"
        desk_settings.clear_runtime()  # 无条件清（开关关闭路径）
        assert not p.exists()
    print("  ok runtime.json：写入/pid 匹配删除/无条件清理")


def test_attach_and_gate():
    """宿主在（开关开）→ MCP attach 直连；开关关 → tool 返回引导文案。"""
    data_dir = _mk_data_dir(agent_enabled=True)
    host = _start_host(data_dir)
    try:
        # 宿主侧：开关开 → runtime.json 已落盘
        assert (data_dir / "runtime.json").exists(), "开关开时宿主应落盘 runtime.json"
        st = asyncio.run(asyncio.wait_for(
            _mcp_call(data_dir, "jiansuo_status", {}), timeout=60))
        assert "error" not in st, f"attach 调用失败: {st}"
        assert st["emb_configured"] is False and "files" in st
        # attach 证据：宿主计到了这次 MCP 调用（spawn 模式会起新实例，宿主无感知）
        time.sleep(0.5)
        act = httpx.get(f"http://127.0.0.1:{HOST_PORT}/api/agent/status",
                        headers={"x-jiansuo-token": HOST_TOKEN}, timeout=5).json()
        assert act["calls_today"] >= 1 and act["last_tool"] == "jiansuo_status", act
        print("  ok attach：MCP 直连宿主实例（宿主侧计到调用）")
    finally:
        _stop(host)

    # 开关关：tool 返回引导文案，不发起连接
    off_dir = _mk_data_dir(agent_enabled=False)
    st = asyncio.run(asyncio.wait_for(
        _mcp_call(off_dir, "jiansuo_status", {}), timeout=60))
    assert "error" in st and "未开启" in st["error"], st
    assert not (off_dir / "runtime.json").exists(), "开关关时不应写 runtime.json"
    print("  ok agent.enabled 闸门：关闭时返回引导文案，且不落 runtime.json")

    import shutil
    shutil.rmtree(data_dir, ignore_errors=True)
    shutil.rmtree(off_dir, ignore_errors=True)


def test_spawn_fallback():
    """stale runtime.json（死端口）→ SidecarConn 转 spawn 只读实例，只读门生效。"""
    data_dir = _mk_data_dir(agent_enabled=True)
    # 写一份指向死端口的 stale 文件（Windows 强杀退出后的常态残留）
    (data_dir / "runtime.json").write_text(json.dumps(
        {"port": 19999, "token": "dead", "pid": 99999, "started_at": 0}), encoding="utf-8")
    os.environ["JIANSUO_DATA_DIR"] = str(data_dir)
    from desktop.backend import mcp_server
    conn = mcp_server.SidecarConn()
    try:
        r = conn.request("GET", "/api/status", tool="jiansuo_status")
        assert r.status_code == 200
        assert conn._child is not None, "stale 时应 spawn 只读实例"
        assert conn._child.poll() is None, "spawn 的实例应存活"
        # 只读门：PUT 配置 403（request 对 4xx 抛 RuntimeError）
        try:
            conn.request("PUT", "/api/config",
                         json={"knowledge_dir": "", "emb": {}})
            raise AssertionError("只读实例 PUT 应被拒绝")
        except RuntimeError as e:
            assert "403" in str(e), e
        print("  ok spawn fallback：stale → 自起只读实例，PUT 配置 403")
    finally:
        conn._reset()  # 回收子进程
        assert conn._child is None
        import shutil
        shutil.rmtree(data_dir, ignore_errors=True)


def test_search_mapping():
    """jiansuo_search 精简映射：mock CONN.request 喂假 /api/search 响应。"""
    os.environ.setdefault("JIANSUO_DATA_DIR", tempfile.mkdtemp(prefix="jiansuo-mcp-map-"))
    from desktop.backend import mcp_server

    fake_card = {
        "file_hash": "abc123", "source": "规格表.xlsx", "thumb_path": None,
        "best_score": 0.6, "text_score": 0.61, "image_score": 0.4,
        "has_text_hit": True, "keyword_hit": False, "weak": False,
        "hits": [
            {"chunk_id": "c1", "page": 2, "score": 0.61, "modality": "text",
             "text": "文" * 500, "page_img_path": None, "keyword": False,
             "matched_terms": []},
            {"chunk_id": "c2", "page": 2, "score": 0.4, "modality": "image",
             "text": "", "page_img_path": "pages/abc123/p2.jpg", "keyword": False,
             "matched_terms": []},
        ],
    }

    class _Resp:
        def json(self):
            return {"count": 1, "cards": [fake_card],
                    "no_exact_match": False, "vector_strong": True}

    captured = {}

    class _FakeConn:
        def request(self, method, path, tool="", **kw):
            captured.update(method=method, path=path, tool=tool, **kw)
            return _Resp()

    orig_conn, orig_enabled = mcp_server.CONN, mcp_server._enabled
    mcp_server.CONN = _FakeConn()
    mcp_server._enabled = lambda: True
    try:
        out = mcp_server.jiansuo_search("装箱规则", top_k=5)
        assert captured["json"]["image_k"] == 8  # all 默认带图像路
        card = out["cards"][0]
        assert card["file"] == "规格表.xlsx" and card["text_score"] == 0.61
        assert len(card["hits"][0]["text"]) == 300, "文本应截断 300 字符"
        assert card["hits"][1]["has_page_image"] is True
        assert "thumb_path" not in card and "best_score" not in card, "不应回传原始 Card 字段"
        # modality=text → image_k=0 且滤掉图像命中
        out_t = mcp_server.jiansuo_search("装箱规则", modality="text")
        assert captured["json"]["image_k"] == 0
        assert all(h["modality"] != "image" for h in out_t["cards"][0]["hits"])
        # modality=image → 只留图像命中
        out_i = mcp_server.jiansuo_search("装箱规则", modality="image")
        assert all(h["modality"] == "image" for h in out_i["cards"][0]["hits"])
        print("  ok jiansuo_search：精简映射 + 300 字符截断 + modality 过滤")
    finally:
        mcp_server.CONN, mcp_server._enabled = orig_conn, orig_enabled


def main():
    tests = [test_runtime_file, test_search_mapping, test_attach_and_gate,
             test_spawn_fallback]
    for t in tests:
        print(f"[test] {t.__name__}", flush=True)
        t()
    print(f"\n全部 {len(tests)} 个用例通过")


if __name__ == "__main__":
    main()

"""冻结产物 --mcp 冒烟：spawn jiansuo-server --mcp，MCP initialize + list_tools，
断言五个 jiansuo_ 工具在列。CI 打包流水线与本地打包验证共用——
单 exe 双模式（uvicorn / MCP stdio）的冻结回归只有这条能守。

用法：python eval/_smoke_mcp_frozen.py [jiansuo-server 路径]
      缺省路径 desktop/dist/backend/jiansuo-server.exe（仓库根下执行）
退出码：0 通过；1 失败（原因打 stderr）。
"""
import asyncio
import os
import sys
import tempfile

EXPECTED = {"jiansuo_search", "jiansuo_get_chunk", "jiansuo_get_page_image",
            "jiansuo_open", "jiansuo_status"}


async def _run(exe: str) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = dict(os.environ)
    env["JIANSUO_DATA_DIR"] = tempfile.mkdtemp(prefix="jiansuo-mcp-smoke-")
    env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    params = StdioServerParameters(command=exe, args=["--mcp"], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            missing = EXPECTED - tools
            if missing:
                raise SystemExit(f"工具缺失：{sorted(missing)}；实际：{sorted(tools)}")
            print(f"[smoke] --mcp 握手 OK，工具齐全：{sorted(tools)}")


def main() -> int:
    exe = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(__file__), "..", "desktop", "dist", "backend", "jiansuo-server.exe")
    if not os.path.exists(exe):
        print(f"[smoke] 冻结产物不存在：{exe}", file=sys.stderr)
        return 1
    try:
        asyncio.run(asyncio.wait_for(_run(os.path.abspath(exe)), timeout=90))
    except Exception as e:
        print(f"[smoke] --mcp 冒烟失败：{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

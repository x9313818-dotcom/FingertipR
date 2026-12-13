"""FingertipR sidecar 入口：解析端口/令牌 → 配置补丁 → 启动 uvicorn + watcher。

启动顺序有硬约束：desk_settings.apply() 必须在任何 ingest/config 导入之前完成
（共享模块存在 from-import 早绑定）。因此本模块只做最小导入，重活都在 app.py。

启动后向 stdout 打印一行 JSON：{"port": N, "token": "..."}（Electron 主进程读取握手）。

--mcp：变身 MCP stdio 服务（智能体接入，见 mcp_server.py），不起 uvicorn。
该分支必须最前置——log_maintenance 会 Tee stdout（污染 JSON-RPC），
uvicorn/fastapi/ingest 重导入会拖慢 MCP 客户端的每次拉起。
"""
import argparse
import atexit
import json
import os
import secrets
import sys
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)  # 0=随机
    ap.add_argument("--token", default="")          # 缺省自动生成
    ap.add_argument("--no-watch", action="store_true")
    ap.add_argument("--mcp", action="store_true")   # MCP stdio 模式（智能体接入）
    args = ap.parse_args()

    # MCP 注册命令按脚本绝对路径直跑（不带 cwd），仓库根未必在 sys.path——按 __file__ 就位
    repo_root = str(Path(__file__).resolve().parents[2])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    if args.mcp:
        # stdio 纯净是 MCP 的生命线：日志全走 stderr；reconfigure 防 Windows GBK 控制台
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError):
                pass
        from desktop.backend import mcp_server
        mcp_server.main()
        return

    token = args.token or secrets.token_urlsafe(24)

    # 1. 配置补丁（必须先于共享模块导入）
    from desktop.backend import desk_settings, log_maintenance
    cfg = desk_settings.load()

    # 日志：48h 清理 + stdout/stderr 双写 sidecar.log（握手行经 Tee 仍达 Electron 管道）
    log_maintenance.install(desk_settings.log_dir_of(cfg))

    # 先占端口确定值，供握手与自回环地址
    import socket
    if args.port == 0:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
    else:
        port = args.port
    os.environ["JIANSUO_PORT"] = str(port)
    desk_settings.apply(cfg)

    # 2. 补丁就位后再导入重模块（ingest/config 的 from-import 绑定此刻生效）
    from ingest import chunker
    chunker.set_token_counter(_char_token_counter)  # 免 transformers 依赖

    # watcher 由 app.configure 在 knowledge_dir 已配置时启动；--no-watch 供测试关闭
    if args.no_watch:
        os.environ["JIANSUO_NO_WATCH"] = "1"

    from desktop.backend import app as app_mod
    app_mod.configure(cfg, token, port)

    # 4. 握手行 + 起服务（emit_raw 绕过 Tee：token 不落 sidecar.log）
    log_maintenance.emit_raw(json.dumps({"port": port, "token": token}))

    # 智能体接入握手文件：仅桌面（非只读）实例且开关打开时落盘。MCP spawn 的只读实例
    # 不写——它的生命周期跟着拉起它的 MCP 客户端走，被别的客户端 attach 会被连坐杀掉。
    # 开关关闭时清 stale 文件，切断 attach 路径
    if os.environ.get("JIANSUO_READONLY") != "1":
        if (cfg.get("agent") or {}).get("enabled"):
            desk_settings.write_runtime(port, token)
            atexit.register(desk_settings.remove_runtime)
        else:
            desk_settings.clear_runtime()

    import uvicorn
    uvicorn.run(app_mod.app, host="127.0.0.1", port=port, log_level="warning")


def _char_token_counter(text: str) -> int:
    """字符估算 token 数（CJK 1 字≈1 token，其余 4 字符≈1 token）。"""
    cjk = sum(1 for c in text if "一" <= c <= "鿿")
    return cjk + (len(text) - cjk) // 4


if __name__ == "__main__":
    main()

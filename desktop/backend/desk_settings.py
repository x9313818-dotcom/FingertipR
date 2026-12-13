"""FingertipR 桌面版配置体系：config.json（用户目录）→ config.settings 热补丁。

职责：
- 定位数据目录（Windows: %APPDATA%/JianSuo，mac: ~/Library/Application Support/JianSuo）；
- 读写 config.json（0600，密钥只在用户目录）；
- apply()：把配置打进 config.settings 模块属性 + os.environ，
  使共享代码（ingest 导入期读常量）拿到桌面值。
  **必须先于 ingest 的导入调用**（from-import 早绑定约束）。

配置即改即生效（embedding 客户端重建）；
向量模型指纹变化 → needs_reindex 标记（调用方提示重建，不自动清库）。
"""
import json
import os
import sys
from pathlib import Path

# 品牌改名不改此名（0.4.0 起对外 FingertipR）：数据目录/单实例锁身份都锚在它上——
# electron/main.ts 启动早期把 userData 钉到同一目录，改这里必须双端同步，否则
# 新旧实例互斥失效、双 sidecar 抢同一数据目录。
APP_NAME = "JianSuo"
CONFIG_VERSION = 1


def data_dir() -> Path:
    override = os.environ.get("JIANSUO_DATA_DIR")  # 开发/测试覆盖（正式版不设）
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path.home() / "Library" / "Application Support"
    return base / APP_NAME


def config_path() -> Path:
    return data_dir() / "config.json"


def _defaults() -> dict:
    return {"version": CONFIG_VERSION, "knowledge_dir": "", "emb": None, "llm": None,
            "watch": {"enabled": True, "debounce_s": 2.0}, "log_dir": "",
            "expiry": {"months": 0}, "agent": {"enabled": False}}


def load() -> dict:
    p = config_path()
    if not p.exists():
        return _defaults()
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        # 配置损坏（如断电写了一半）：备份后回退默认，不让 sidecar 启动即崩
        backup = p.with_suffix(".json.bak")
        backup.write_bytes(p.read_bytes())
        return _defaults()


def log_dir_of(cfg: dict) -> Path:
    """日志目录：config.json log_dir 缺省/为空 → <数据目录>/logs。"""
    custom = (cfg.get("log_dir") or "").strip()
    return Path(custom) if custom else data_dir() / "logs"


def save(cfg: dict):
    d = data_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "pages").mkdir(exist_ok=True)
    (d / "thumbs").mkdir(exist_ok=True)
    (d / "logs").mkdir(exist_ok=True)
    p = config_path()
    cfg["version"] = CONFIG_VERSION
    # 原子写：临时文件 + replace，崩溃不留半个 JSON
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    os.chmod(p, 0o600)


# ---------- 智能体接入握手文件（runtime.json） ----------

def runtime_path() -> Path:
    """运行中桌面实例的 port+token 落盘点（MCP server attach 用）。"""
    return data_dir() / "runtime.json"


def write_runtime(port: int, token: str) -> None:
    """握手后落盘（原子写 + 0600）。token 落盘不违反「不落盘」原设计：能读此文件的
    本地进程本就能读同目录 index.db 拿到全部知识库内容，攻击面并未扩大。"""
    import time as _t
    p = runtime_path()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"port": port, "token": token, "pid": os.getpid(),
                               "started_at": _t.time()}), encoding="utf-8")
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass  # Windows chmod 是 best-effort，0600 语义主要靠用户目录隔离


def remove_runtime() -> None:
    """退出清理：仅当文件是自己写的才删（pid 匹配，防误删后来者）。
    Windows 上 Electron 退出走 TerminateProcess 强杀，atexit 不执行，stale 文件是
    常态——attach 方以 HTTP 探活为准，不依赖本函数清场。"""
    p = runtime_path()
    try:
        info = json.loads(p.read_text(encoding="utf-8"))
        if info.get("pid") == os.getpid():
            p.unlink(missing_ok=True)
    except (json.JSONDecodeError, OSError):
        pass


def clear_runtime() -> None:
    """开关关闭 / 启动清 stale：无条件删（只动本进程数据目录的文件）。"""
    try:
        runtime_path().unlink(missing_ok=True)
    except OSError:
        pass


def emb_fingerprint(emb: dict | None) -> str:
    if not emb:
        return ""
    from desktop.backend.embedders import ADAPTERS  # 延迟导入防循环
    cls = ADAPTERS.get(emb.get("style", ""))
    # dim 缺省（0）归一到适配器 DEFAULT_DIM：与显式选默认档语义相同（0=不截断=原生维），
    # 指纹必须一致，否则用户碰一次设置页就假阳性 reindex（2026-10-10 审查发现）；
    # 无 DEFAULT_DIM 的适配器（wemm）保持原值 0，存量指纹不变
    dim = emb.get("dim", 0) or getattr(cls, "DEFAULT_DIM", 0)
    fp = f"{emb.get('style','')}|{emb.get('model','')}|{emb.get('base_url','')}|dim={dim}"
    # 适配器语义版本（如 EG 推理期前缀模板）：变更必须触发 reindex 确认流且让
    # embed_cache 键失效——否则修正前缀后旧前缀向量静默滞留（2026-10-10 审查发现）
    tag = getattr(cls, "FP_TAG", "") if cls else ""
    return f"{fp}|{tag}" if tag else fp


def apply(cfg: dict) -> None:
    """把 config.json 打进 config.settings（须在导入 ingest/* 之前调用一次；此后可重复调用热更新）。"""
    d = data_dir()
    os.environ["EMBEDDING_URL"] = (cfg.get("emb") or {}).get("base_url", "")

    from config import settings as cs

    # 路径常量（ingest.store/render 导入期 from-bind，必须在首次导入前打补丁）
    cs.DATA_DIR = d
    cs.KNOWLEDGE_DIR = Path(cfg.get("knowledge_dir") or d / "knowledge")
    cs.PAGES_DIR = d / "pages"
    cs.THUMBS_DIR = d / "thumbs"
    cs.CHUNKS_DB = d / "index.db"
    cs.LOG_DIR = log_dir_of(cfg)
    cs.RETRIEVE_LOG = cs.LOG_DIR / "retrieve-log.jsonl"

    # 监控（watch_desktop 运行时读 settings 属性，改防抖周期下一事件即生效）
    watch_cfg = cfg.get("watch") or {}
    cs.WATCH_DEBOUNCE_S = float(watch_cfg.get("debounce_s", 2.0))

    # officecli 渲染后端定位（render_office 导入期 from-bind，必须在此补丁）：
    # 打包态在 <install>/resources/bin/（electron-builder extraResources）；
    # 开发态在仓库 desktop/resources/bin/。Windows 显式带 .exe 后缀。
    exe_name = "officecli.exe" if sys.platform == "win32" else "officecli"
    if os.environ.get("OFFICECLI_PATH"):
        pass  # 显式环境变量优先（settings.py 已读取）
    elif getattr(sys, "frozen", False):
        cs.OFFICECLI_BIN = str(Path(sys.executable).resolve().parent.parent / "bin" / exe_name)
    else:
        cs.OFFICECLI_BIN = str(Path(__file__).resolve().parents[2] / "desktop" / "resources" / "bin" / exe_name)


def masked(cfg: dict) -> dict:
    """返回给前端的配置：api_key 脱敏（只留末 4 位）。"""
    out = json.loads(json.dumps(cfg))
    for section in ("emb", "llm"):
        s = out.get(section)
        if s and s.get("api_key"):
            k = s["api_key"]
            s["api_key"] = "****" + k[-4:] if len(k) > 4 else "****"
    return out

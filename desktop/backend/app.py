"""FingertipR sidecar 单体服务：检索卡片聚合 + 页图/缩略图 + 配置管理 + 智能体接入（MCP）。

端点（全部 127.0.0.1 + X-JianSuo-Token 头鉴权，token 由 Electron 主进程生成）：
- GET  /health                     存活 + 配置状态 + 索引规模
- POST /retrieve                   低层三路召回
- POST /api/search                 卡片聚合检索
- GET  /api/thumb/{file_hash}      缩略图；GET /api/page/{file_hash}/{page} 页图（office 懒渲染）
- GET  /api/sources、/api/chunk/{id}
- POST /api/open                   系统默认应用打开原文件（reveal=true 打开所在目录并选中）；路径失效按内容 hash 自愈重定位
- GET/PUT /api/config              配置读写（PUT 即改即生效；向量指纹变化标记 needs_reindex）
- POST /api/config/test            测试向量连接
- GET  /api/meta                   可摄入格式白名单 + 过期清理周期选项（前端渲染元数据）
- GET  /api/expiry/preview、/api/expiry/last   过期清理预览（设置页）与本次启动清理结果（启动提示条）
- POST /api/ingest/rescan          全量重扫知识目录；GET /api/ingest/status 进度
- POST /api/ingest/reindex         重建索引（清向量保留缓存，重扫）
- GET  /api/agent/info、/api/agent/status     智能体接入（MCP）信息/状态
- POST /api/agent/toggle、test               接入开关 / 服务状态自检

只读模式（JIANSUO_READONLY=1，MCP spawn 的智能体接入实例）：禁一切写路径
（过期清理/自愈/孤儿清理/统计补录/配置修改/重扫重建），仅检索与页图懒渲染可用。
"""
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from contextlib import closing

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from desktop.backend import (desk_settings, emb_breaker, expiry, log_maintenance,
                             pipeline_desktop, retrieve_desktop, store_vec)
from desktop.backend.embedders import BaseEmbedder, adapters_meta, create_embedder
from desktop.backend.render_office import OfficeCliRenderer
from config import settings as cs
from config.settings import DATA_DIR, PAGES_DIR, THUMBS_DIR
from ingest import loaders, render, store

WEAK_SCORE = 0.35  # 与 services/web 一致：文本命中低于此分视为弱相关（图像卡尺度不同不适用）
STRONG_SCORE = 0.55  # 有文本卡达到此分视为向量路可信，关键词命中降级为加分项而非置顶
KW_BONUS = 0.03  # 向量路可信时关键词命中的排序加分（仅作相近分数的倾斜，不压过明显高分）

app = FastAPI(title="jiansuo-sidecar", version="0.1.0")
_state: dict = {"cfg": None, "emb_client": None, "token": "", "port": 0}


# ---------- 鉴权 ----------

@app.middleware("http")
async def auth(request: Request, call_next):
    token = _state["token"]
    if token and not hmac.compare_digest(
            request.headers.get("x-jiansuo-token", ""), token):
        if request.url.path != "/health":  # health 豁免（Electron 探活）
            return StreamingResponse(iter([b'{"detail":"unauthorized"}']), status_code=401,
                                     media_type="application/json")
    # 智能体接入可观测：MCP 调用带 X-JianSuo-Client: mcp 头，记内存态最近调用
    # （设置页⑥状态行「最近调用 x 分钟前」数据源；不落盘、重启清零）
    if request.headers.get("x-jiansuo-client", "") == "mcp":
        today = time.strftime("%Y-%m-%d")
        act = _state.get("mcp_activity")
        if not act or act.get("date") != today:
            act = {"date": today, "count": 0}
        act["count"] += 1
        act["last_ts"] = time.time()
        act["last_tool"] = request.headers.get("x-jiansuo-tool", "")
        _state["mcp_activity"] = act
    return await call_next(request)


# ---------- 配置 ----------

def _emb_client(cfg: dict) -> BaseEmbedder | None:
    return create_embedder(cfg.get("emb"))


def _require_emb() -> BaseEmbedder:
    c = _state["emb_client"]
    if c is None:
        raise HTTPException(503, "向量 API 未配置（请到设置页填写后测试连接）")
    return c


def _emb_available() -> BaseEmbedder:
    """检索入口：熔断打开（服务故障）快速失败——不挂 47s 重试才 500，
    用户看到明确的服务不可用与恢复预期（2026-10-16 大规模批次）。"""
    if emb_breaker.breaker.is_open():
        raise HTTPException(503, "向量服务暂不可用：已自动暂停摄入并在后台探测恢复，"
                                 "请稍后再试；若持续不恢复请到设置页「测试连接」排查")
    return _require_emb()


def _start_emb_probe():
    """熔断恢复探测：30s 一轮轻量探活（单条文本编码），恢复 → 闭合熔断 + 启动校对补齐
    故障期 watcher 静默跳过的文件。幂等：同一轮打开只起一个探测线程。"""
    if _state.get("_emb_probe_running"):
        return
    _state["_emb_probe_running"] = True

    def probe():
        try:
            while emb_breaker.breaker.is_open():
                time.sleep(30)
                emb = _state.get("emb_client")
                if emb is None:
                    continue
                try:
                    emb.embed_texts(["连接测试"], is_query=True)
                except Exception:
                    continue  # 服务未恢复：下轮再探（失败已被 _post 重试链拉长，线程阻塞无妨）
                emb_breaker.breaker.close()
                print("[breaker] 向量服务已恢复，摄入继续", flush=True)
                if not _state.get("readonly") and os.environ.get("JIANSUO_NO_WATCH") != "1":
                    from desktop.backend import watch_desktop
                    watch_desktop.request_reconcile()
        finally:
            _state["_emb_probe_running"] = False

    threading.Thread(target=probe, daemon=True).start()


def configure(cfg: dict, token: str, port: int):
    """启动初始化（__main__ 在 desk_settings.apply 之后调用）：
    渲染后端注入 → 存储建表 → 只读门 → watcher。"""
    _state.update(cfg=cfg, token=token, port=port)
    # 只读门（JIANSUO_READONLY=1，MCP spawn 的智能体接入实例）：禁一切写路径。
    # NO_WATCH 管不住这些（expiry sweep 与 heal 线程都不看 NO_WATCH），必须独立开关。
    # 页图懒渲染放行：只写 pages/ 缓存，不动索引与知识目录，图像命中看页图是核心场景
    readonly = os.environ.get("JIANSUO_READONLY") == "1"
    _state["readonly"] = readonly
    desk_settings.apply(cfg)
    loaders.set_office_renderer(OfficeCliRenderer())
    store.init_db()
    store_vec.init_stats_tables()       # 统计页数据源（file_stats/ingest_errors，幂等建表，只读下无害）
    if not readonly:
        # FTS5 rebuild 放写侧门内：只读实例（MCP spawn）与主实例并发 rebuild 会同时写库，
        # 门内串行化防锁冲突；只读首启若表尚未建，keyword_search 检测表缺失自动回退 LIKE
        store.ensure_fts_sync()
        # vec_chunks partition key 迁移必须在 watcher/reconcile/检索开始前完成
        # （一次性，25k 向量 ~13s；失败保旧表降级旧检索路径，不阻塞启动）
        t0 = time.time()
        if store_vec.migrate_partition_key():
            print(f"[startup] vec_chunks partition key 迁移完成（{time.time()-t0:.0f}s）", flush=True)
        # embed_cache JSON→blob 迁移 + VACUUM 放后台线程：25k 行重写 ~10s、VACUUM 数十秒，
        # 同步跑会把启动拖死；读侧双格式兼容，迁移期间摄入/检索不受影响（2026-10-18 P1-2）
        def _cache_mig():
            n = store_vec.migrate_embed_cache_blob()
            if n:
                print(f"[startup] embed_cache 二进制化迁移 {n} 条", flush=True)
            if store_vec.vacuum_if_cache_migrated():
                print("[startup] index.db VACUUM 完成", flush=True)
        threading.Thread(target=_cache_mig, daemon=True).start()
        store_vec.reconcile_file_stats()    # 升级前已摄入的文件补录（ingested_at=NULL 不计入新增）
        orphans = store_vec.delete_orphan_vectors()  # delete_by_hash 中断残留的孤儿向量（占 top_k 名额）
        if orphans:
            print(f"[startup] 清理孤儿向量 {orphans} 条", flush=True)
    emb = _emb_client(cfg)
    if emb:
        probe = emb.test_connection()
        if probe.get("text_dim"):
            # 探针部分失败（文本通/图像挂）也记——服务端被换成纯文本模型正是这形态，
            # 维度错配浮出全靠它（2026-10-11 实踩）
            _state["emb_probe_dim"] = probe["text_dim"]
        if probe.get("ok"):
            # 按服务端维度建表；closing 显式关闭——弃置连接被 sqlite-vec 引用环扣住
            # 要等 gc 才释放，Windows 上占着 index.db 文件锁
            with closing(store_vec._connect(probe["text_dim"])):
                pass
            # 仅在无存量指纹时落（首启/全新库）。无条件覆写会把「设置页切了模型但没点重建」
            # 的 needs_reindex 判定在重启后抹掉（stored 被改写成当前指纹 → 判等失效），
            # 维度错配时向量路被 except OperationalError 吞掉静默返空（2026-10-10 审查发现）
            if not store_vec.stored_fingerprint():
                store_vec.set_fingerprint(desk_settings.emb_fingerprint(cfg.get("emb")))
    _state["emb_client"] = emb
    emb_breaker.breaker.on_open = _start_emb_probe  # 熔断打开即起恢复探测（幂等）

    # 根目录失效保护（P0-a）：知识目录不存在且索引非空 → 判定 root_missing（目录被改名/
    # 移走、移动盘未挂载），不 mkdir、不过期清理、不校对（防「索引有、磁盘无」级联清库），
    # 索引完整保留供只读检索；后台探测目录恢复，或在设置页重新指定（走换目录 diff 决策）。
    kdir = Path(cfg["knowledge_dir"]) if cfg.get("knowledge_dir") else None
    root_missing = bool(kdir) and not kdir.is_dir() and len(store.all_files()) > 0
    _state["root_missing"] = root_missing
    if root_missing:
        print(f"[root] 知识目录不存在：{kdir}。索引已保留，不执行清理/校对；"
              "目录恢复后自动继续，或在设置页重新指定。", flush=True)
        if not readonly:  # 恢复探测会重启 watcher（写路径），只读实例不起
            _start_root_probe(kdir)

    # 过期清理：启动时同步执行（uvicorn 未起、前端未连，结果确定可供启动提示）；
    # 先于 watcher 启动校对，校对按「索引有、磁盘无」自动级联清索引
    if kdir and not root_missing and not readonly:
        expiry.sweep_from_cfg(kdir)

    # watcher：知识目录已配置且监控开关打开即启动（首启未配置时由 PUT /api/config 拉起）
    watch_cfg = cfg.get("watch") or {}
    if (kdir and not root_missing and watch_cfg.get("enabled", True)
            and os.environ.get("JIANSUO_NO_WATCH") != "1"):
        _start_watch(kdir, run_expiry=False)  # 上方已清理，勿重复扫描

    # 自愈：上次 reindex/重摄入中断会留下「有元数据无向量」的文件（检索结构性搜不到，
    # 启动校对只看 files 表发现不了）。此处按路径强制重摄入补齐——embed_cache 命中
    # 不重烧 API。模型指纹待确认（needs_reindex）时不自愈，等用户确认切换流。
    # 纪元重试：摄入/渲染修复发版（INGEST_FIX_EPOCH +1）后，对历史错误文件强制重摄入一次——
    # 它们整体摄入成功、之后永远 skipped_exists，错误记录不重摄入就永远挂着（2026-09-15
    # 某台机器 GBK/WMF 修复后残留两天的教训）。从未登记入 files 表的错误文件不在此列
    # （启动校对每轮本就会重试）。
    if emb and not readonly and not _status()["needs_reindex"]:
        stored_epoch = store_vec.ingest_fix_epoch()
        retry: list[str] = []
        if stored_epoch < store_vec.INGEST_FIX_EPOCH:
            retry = [p for fh, _ in store_vec.files_with_errors()
                     if (p := store.path_by_hash(fh)) and Path(p).exists()]
            if stored_epoch < 1:
                # epoch 1 引入 xlsx capture-ceiling 搬迁渲染：旧版本深层区域图静默缺失
                # （当时不进 ingest_errors，错误重试覆盖不到），一次性重摄入全部 xlsx 补齐
                retry += [row["path"] for row in store.all_files()
                          if row["path"].lower().endswith(".xlsx") and Path(row["path"]).exists()]
            if stored_epoch < 4:
                # epoch 3 起 xlsx 文本抽取跳过隐藏 sheet（清隐藏 backup/模板噪音 chunk）；
                # epoch 4 起 xlsx 一律渲染页图（复杂度门槛曾让可见大清单整文件丢图像路）。
                # 两批都需全量 xlsx 重摄入清旧补齐（成功摄入无错误记录，错误重试覆盖不到；
                # 文本 chunk 不变部分 embed_cache 命中不烧 API，新增页图向量是一次性必要成本）
                retry += [row["path"] for row in store.all_files()
                          if row["path"].lower().endswith(".xlsx") and Path(row["path"]).exists()]
            if stored_epoch < 6:
                # epoch 6 修复 PDF 文本层判定恒 False（loaders._page_readable 的 count("")
                # → count("\ufffd")）：历史 PDF 全部只走了页图向量、文本从未入库（生产库
                # 实证 19 个 PDF / 603 chunk 全 image），全量重摄入补文本路。
                # 页图向量 embed_cache 命中不重复烧 API，新增文本 chunk 是一次性必要成本
                retry += [row["path"] for row in store.all_files()
                          if row["path"].lower().endswith(".pdf") and Path(row["path"]).exists()]
        missing = [p for p in store_vec.files_missing_vectors() if Path(p).exists()]
        targets = list(dict.fromkeys(retry + missing))  # 去重保序：错误重试优先
        if targets:
            fp = desk_settings.emb_fingerprint(cfg.get("emb"))
            print(f"[heal] 后台强制重摄入 {len(targets)} 个文件"
                  f"（错误重试 {len(retry)}，向量缺失 {len(missing)}）", flush=True)

            def heal():
                ok = 0
                # 持 _scan_lock：heal 期间 reindex/rescan 返回 409——否则 drop_vectors 清表后
                # heal 继续把启动时旧指纹编码的向量写进新表（同维不同模型时静默混入，审查发现）
                with _scan_lock:
                    for p in targets:
                        try:  # 逐文件兜底：一个文件炸线程会让纪元永不推进、每次启动全量白跑
                            r = pipeline_desktop.ingest_file(Path(p), emb, fp, force=True)
                            ok += r["status"] == "ingested"
                        except Exception as e:
                            print(f"[heal] {Path(p).name} 重摄入异常（跳过，下轮再试）: {e}", flush=True)
                # 纪元在推进后落盘：永久性错误（文件本身损坏）重试失败也记纪元，
                # 否则每次启动都重试；修复真正生效的文件错误记录已被清旧写新消掉
                store_vec.set_ingest_fix_epoch(store_vec.INGEST_FIX_EPOCH)
                print(f"[heal] 自愈完成：{ok}/{len(targets)} 补齐", flush=True)

            threading.Thread(target=heal, daemon=True).start()


def _start_watch(kdir: Path, run_expiry: bool = True):
    """watch 线程入口兜底：kdir.mkdir 在盘符未挂载（移动盘）时抛 FileNotFoundError，
    裸线程死亡只在 stderr 留 traceback、监控静默起不来（2026-09-28 审查）。"""
    from desktop.backend import watch_desktop

    def run():
        try:
            watch_desktop.watch(kdir, run_expiry=run_expiry)
        except Exception as e:
            print(f"[watcher] 监控启动失败（{kdir}）: {e}", flush=True)

    threading.Thread(target=run, daemon=True).start()


def _start_root_probe(kdir: Path):
    """root_missing 恢复探测：目录重新出现（移动盘插上/改回原名）→ 静默恢复监控与校对。
    每 30s 探测一次；用户在设置页改指新目录后（root_missing 被 PUT 清除）自动退出。
    幂等：同一目录已有存活探测线程时不重复启动（PUT 路径也会调用本函数）。"""
    if _state.get("_probe_for") == str(kdir) and _state.get("root_missing"):
        return
    _state["_probe_for"] = str(kdir)

    def probe():
        try:
            while _state.get("root_missing"):
                time.sleep(30)
                if not kdir.is_dir():
                    continue
                cfg = _state["cfg"] or {}
                if cfg.get("knowledge_dir") != str(kdir):
                    return  # 用户已改指别的目录，交给 PUT 的换目录流程
                _state["root_missing"] = False
                print(f"[root] 知识目录已恢复：{kdir}，重新校对", flush=True)
                if os.environ.get("JIANSUO_NO_WATCH") != "1":
                    if (cfg.get("watch") or {}).get("enabled", True):
                        _start_watch(kdir)  # 含过期清理 + 启动校对（与启动同口径）
                return
        finally:
            _state["_probe_for"] = None

    threading.Thread(target=probe, daemon=True).start()


def _watch_status() -> dict:
    cfg = _state["cfg"] or {}
    watch_cfg = cfg.get("watch") or {}
    from desktop.backend import watch_desktop
    return {"enabled": watch_cfg.get("enabled", True),
            "debounce_s": float(watch_cfg.get("debounce_s", 2.0)),
            "running": watch_desktop.current_dir() is not None}


def _status() -> dict:
    cfg = _state["cfg"] or {}
    fp = desk_settings.emb_fingerprint(cfg.get("emb"))
    dim = store_vec.current_dim()
    stored_fp = store_vec.stored_fingerprint()
    probe_dim = _state.get("emb_probe_dim")
    return {
        "emb_configured": bool((cfg.get("emb") or {}).get("base_url")),
        "knowledge_dir": cfg.get("knowledge_dir", ""),
        "files": len(store.all_files()),
        "chunks": store_vec.count(),
        "emb_dim": dim,
        # 服务端实测维度（启动/保存探针记录）≠ 索引维度且库非空 → 向量路维度错配静默返空，
        # 检索只剩关键词命中（2026-10-11 实测发现：Unsloth 服务端模型被换成 bge-small
        # 出 384 维，EG2 索引 768 维，用户毫无线索）。浮出让前端 banner 提示
        "emb_dim_mismatch": ({"index_dim": dim, "server_dim": probe_dim}
                             if dim and probe_dim and dim != probe_dim
                             and store_vec.count() > 0 else None),
        # 向量服务熔断打开（连续失败判定服务故障）：摄入已暂停、后台探测恢复中，
        # 前端 banner 引导排查（本机服务确认 Unsloth/模型加载，远程确认服务连通）
        "emb_down": ({"since": emb_breaker.breaker.state()["since"]}
                     if emb_breaker.breaker.is_open() else None),
        "emb_fingerprint": fp,
        # 模型指纹变更且库非空 → 需重建（跨重启持久判定）
        "needs_reindex": bool(stored_fp and fp and stored_fp != fp and store_vec.count() > 0),
        # 根目录失效（被改名/移走/盘未挂载）：索引保留只读，前端 banner 引导重新指定。
        # 索引已空（确认换库后）不再提示
        "root_missing": bool(_state.get("root_missing")) and len(store.all_files()) > 0,
        "ingest": pipeline_desktop.progress(),
        "watch": _watch_status(),
    }


# ---------- 检索（低层） ----------

class RetrieveRequest(BaseModel):
    # 入参边界（2026-09-28 对抗审查）：top_k=-1 会被 SQLite LIMIT -1 当作「无限制」全表扫描；
    # image_b64 无上限则全量入内存。max_length 按 15MB 原图（b64 ≈ 4/3 倍）留余量。
    query: str | None = None
    image_b64: str | None = Field(None, max_length=20_000_000)
    top_k: int = Field(20, ge=1, le=100)
    image_k: int = Field(3, ge=0, le=32)


@app.post("/retrieve")
def retrieve(req: RetrieveRequest):
    if not req.query and not req.image_b64:
        raise HTTPException(400, "query 与 image_b64 不能同时为空")
    try:
        return retrieve_desktop.retrieve(_emb_available(), req.query, req.image_b64,
                                         req.top_k, req.image_k)
    except ValueError as e:  # 非法 base64 / 非图像字节（retrieve_desktop 统一转 ValueError）
        raise HTTPException(400, str(e))


# ---------- 检索（聚合层，同 services/web 契约） ----------

class SearchRequest(BaseModel):
    query: str | None = None
    image_b64: str | None = Field(None, max_length=20_000_000)
    top_k: int = Field(12, ge=1, le=100)
    image_k: int = Field(4, ge=0, le=32)


@app.post("/api/search")
def search(req: SearchRequest):
    if not req.query and not req.image_b64:
        raise HTTPException(400, "query 与 image_b64 不能同时为空")
    try:
        r = retrieve_desktop.retrieve(_emb_available(), req.query, req.image_b64,
                                      req.top_k, req.image_k)
    except ValueError as e:
        raise HTTPException(400, str(e))
    cards: dict[str, dict] = {}
    for ch in r["chunks"]:
        card = cards.setdefault(ch["file_hash"], {
            "file_hash": ch["file_hash"], "source": ch["source"],
            "thumb_path": ch["thumb_path"], "best_score": 0.0,
            # 分模态最佳分：检索页「文本/图像」tab 按各自尺度排序与展示，
            # 文图分数尺度不同，不能混用 best_score
            "text_score": None, "image_score": None,
            "has_text_hit": False, "keyword_hit": False, "hits": [],
        })
        card["best_score"] = max(card["best_score"], ch["score"] or 0)
        if ch["modality"] == "image":
            if ch["score"] is not None:  # 关键词路可命中「[图片] 文件名」文本，无向量分
                card["image_score"] = max(card["image_score"] or 0.0, ch["score"])
        else:
            # 非图像即文本路：modality=None 只可能是关键词路命中的缺 meta chunk
            # （向量路经 chunk_meta INNER JOIN 必有 modality），关键词路本身是文本子串匹配
            card["has_text_hit"] = True
            if ch["score"] is not None:  # 关键词路命中无向量分数
                card["text_score"] = max(card["text_score"] or 0.0, ch["score"])
        card["keyword_hit"] = card["keyword_hit"] or bool(ch.get("keyword"))
        card["hits"].append({
            "chunk_id": ch["chunk_id"], "page": ch["page"], "score": ch["score"],
            "modality": ch["modality"], "text": ch["text"],
            "page_img_path": ch["page_img_path"],
            "keyword": bool(ch.get("keyword")), "matched_terms": ch.get("matched_terms", []),
        })
    for c in cards.values():
        # 弱相关判定用文本分：图像分尺度不同，best_score 被图像分抬高会误判为不弱
        c["weak"] = (c["has_text_hit"] and not c["keyword_hit"]
                     and (c["text_score"] or 0.0) < WEAK_SCORE)
    text_first = not req.image_b64
    # 关键词路定位是专名/型号兜底：向量路有强命中时其分数可信，关键词只加小分倾斜；
    # 向量路整体偏弱（查罕见专名/型号的典型形态）时关键词命中才硬置顶
    vector_strong = any(c["text_score"] is not None and c["text_score"] >= STRONG_SCORE
                        for c in cards.values())

    def rank_score(c: dict) -> float:
        # 层内同尺度比较：文本查询时文本层按 text_score、图像层按 image_score；图搜反之。
        # 不回退另一模态的分（会把跨尺度混排重新引进来）；无本层分按 0 沉底，
        # 该模态的证据由对应 tab 呈现。best_score 混两种尺度，只作「全部」tab 展示
        s = c["text_score"] if text_first else c["image_score"]
        return s if s is not None else 0.0

    result = sorted(
        cards.values(),
        key=lambda c: (
            c["keyword_hit"] and not vector_strong,
            c["has_text_hit"] == text_first,
            rank_score(c) + (KW_BONUS if c["keyword_hit"] else 0.0),
        ),
        reverse=True,
    )
    return {"count": len(result), "cards": result, "no_exact_match": r["no_exact_match"],
            # 前端文/图 tab 重排复用同一套关键词规则，常量随响应下发避免双端漂移
            "vector_strong": vector_strong, "kw_bonus": KW_BONUS}


# ---------- 文件资产 ----------

_HASH_RE = re.compile(r"^[0-9a-f]{1,32}$")  # file_hash 白名单校验（防 %5C 等编码绕过的路径穿越）


def _valid_hash(file_hash: str):
    if not _HASH_RE.fullmatch(file_hash):
        raise HTTPException(400, "非法 file_hash")


@app.get("/api/thumb/{file_hash}")
def thumb(file_hash: str):
    _valid_hash(file_hash)
    p = THUMBS_DIR / f"{file_hash}.jpg"
    if not p.exists():
        raise HTTPException(404, "无缩略图")
    return FileResponse(p)


@app.get("/api/page/{file_hash}/{page}")
def page_img(file_hash: str, page: int):
    _valid_hash(file_hash)
    p = PAGES_DIR / file_hash / f"p{page}.jpg"
    if p.exists():
        return FileResponse(p)
    rendered = _lazy_render(file_hash, page)
    if rendered is None:
        raise HTTPException(404, "该文档无页图（md 类纯文本格式）或页码超出范围")
    return FileResponse(rendered)


def _relocate(file_hash: str) -> str | None:
    """路径失效自愈（P1-b）：知识目录内按「同名候选 + 内容 hash 校验」重定位，
    成功即更新索引映射（等价一次迷你 remap）。文件被改名（非仅移动）时同名候选找不到，
    由 hash-first 启动校对在下轮启动兜底。"""
    kdir = (_state["cfg"] or {}).get("knowledge_dir") or ""
    if not kdir or not Path(kdir).is_dir():
        return None
    row = next((r for r in store.all_files() if r["file_hash"] == file_hash), None)
    if not row:
        return None
    import glob
    for cand in sorted(Path(kdir).rglob(glob.escape(row["source"]))):
        if not cand.is_file():
            continue
        try:
            if pipeline_desktop.file_hash_of(cand) == file_hash:
                pipeline_desktop.remap_path(file_hash, cand)
                print(f"[open] 路径失效已自愈：{row['source']} → {cand}", flush=True)
                return str(cand)
        except OSError:
            continue
    return None


_lazy_office_lock = threading.Lock()  # officecli 懒渲染串行：一次检索 12 张卡片并发请求
# 曾同时起 12 个 officecli 进程（2026-10-18 排查 P2-2）；详情栏单张按需渲染不受影响


def _lazy_render(file_hash: str, page: int) -> Path | None:
    """页图缺失时按需渲染：PDF 用 pymupdf；Office 用 officecli 单页截图（进程级互斥）。"""
    src = store.path_by_hash(file_hash)
    if not src or not Path(src).exists():
        src = _relocate(file_hash)  # watcher 关闭期被移动：先尝试自愈再放弃
    if not src or not Path(src).exists():
        return None
    src = Path(src)
    suffix = src.suffix.lower()
    if suffix == ".pdf":
        rendered = render.render_pdf_pages(src, file_hash, extra_pages=[page])
        rel = rendered.get(page)
        return DATA_DIR / rel if rel else None
    if suffix in (".docx", ".pptx"):
        with _lazy_office_lock:
            png = OfficeCliRenderer().render_page(src, suffix, page,
                                                  DATA_DIR / "tmp-render" / file_hash)
        if png is None:
            return None
        rel = pipeline_desktop._png_to_page_jpg(png, file_hash, page)
        png.unlink(missing_ok=True)
        return DATA_DIR / rel
    return None


@app.get("/api/sources")
def sources():
    counts = store_vec.counts_by_hash()  # 单连接 GROUP BY 聚合，替代逐文件新开连接（P3-1）
    out = {}
    for f in store.all_files():
        out[f["source"]] = {"source": f["source"], "file_hash": f["file_hash"],
                            "chunks": counts.get(f["file_hash"], 0)}
    return {"count": len(out), "sources": sorted(out.values(), key=lambda x: x["source"])}


@app.get("/api/chunk/{chunk_id}")
def chunk(chunk_id: str):
    rows = store.children_by_ids([chunk_id])
    if not rows:
        raise HTTPException(404, "chunk 不存在")
    meta = store_vec.get_meta([chunk_id]).get(chunk_id, {})
    parent = store.get_parent(meta.get("parent_id") or "") or {}
    return {**rows[0], **meta, "parent_text": parent.get("text")}


class OpenRequest(BaseModel):
    file_hash: str
    reveal: bool = False  # True=打开所在目录并选中文件（检索后浏览同目录关联文档）


@app.post("/api/open")
def open_original(req: OpenRequest):
    import subprocess
    src = store.path_by_hash(req.file_hash)
    if not src or not Path(src).exists():
        src = _relocate(req.file_hash)  # 路径失效先自愈（watcher 关闭期被移动）
    if not src or not Path(src).exists():
        raise HTTPException(404, "原文件找不到（可能已被改名、移动或删除）。"
                                 "可在「设置」页全量扫描校准索引")
    if req.reveal:
        if sys.platform == "win32":
            # 整串命令行交 explorer 自行解析（list 形式的内嵌引号会被转义破坏）
            subprocess.Popen(f'explorer /select,"{src}"')
        else:
            subprocess.Popen(["open", "-R", src])  # macOS Finder 定位并选中
    elif sys.platform == "win32":
        os.startfile(src)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["open", src])
    return {"ok": True, "path": src}


# ---------- 配置管理 ----------

@app.get("/api/config")
def get_config():
    return {"config": desk_settings.masked(_state["cfg"] or {}), "status": _status()}


@app.get("/api/config/emb-adapters")
def emb_adapters():
    """设置页向量模型表单的渲染元数据（新增适配器前端零改动）。"""
    return {"adapters": adapters_meta()}


class ConfigPut(BaseModel):
    knowledge_dir: str
    emb: dict
    llm: dict | None = None
    watch: dict | None = None  # {enabled, debounce_s}；缺省保留旧值
    log_dir: str | None = None  # 空串=默认 <数据目录>/logs；缺省保留旧值
    expiry: dict | None = None  # {months}；缺省保留旧值
    agent: dict | None = None  # {enabled} 智能体接入开关；缺省保留旧值
    confirm_dir_switch: bool = False  # 换目录确认弹窗通过后重发置 True（防误选清库）
    confirm_model_switch: bool = False  # 切模型确认弹窗通过后重发置 True（向量不可跨模型复用）


@app.put("/api/config")
def put_config(req: ConfigPut):
    if _state.get("readonly"):
        raise HTTPException(403, "只读实例（智能体接入）：配置不可修改")
    old = _state["cfg"] or {}
    old_dir = old.get("knowledge_dir", "")
    expiry_cfg = req.expiry if req.expiry is not None else (
        old.get("expiry") or {"months": expiry.DEFAULT_MONTHS})
    months = expiry.months_of({"expiry": expiry_cfg})
    cfg = {"knowledge_dir": req.knowledge_dir, "emb": req.emb,
           # LLM 配置段已随问答下线（2026-10-13）：缺省保留旧值，
           # 已存 config.json 的 llm 不被抹掉
           "llm": req.llm if req.llm is not None else old.get("llm"),
           "watch": req.watch if req.watch is not None else (old.get("watch")
                   or {"enabled": True, "debounce_s": 2.0}),
           "log_dir": req.log_dir if req.log_dir is not None else old.get("log_dir", ""),
           "expiry": {"months": months},
           "agent": req.agent if req.agent is not None else (
               old.get("agent") or {"enabled": False})}
    # 脱敏回写保护：api_key 为 **** 开头则保留旧值
    for section in ("emb", "llm"):
        new_s, old_s = cfg.get(section), (old or {}).get(section)
        if new_s and old_s and str(new_s.get("api_key", "")).startswith("****"):
            new_s["api_key"] = old_s.get("api_key", "")
    # 日志目录先校验可写再落盘，防保存了打不开的目录
    new_log_dir = desk_settings.log_dir_of(cfg)
    log_dir_changed = new_log_dir != desk_settings.log_dir_of(old)
    if log_dir_changed:
        try:
            new_log_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise HTTPException(400, f"日志目录不可用：{e}")
    # 换目录 diff 决策（P0-a 完整决策树）：索引非空时按内容 hash 比对新旧目录，
    # 命中率是「是不是同一个库」的唯一判据（文件名在改名后不可靠，内容不会说谎）：
    # - 无缺失（纯搬迁/增补，含「原文件夹被改名」）或命中率 ≥50%（搬迁+少量增删）
    #   → 自动 remap 改路径（零重摄入）+ 移除确实消失的；
    # - 命中率 <50%（误选/换成另一个库/空目录，含目录不存在）→ 不落盘，返回
    #   dir_confirm 由前端弹窗确认，确认后带 confirm_dir_switch 重发才执行。
    dir_changed = bool(req.knowledge_dir) and req.knowledge_dir != old_dir
    dir_summary = None
    if dir_changed and len(store.all_files()) > 0:
        new_kdir = Path(req.knowledge_dir)
        if new_kdir.is_dir():
            diff = pipeline_desktop.dir_switch_diff(new_kdir)
            matched = diff["indexed"] - len(diff["missing"])
            hit_rate = matched / diff["indexed"] if diff["indexed"] else 1.0
            confirm_payload = {"exists": True, "indexed": diff["indexed"], "matched": matched,
                               "new": len(diff["new"]), "missing": len(diff["missing"])}
            # 子目录误选特征：新目录是旧目录的后代。此时命中率天然高（子集重合），
            # 会绕过 <50% 确认线，目录外文件无确认即被级联清索引+删页图资产（审查发现）
            new_n = os.path.normcase(str(new_kdir))
            old_n = os.path.normcase(str(Path(old_dir))) if old_dir else ""
            subtree_pick = bool(old_n) and new_n.startswith(old_n.rstrip(os.sep) + os.sep)
            if not req.confirm_dir_switch and diff["missing"] and (hit_rate < 0.5 or subtree_pick):
                return {"ok": False, "status": _status(), "dir_confirm": confirm_payload}
            dir_summary = pipeline_desktop.apply_dir_switch(diff)
            if hit_rate < 0.5:  # 确认放行的换库：missing 已由 apply 清除，剩余全新摄入
                dir_summary["switched"] = True
        elif not req.confirm_dir_switch:
            # 目录不存在（误输路径/未挂载）：确认后才会落盘（watch 将建空目录并清空索引）
            return {"ok": False, "status": _status(),
                    "dir_confirm": {"exists": False, "indexed": len(store.all_files()),
                                    "matched": 0, "new": 0, "missing": len(store.all_files())}}
    # 切模型确认（与换目录 dir_confirm 同一决策树模式）：比「当前已存配置指纹 vs 本次请求
    # 指纹」，变了且库非空 → 不落盘，返回 model_confirm 由前端弹窗，确认后带
    #  confirm_model_switch 重发才执行。指纹比对只在此处一份实现（emb_fingerprint 内部含
    #  DEFAULT_DIM 归一与 FP_TAG）——前端曾复制指纹算法做保存前预检，后端指纹升级后前端
    #  没跟上，改保留周期也误弹「切换模型」（2026-10-11 实测发现），故收口后端。
    old_fp = desk_settings.emb_fingerprint(old.get("emb"))
    new_fp = desk_settings.emb_fingerprint(req.emb)
    if (old_fp and new_fp and new_fp != old_fp and store_vec.count() > 0
            and not req.confirm_model_switch):
        if dir_summary is not None:
            # 本轮换目录已确认并应用（库已 remap）：先落盘再走模型确认——否则库已改而
            # config.json 仍是旧目录，用户取消模型切换后重启按旧目录校对，会级联误删
            # remap 后的索引（2026-10-16 审查 P1-②）。前端确认模型切换时须回传
            # confirm_dir_switch（本轮目录已确认），防 dir 决策树重跑再弹窗
            desk_settings.save(cfg)
        return {"ok": False, "status": _status(),
                "model_confirm": {"style": req.emb.get("style", "")}}
    desk_settings.save(cfg)
    desk_settings.apply(cfg)
    _state["cfg"] = cfg
    # 智能体接入开关即时生效：开 → 落 runtime.json（MCP 可 attach）；关 → 立即删，
    # 切断 attach 路径（spawn 路径由 mcp_server 每次调用重读 config.json 兜底拦截）
    agent_on = bool((cfg.get("agent") or {}).get("enabled"))
    if agent_on != bool((old.get("agent") or {}).get("enabled")):
        if agent_on:
            desk_settings.write_runtime(_state["port"], _state["token"])
        else:
            desk_settings.clear_runtime()
    if log_dir_changed:
        # sidecar.log 的 Tee 重定向；JSONL 路径由 apply 补丁 + 写入处运行时读取生效
        log_maintenance.switch(new_log_dir)
    old_client = _state.get("emb_client")
    _state["emb_client"] = _emb_client(cfg)
    if req.emb != (old.get("emb") or {}):
        # emb 任何字段变化（模型/地址/密钥）才复位熔断——无关设置保存（保留周期/日志目录）
        # 不该让暂停的扫描恢复进一个仍然死着的服务空烧重试（code-review 发现）；
        # 同时把确定性编码失败（permanent）的跳过登记重评估一次——
        # 换模型/修密钥后之前被 4xx 拒绝的文件可能就能编码了
        emb_breaker.breaker.close()
        store_vec.clear_skipped(kinds=("permanent",))
    emb = _state["emb_client"]
    if emb:
        if old_client is not None:
            emb.import_stats(old_client.raw_stats())  # 延迟统计迁移：保存配置不清零
        # 指纹只在 reindex 落（:760），此处不动——否则「切模型未重建」的判定会被抹掉
        probe = emb.test_connection()
        if probe.get("text_dim"):
            _state["emb_probe_dim"] = probe["text_dim"]  # 部分失败（文本通/图像挂）也记
        if probe.get("ok"):
            with closing(store_vec._connect(probe["text_dim"])):  # 同 configure，勿弃置
                pass
    # 监控开关热应用（防抖周期由 watcher 运行时读 settings，PUT 后新事件即生效）
    if os.environ.get("JIANSUO_NO_WATCH") != "1":
        from desktop.backend import watch_desktop
        watch_enabled = cfg["watch"].get("enabled", True)
        if not watch_enabled:
            watch_desktop.stop()
        elif req.knowledge_dir:
            if req.knowledge_dir != old_dir:
                # 目录变更：幂等 watch()（含启动校对，补齐关闭期变更）
                _start_watch(Path(req.knowledge_dir))
            elif watch_desktop.current_dir() is None and not _state.get("root_missing"):
                # 关→开恢复监控。root_missing（目录被改名/移走/盘未挂载）时不得启动：
                # watch() 会 mkdir 重建空目录 → 校对按「磁盘空」级联清全库——这正是
                # root_missing 机制要防的事故本身（2026-10-16 审查 P0-②）。
                # 目录恢复由 root_probe 探测线程拉起监控，无需此处插手。
                _start_watch(Path(req.knowledge_dir))
    # 知识目录变更：自动重扫新目录
    if req.knowledge_dir and req.knowledge_dir != old_dir:
        # 与 rescan/reindex 端点同一锁纪律（2026-10-16 审查 P2-①）：
        # progress()["running"] 挡不住 heal（持 _scan_lock 但不置 running），
        # 不抢锁会与 heal 并发重扫——单文件有 _ingest_lock 兜底不死，但计数失真、重复摄入
        if emb and not pipeline_desktop.progress()["running"] \
                and _scan_lock.acquire(blocking=False):
            fp = desk_settings.emb_fingerprint(cfg.get("emb"))

            def _auto_rescan():
                try:
                    pipeline_desktop.ingest_knowledge_dir(Path(req.knowledge_dir), emb, fp)
                finally:
                    _scan_lock.release()

            threading.Thread(target=_auto_rescan, daemon=True).start()
    # root_missing 重估：改指有效目录后清除失效标记（恢复探测线程随之自动退出）；
    # 置位时必须起探测线程（原只在 configure 启动——此路径下移动盘插回无人探测，
    # banner 永挂、监控是死的，只能重启应用。2026-09-28 审查）
    kdir_now = Path(cfg["knowledge_dir"]) if cfg.get("knowledge_dir") else None
    _state["root_missing"] = (bool(kdir_now) and not kdir_now.is_dir()
                              and len(store.all_files()) > 0)
    if _state["root_missing"]:
        _start_root_probe(kdir_now)
    return {"ok": True, "status": _status(), "dir_summary": dir_summary}


@app.get("/api/logs/info")
def logs_info():
    """设置页日志区块：目录 + 占用 + 保留策略（retain_hours 由后端唯一定义）。"""
    d = desk_settings.log_dir_of(_state["cfg"] or {})
    return {"dir": str(d),
            "size_mb": round(log_maintenance.dir_size_bytes(d) / (1024 * 1024), 1),
            "retain_hours": log_maintenance.RETAIN_HOURS}


@app.get("/api/meta")
def meta():
    """前端渲染元数据：可摄入格式白名单（检索页提示）+ 过期清理周期选项（设置页）。"""
    return {"supported_exts": sorted(pipeline_desktop.EFFECTIVE_EXTS),  # 桌面版有效口径（已剔除老格式）
            "expiry_options": [{"months": m, "label": expiry.EXPIRY_LABELS[m]}
                               for m in expiry.EXPIRY_ORDER]}


@app.get("/api/expiry/preview")
def expiry_preview(months: int = expiry.DEFAULT_MONTHS):
    """设置页预览：按指定周期，下次启动将清理的文件（只扫描不删除）。"""
    kdir = Path((_state["cfg"] or {}).get("knowledge_dir") or "")
    return expiry.preview(kdir, months) if kdir.is_dir() else {"count": 0, "samples": [], "total_bytes": 0}


@app.get("/api/expiry/last")
def expiry_last():
    """本次启动的清理结果（App 启动提示条数据源）。未执行/已跳过为 null。"""
    return {"last": _state.get("last_sweep")}


class ConfigTest(BaseModel):
    emb: dict | None = None


@app.post("/api/config/test")
def test_config(req: ConfigTest):
    out: dict = {}
    old = _state["cfg"] or {}
    if req.emb is not None:
        emb = dict(req.emb)
        if str(emb.get("api_key", "")).startswith("****"):  # 脱敏值回填
            emb["api_key"] = ((old.get("emb")) or {}).get("api_key", "")
        c = _emb_client({"emb": emb})
        out["emb"] = c.test_connection() if c else {"ok": False, "detail": "base_url 为空"}
    return out


# ---------- 智能体接入（MCP） ----------

def _agent_enabled() -> bool:
    return bool(((_state["cfg"] or {}).get("agent") or {}).get("enabled"))


def _server_cmd() -> tuple[str, list[str], str]:
    """MCP server 启动命令：(mode, argv, 展示串)。展示串带引号整串下发，
    前端只展示不拼接（安装路径含空格/中文用户名；双端拼接曾漂移，§7.17 教训）。
    开发态按 __main__.py 绝对路径直跑（__main__ 自带 sys.path 就位，不依赖 cwd）。"""
    if getattr(sys, "frozen", False):
        return "frozen", [sys.executable, "--mcp"], f'"{sys.executable}" --mcp'
    script = str(Path(__file__).resolve().parent / "__main__.py")
    return "dev", [sys.executable, script, "--mcp"], f'"{sys.executable}" "{script}" --mcp'


def _skill_template() -> str:
    """SKILL.md 模板内容（安装提示词内联用）。打包态在 resources/skill/，开发态在仓库。"""
    if getattr(sys, "frozen", False):
        tpl = Path(sys.executable).resolve().parent.parent / "skill" / "SKILL.md"
    else:
        tpl = Path(__file__).resolve().parents[2] / "desktop" / "resources" / "skill" / "SKILL.md"
    return tpl.read_text(encoding="utf-8") if tpl.exists() else ""


@app.get("/api/agent/info")
def agent_info():
    """设置页⑥区块：开关状态 + 安装提示词。提示词由后端拼装下发（路径带引号、
    SKILL.md 全文内联），前端只展示不拼接——双端拼接曾漂移（§7.17 教训），且
    安装路径可能含空格/中文用户名。用户把提示词发给自己的智能体，由它完成注册
    与 skill 安装。提示词不绑定具体客户端（2026-10-14 重做）：注册只给
    command/args + 通用 JSON 片段（mcpServers 为生态事实标准），skill 步骤标可选
    （MCP 工具自带 description，不支持持久指令机制的智能体跳过不影响使用）。
    注意 command 是绝对路径，但由 sys.executable 运行时解析——每台机器显示
    自己的真实安装路径，不是写死；JSON 片段必须 json.dumps 生成（Windows 路径
    反斜杠需转义）。"""
    mode, argv, shown = _server_cmd()
    mcp_json = json.dumps(
        {"mcpServers": {"jiansuo": {"command": argv[0], "args": argv[1:]}}},
        ensure_ascii=False, indent=2,
    )
    prompt = (
        "请把 FingertipR 个人知识库检索接入你所在的 MCP 客户端，完成后自行验证。\n\n"
        "1. 注册一个 stdio 类型的 MCP server，名称 jiansuo：\n"
        f"   command: {shown}\n\n"
        "   通用 JSON 配置片段（多数 MCP 客户端的配置文件采用此格式）：\n"
        f"{mcp_json}\n\n"
        "   按你所在客户端的方式完成注册（设置界面填写、编辑配置文件或命令行注册均可）。\n\n"
        "2. （可选，跳过不影响使用——MCP 工具自带用法说明）如果你的智能体支持\n"
        "   持久指令/技能文件机制，把以下内容保存为名为 jiansuo 的技能\n"
        "   （例如 Claude Code 存为 ~/.claude/skills/jiansuo/SKILL.md）：\n\n"
        f"{_skill_template()}\n"
        "3. 验证：调用 jiansuo_status 工具，能返回索引状态即成功。\n"
        "   - 若返回「未开启」错误，提示我在 FingertipR 设置页打开「智能体接入」开关；\n"
        "   - 若客户端根本连不上 server，检查第 1 步的 command 路径是否存在。"
    )
    return {"enabled": _agent_enabled(), "mode": mode, "install_prompt": prompt}


class AgentToggle(BaseModel):
    enabled: bool


@app.post("/api/agent/toggle")
def agent_toggle(req: AgentToggle):
    """⑥区块开关：只动 agent 段（全量 PUT 需携带目录/向量配置，开关不该被它们的
    未保存编辑牵连）。翻转即时生效：开 → 落 runtime.json；关 → 立即删。"""
    if _state.get("readonly"):
        raise HTTPException(403, "只读实例（智能体接入）：配置不可修改")
    cfg = dict(_state["cfg"] or {})
    if req.enabled == bool((cfg.get("agent") or {}).get("enabled")):
        return {"ok": True, "enabled": req.enabled}
    cfg["agent"] = {"enabled": req.enabled}
    desk_settings.save(cfg)
    _state["cfg"] = cfg
    if req.enabled:
        desk_settings.write_runtime(_state["port"], _state["token"])
    else:
        desk_settings.clear_runtime()
    return {"ok": True, "enabled": req.enabled}


@app.post("/api/agent/test")
def agent_test():
    """服务状态自检：真实起一个 --mcp 子进程，走 MCP 握手 + 调 jiansuo_status。
    子进程经 runtime.json attach 回本实例——验证的是「MCP 服务端可用」这一整条链路。"""
    if not _agent_enabled():
        raise HTTPException(409, "智能体接入未开启——先在⑥区块打开开关")
    _mode, argv, _shown = _server_cmd()
    import asyncio

    async def _run() -> dict:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        t0 = time.time()
        params = StdioServerParameters(
            command=argv[0], args=argv[1:],
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                st = await session.call_tool("jiansuo_status", {})
                out = {"ok": True, "latency_s": round(time.time() - t0, 2),
                       "tools": sorted(t.name for t in tools.tools)}
                sc = getattr(st, "structured_content", None) or {}
                if isinstance(sc, dict) and "files" in sc:
                    out["files"], out["chunks"] = sc.get("files"), sc.get("chunks")
                return out

    try:
        return asyncio.run(_run())
    except Exception as e:
        return {"ok": False, "detail": str(e)[:300]}


@app.get("/api/agent/status")
def agent_status():
    """⑥区块状态行：开关 + 最近 MCP 调用（中间件按 X-JianSuo-Client 头记的内存态）。"""
    act = _state.get("mcp_activity") or {}
    return {"enabled": _agent_enabled(), "last_call_at": act.get("last_ts"),
            "last_tool": act.get("last_tool", ""), "calls_today": act.get("count", 0)}


# ---------- 索引 ----------

@app.get("/api/status")
def status():
    return _status()


_scan_lock = threading.Lock()  # 全量扫描互斥（rescan/reindex 防并发重入，非阻塞抢锁）


@app.post("/api/ingest/rescan")
def rescan():
    if _state.get("readonly"):
        raise HTTPException(403, "只读实例（智能体接入）：索引操作不可用")
    emb = _require_emb()
    kdir = Path((_state["cfg"] or {}).get("knowledge_dir") or "")
    if not kdir.exists():
        raise HTTPException(400, "知识文件夹未配置或不存在")
    if not _scan_lock.acquire(blocking=False):
        raise HTTPException(409, "索引正在进行中")
    fp = desk_settings.emb_fingerprint((_state["cfg"] or {}).get("emb"))

    def run():
        try:
            pipeline_desktop.ingest_knowledge_dir(kdir, emb, fp)
        finally:
            _scan_lock.release()

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True}


@app.post("/api/ingest/reindex")
def reindex():
    """向量模型变更后的重建：清向量表（保留 embed_cache），逐文件强制重摄入。"""
    if _state.get("readonly"):
        raise HTTPException(403, "只读实例（智能体接入）：索引操作不可用")
    if pipeline_desktop.progress()["running"] or not _scan_lock.acquire(blocking=False):
        raise HTTPException(409, "索引正在进行中")  # 先查冲突再清库，防清库后 409 留下空索引
    store_vec.drop_vectors()
    emb = _require_emb()
    kdir = Path((_state["cfg"] or {}).get("knowledge_dir") or "")
    if not kdir.exists():
        _scan_lock.release()
        raise HTTPException(400, "知识文件夹未配置或不存在")
    fp = desk_settings.emb_fingerprint((_state["cfg"] or {}).get("emb"))
    store_vec.set_fingerprint(fp)

    def run():
        try:
            pipeline_desktop.ingest_knowledge_dir(kdir, emb, fp, force=True)
        finally:
            _scan_lock.release()

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True}


@app.get("/api/ingest/status")
def ingest_status():
    return pipeline_desktop.progress()


# ---------- 向量化统计（统计页数据源；按需计算，无后台任务/周期落盘） ----------

@app.get("/api/stats/overview")
def stats_overview():
    cfg = _state["cfg"] or {}
    kdir = cfg.get("knowledge_dir", "")
    # 目录 walk 只 scandir 不读文件，但万级以上每次刷新全扫变秒级——60s TTL 缓存
    # （统计数字分钟级滞后无感；换目录由 dir 不匹配自然失效，2026-10-18 排查 P3-3）
    total_in_dir = 0
    if kdir and Path(kdir).is_dir():
        cache = _state.get("dir_count")
        if cache and cache["dir"] == kdir and time.time() - cache["ts"] < 60:
            total_in_dir = cache["n"]
        else:
            total_in_dir = len(pipeline_desktop.iter_knowledge_files(Path(kdir)))
            _state["dir_count"] = {"dir": kdir, "n": total_in_dir, "ts": time.time()}
    client = _state.get("emb_client")
    emb_stats = client.stats if client else None
    return {
        "since": emb_stats["since"] if emb_stats else None,
        "emb": {b: emb_stats[b] for b in ("text", "image", "query")} if emb_stats else None,
        "emb_retries": emb_stats["retries"] if emb_stats else 0,
        # 检索端到端总耗时（最近 200 条 retrieve-log 聚合）——emb.query 只是查询编码一步，
        # 单列此行防「编码 222ms 掩盖检索 16s」重演（2026-10-18 排查 P1-1）
        "retrieve": log_maintenance.retrieve_stats(cs.RETRIEVE_LOG),
        "files": {
            "total_in_dir": total_in_dir,
            "vectorized": store_vec.count_vectorized_files(),  # 按向量行实况（reindex 中间态从 0 涨）
            "skipped": store_vec.count_skipped(),  # 不摄入登记（超大/不支持/损坏/permanent）
            "new_1d": store_vec.count_new_since(1),
            "new_7d": store_vec.count_new_since(7),
            "chunks": store_vec.count(),
        },
        "watch": _watch_status(),
        "knowledge_dir": kdir,
        "ingest": pipeline_desktop.progress(),
        "needs_reindex": _status()["needs_reindex"],
        "missing_vectors": len([p for p in store_vec.files_missing_vectors() if Path(p).exists()]),
        "expiry": {"months": expiry.months_of(cfg),
                   "label": expiry.EXPIRY_LABELS[expiry.months_of(cfg)],
                   "last_sweep": _state.get("last_sweep")},
    }


@app.get("/api/stats/errors")
def stats_errors(limit: int = 200):
    return {"errors": store_vec.recent_errors(min(limit, 1000))}


@app.get("/api/stats/skipped")
def stats_skipped():
    """未摄入文件清单（超大/不支持/损坏/permanent）——按策略不处理，不是问题文件。"""
    return {"items": store_vec.skipped_rows()}


@app.get("/health")
def health():
    st = _status()
    return {"ok": True, "emb_configured": st["emb_configured"], "chunks": st["chunks"]}


# ---------- 前端静态托管（SPA）：打包版读 resources/dist，开发态读 web/dist ----------

if os.environ.get("JIANSUO_DIST"):
    _DIST = Path(os.environ["JIANSUO_DIST"])
elif getattr(sys, "frozen", False):
    # 打包态（PyInstaller onedir）：exe 在 <install>/resources/backend/，前端在 <install>/resources/dist
    # （不能用 __file__：冻结后 __file__ 指向 _internal/ 内，解析不到 resources/dist）
    _DIST = Path(sys.executable).resolve().parent.parent / "dist"
else:
    # 开发态：仓库 web/dist（desktop/resources/dist 是打包 staging 目录，不用，防陈旧产物）
    _DIST = Path(__file__).resolve().parent.parent.parent / "web" / "dist"

if _DIST.exists():
    _DIST_RESOLVED = _DIST.resolve()

    @app.get("/{full_path:path}")
    def spa(full_path: str):
        """SPA 托管：静态资源直发，其余路径回退 index.html（前端路由接管）。
        resolve + 前缀校验防穿越：.. 段与 Windows 绝对路径（Path 拼接遇绝对路径丢弃左侧）
        都会逃逸 dist 目录（2026-09-28 对抗审查）。
        未匹配的 /api/* 回 404 JSON 而非 200 HTML——调用方（MCP 客户端等）按 JSON 解析
        响应体，HTML 会让错误以解码异常的形态浮出，掩盖「端点拼错」的真实原因
        （2026-10-16 审查 P3-②）。"""
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(404, f"未知接口: /{full_path}")
        p = (_DIST_RESOLVED / full_path).resolve()
        if full_path and p.is_relative_to(_DIST_RESOLVED) and p.is_file():
            return FileResponse(p)
        return FileResponse(_DIST / "index.html")

"""FingertipR 桌面版摄入管线：loaders（officecli 渲染后端）→ chunker（字符估算）→ 远程向量 API → sqlite-vec。

- 向量走 desktop/backend/embedders/（适配器层：wemm/qwen3vl，内容哈希缓存），存储走 store_vec（sqlite-vec）；
- Office 页图由 render_office 直出 PNG（摄入时只渲首页+需编码页，其余页图服务层懒渲染）；
- docx 无页码映射（引用到文件级）；老格式 .doc/.xls/.ppt 桌面版不支持，is_ingestible 口径直接剔除（EFFECTIVE_EXTS）。

页图落盘与 payload 路径约定与本机版一致（data 目录下相对路径），web 前端展示逻辑零改动复用。
"""
import hashlib
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from config import settings as cs
from config.settings import DATA_DIR, LEGACY_OFFICE, SUPPORTED_EXTS

# 桌面版可摄入格式：SUPPORTED_EXTS 是 Mac 共享白名单（含老格式，Mac 走 LibreOffice 转换）；
# 桌面版 officecli 后端不支持老格式（loaders._load_legacy 抛错），从口径中剔除——
# 否则老格式文件每次扫描都反复尝试摄入、污染统计页错误清单，检索页格式提示也会误导用户
EFFECTIVE_EXTS = SUPPORTED_EXTS - set(LEGACY_OFFICE)
from ingest import chunker, loaders, render, store

from desktop.backend import emb_breaker, log_maintenance, store_vec
from desktop.backend.embedders import BaseEmbedder, EmbError

NS = uuid.NAMESPACE_URL
MIN_IMAGE_BYTES = 8 * 1024  # 与本机版一致：小于此视为图标/装饰图，不入库

# 巨型文件策略（2026-10-16 二版，实测结论：体积分档上限废除）：
# - 体积与处理成本几乎不相关（15MB jpg=1 个向量 ~2s，3MB 的 300 页扫描 PDF=300 个图像
#   向量 ~1 小时）——0.3.2 的「PPTX>200MB、其余>10MB 不摄入」实机误伤（本机 15.4MB jpg
#   被删索引），改为「文本 always 全量 + 图像编码按页截断」，只留 500MB 病态文件兜底；
# - 图像编码上限 MAX_EMBED_PAGES=60（沿用 xlsx MAX_XLSX_PAGES 先例口径）：单文件图像
#   页/嵌入图编码不超过 60 个，文本全量入库，截断事实记 stage='truncate' 浮出统计页；
# - grandfather：已在库文件不受策略追溯（成本早已付过），策略只拦新摄入。
HARD_MAX_INGEST_BYTES = 500 * 1024 * 1024
MAX_EMBED_PAGES = 60

_progress = {"running": False, "total": 0, "done": 0, "current": "",
             "current_detail": "", "paused": False, "errors": []}
_ingest_lock = threading.Lock()  # 摄入串行化（rescan / reindex / watcher 共用）

BREAKER_WAIT_S = 5  # 熔断打开时摄入循环的等待间隔（eval 可调小）


def oversized(path: Path, size: int) -> bool:
    return size > HARD_MAX_INGEST_BYTES


def register_oversized(path: Path, st: os.stat_result):
    """病态体积文件登记跳过名单（ingest_file 与 reconcile 同一入口，防口径漂移）。"""
    store_vec.mark_skipped(str(path.resolve()), path.name, "oversized",
                           f"{st.st_size / (1024 * 1024):.0f}MB 超过 500MB 兜底上限",
                           st.st_mtime, st.st_size)


# 确定性 load 失败的分类事实源在 loaders（UnsupportedFormatError/CorruptFileError，
# 检出点打标），此处只做 isinstance → kind 映射；禁止按第三方库消息文本反解
# （文案随依赖升级变化，隔层字符串匹配升级后静默退化，2026-10-16 审查共识）
def _classify_load_error(e: Exception) -> str | None:
    if isinstance(e, loaders.UnsupportedFormatError):
        return "unsupported"
    if isinstance(e, loaders.CorruptFileError):
        return "corrupt"
    return None


def progress() -> dict:
    return dict(_progress)


def file_hash_of(path: Path) -> str:
    # 1MB 分块流式：整文件 read_bytes 会让病态大文件烧等量内存（2026-10-18 排查 P3-2）
    h = hashlib.sha256()
    with path.open("rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()[:16]


def is_ingested(file_hash: str) -> bool:
    return store_vec.count() > 0 and bool(store_vec.ids_by_hash(file_hash))


def ingested_checker():
    """批量预载版 is_ingested：循环前取一次谓词（file_hash→bool），供 watcher 目录级
    循环使用——逐文件 is_ingested 每次新开 2 连接 + COUNT(*)（8.8ms/次，470 文件
    ~4s/轮纯开销，2026-10-18 排查 P2-3）。语义与 is_ingested 完全一致：
    vec 非空 且 children 有该 hash 行。循环内新摄入的文件不回访，快照过期无害。"""
    vec_nonzero = store_vec.count() > 0
    counts = store_vec.counts_by_hash()
    return lambda fh: vec_nonzero and bool(counts.get(fh))


def remap_path(file_hash: str, path: Path):
    """内容不变、路径变更（改名/移动/目录重组）：原地更新 files/children/parents/file_stats
    的路径与文件名，零重摄入。chunk/向量/页图均以 file_hash 为键，天然不受影响。"""
    store.update_path(file_hash, str(path.resolve()), path.name)
    store_vec.rename_file_stats(file_hash, path.name)


def dir_switch_diff(kdir: Path) -> dict:
    """换目录 diff 预览：内容 hash 口径比对新目录与现有索引。
    命中率（matched/indexed）是「是不是同一个库」的唯一判据——文件名在改名后不可靠，
    内容不会说谎。返回 remap（hash 命中、路径变了）/ new（未摄入）/ missing（索引有、磁盘无）。"""
    disk: dict[str, Path] = {}
    for f in iter_knowledge_files(kdir):
        try:
            disk.setdefault(file_hash_of(f), f)
        except OSError:  # 扫描瞬间被移走/占用：跳过，由 watcher 后续事件兜底
            continue
    indexed = store.all_files()
    remap: list[dict] = []
    missing: list[dict] = []
    for row in indexed:
        hit = disk.pop(row["file_hash"], None)
        if hit is None:
            missing.append(row)
        elif hit.resolve() != Path(row["path"]):
            remap.append({"file_hash": row["file_hash"], "to": hit})
    return {"indexed": len(indexed), "remap": remap,
            "new": sorted(disk.values()), "missing": missing}


def apply_dir_switch(diff: dict) -> dict:
    """应用换目录 diff：remap 原地改路径（零重摄入），missing 级联清索引。
    new 文件不动——随后的 ingest_knowledge_dir / watcher 校对会自动摄入
    （remap 过的文件走 mtime 快路径秒跳）。"""
    for r in diff["remap"]:
        remap_path(r["file_hash"], r["to"])
    for row in diff["missing"]:
        delete_by_hash(row["file_hash"])
    store_vec.clear_skipped()  # 换库后旧目录的跳过登记全部失效，新目录重新分类
    return {"remapped": len(diff["remap"]), "removed": len(diff["missing"]),
            "new": len(diff["new"])}


def delete_by_hash(file_hash: str, keep_stats: bool = False) -> int:
    ids = store_vec.ids_by_hash(file_hash)
    store_vec.delete_by_chunk_ids(ids)
    store.delete_by_hash(file_hash)
    render.cleanup_assets(file_hash)
    if not keep_stats:
        store_vec.delete_file_stats(file_hash)  # 统计/错误清单级联（reindex force 同 hash 场景保留）
    return len(ids)


def _log_skip(source: str, reason: str):
    # LOG_DIR 运行时读：设置页改日志目录后立即生效；getattr 兜底非桌面上下文（eval 脚本）
    log = getattr(cs, "LOG_DIR", DATA_DIR / "logs") / "ingest-skipped.jsonl"
    log_maintenance.append_jsonl(log, {"source": source, "reason": reason,
                                       "ts": datetime.now(timezone.utc).isoformat()})


def _cache_key(model_fp: str, kind: str, content: bytes) -> str:
    return f"{model_fp}|{kind}|{hashlib.sha256(content).hexdigest()}"


def _embed_texts(client: BaseEmbedder, fp: str, texts: list[str]) -> list[list[float]]:
    """逐条查缓存，未命中的批量编码后回写缓存。"""
    out: list[list[float] | None] = [None] * len(texts)
    todo: list[tuple[int, str]] = []
    for i, t in enumerate(texts):
        hit = store_vec.cache_get(_cache_key(fp, "t", t.encode()))
        if hit:
            out[i] = hit
        else:
            todo.append((i, t))
    for i in range(0, len(todo), 32):
        batch = todo[i : i + 32]
        _progress["current_detail"] = f"文本编码 {i + len(batch)}/{len(todo)}"  # 分母=待编码（缓存命中不占进度）
        vecs = client.embed_texts([t for _, t in batch])
        if len(vecs) != len(batch):
            # 适配器数量契约的收口兜底（2026-10-16 审查 P3-①）：数量不符且不抛错时，
            # zip 截断会让向量与 chunk 静默错位——比报错更危险。数量校验是适配器硬性契约
            raise RuntimeError(f"embed_texts 返回数量不符: {len(vecs)} != {len(batch)}")
        for (idx, t), v in zip(batch, vecs):
            store_vec.cache_put(_cache_key(fp, "t", t.encode()), v)
            out[idx] = v
    return [v for v in out if v is not None]


def _embed_images(client: BaseEmbedder, fp: str, blobs: list[bytes]) -> list[list[float]]:
    out: list[list[float] | None] = [None] * len(blobs)
    todo: list[tuple[int, bytes]] = []
    for i, b in enumerate(blobs):
        hit = store_vec.cache_get(_cache_key(fp, "i", b))
        if hit:
            out[i] = hit
        else:
            todo.append((i, b))
    for i in range(0, len(todo), 16):
        batch = todo[i : i + 16]
        _progress["current_detail"] = f"图像编码 {i + len(batch)}/{len(todo)}"
        vecs = client.embed_images([b for _, b in batch])
        if len(vecs) != len(batch):
            raise RuntimeError(f"embed_images 返回数量不符: {len(vecs)} != {len(batch)}")
        for (idx, b), v in zip(batch, vecs):
            store_vec.cache_put(_cache_key(fp, "i", b), v)
            out[idx] = v
    return [v for v in out if v is not None]


def _png_to_page_jpg(png: Path, file_hash: str, page: int) -> str:
    """officecli PNG → pages/<fh>/p<N>.jpg（1600px JPEG，与本机版页图规格一致）。返回相对路径。"""
    from PIL import Image
    from config.settings import PAGE_IMG_QUALITY, PAGE_IMG_WIDTH, PAGES_DIR

    out_dir = PAGES_DIR / file_hash
    out_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(png) as img:
        if img.width > PAGE_IMG_WIDTH:
            img = img.resize((PAGE_IMG_WIDTH, round(img.height * PAGE_IMG_WIDTH / img.width)),
                             Image.LANCZOS)
        img.convert("RGB").save(out_dir / f"p{page}.jpg", "JPEG", quality=PAGE_IMG_QUALITY)
    return str((out_dir / f"p{page}.jpg").relative_to(DATA_DIR))


def _render_office_pages(path: Path, res: dict, fh: str) -> dict[int, str]:
    """桌面版 Office 页图：摄入期渲首页（缩略图）+ 需编码页；embed_all_pages 时全渲（xlsx）。
    其余页由 app 层懒渲染。返回 {页号: 相对路径}。"""
    renderer = loaders._OFFICE_RENDERER
    assert renderer is not None
    out_dir = DATA_DIR / "tmp-render" / fh
    out_dir.mkdir(parents=True, exist_ok=True)
    wanted = {1} | set(res["embed_pages"])
    if res["embed_all_pages"]:
        pngs = renderer.render_all(path, path.suffix.lower(), out_dir)  # {page: png}
    else:
        pngs = {p: renderer.render_page(path, path.suffix.lower(), p, out_dir) for p in sorted(wanted)}
        pngs = {p: v for p, v in pngs.items() if v}
    page_images = {p: _png_to_page_jpg(png, fh, p) for p, png in pngs.items()}
    import shutil
    shutil.rmtree(out_dir, ignore_errors=True)  # 连目录一起清（空目录/异常残留 PNG 不累积）
    return page_images


class _Recorded(Exception):
    """已妥善处置的失败（ingest_errors 或 skipped_files 已写）：ingest_file 兜底 except
    不再重复记录。kind="error" → skipped_error（可恢复，watcher 退避重试）；
    其余 kind（oversized/unsupported/corrupt/permanent）→ skipped_<kind>（确定性，不重试）。"""

    def __init__(self, kind: str, msg: str):
        super().__init__(msg)
        self.kind = kind


def _embed_failure(e: Exception, fh: str, path: Path, resolved: str,
                   st: os.stat_result, side: str) -> Exception:
    """embed 失败三分流（返回待 raise 的异常，调用方 raise ... from e）：
    - EmbError(permanent=False) 可恢复（连接/5xx/超时打满重试）：计入熔断器 +
      记问题清单（恢复后校对自动补摄入）；
    - EmbError(permanent=True) 确定性（HTTP 4xx / 数量不符）：登记 skipped_files，
      不重试不熔断；
    - 非 EmbError 未分类：保守按可恢复记问题清单，但不计熔断（形态未知不乱判服务死）。"""
    msg = str(e)
    if isinstance(e, EmbError) and e.permanent:
        store_vec.mark_skipped(resolved, path.name, "permanent",
                               f"{side}向量编码被拒绝: {msg}", st.st_mtime, st.st_size)
        return _Recorded("permanent", msg)
    if isinstance(e, EmbError):
        if emb_breaker.breaker.on_failure():
            print(f"[breaker] 向量服务连续失败，摄入暂停并启动恢复探测: {msg[:120]}", flush=True)
        store_vec.add_file_error(fh, path.name, None, "embed", f"{side}向量编码失败: {msg}")
        return _Recorded("error", msg)
    store_vec.add_file_error(fh, path.name, None, "embed", f"{side}向量编码失败: {msg}")
    return _Recorded("error", msg)


def _do_ingest(path: Path, fh: str, client: BaseEmbedder, model_fp: str,
               st: os.stat_result) -> dict:
    store_vec.replace_file_errors(fh)  # 当前问题清单语义：摄入前清空该文件旧错误
    resolved = str(path.resolve())
    try:
        res = loaders.load(path)
    except Exception as e:
        kind = _classify_load_error(e)
        if kind:  # 确定性：登记跳过名单，不当「问题」
            store_vec.mark_skipped(resolved, path.name, kind, str(e), st.st_mtime, st.st_size)
            raise _Recorded(kind, str(e)) from e
        store_vec.add_file_error(fh, path.name, None, "load", str(e))
        raise _Recorded("error", str(e)) from e
    # 页图与缩略图（PDF / 图片文档走本机版原路径；Office 走 officecli 渲染后端）。
    # 渲染失败不拖垮文本摄入：Office 文件降级为纯文本索引（页图/缩略图缺失，可日后补渲）。
    # 图像页渲染/编码上限（2026-10-16 二版巨型文件策略）：超过 MAX_EMBED_PAGES 的页不渲
    # 不编码——渲染费是小头但 300 页扫描件的编码是真大头（每页 3-13s 本机推理）；
    # 文本全量不受影响。截断事实在 img_items 收口处统一记 stage='truncate' 浮出统计页。
    if len(res["embed_pages"]) > MAX_EMBED_PAGES:
        res = {**res, "embed_pages": res["embed_pages"][:MAX_EMBED_PAGES]}
    page_images: dict[int, str] = {}
    try:
        if res["render_office"]:
            _progress["current_detail"] = "渲染页图"
            page_images = _render_office_pages(path, res, fh)
            # 页级渲染差集（仅 pptx/docx 单页模式；xlsx 区域图空区是有意跳过、PDF 在共享代码，均不做差集）
            if not res["embed_all_pages"]:
                wanted = {1} | set(res["embed_pages"])
                for p in sorted(wanted - set(page_images)):
                    store_vec.add_file_error(fh, path.name, p, "render", "officecli 页图渲染失败")
            else:
                # xlsx 区域图最终失败（html 转换/Edge 截图均失败后）浮出问题清单：
                # 否则静默缺图，文件「摄入成功」永远 skipped_exists，缺口永远补不上
                fails = getattr(loaders._OFFICE_RENDERER, "last_failures", [])
                if fails:
                    store_vec.add_file_error(
                        fh, path.name, None, "render",
                        f"{len(fails)} 个区域页图渲染失败: {'; '.join(fails[:3])}")
        elif res["render_pdf"]:
            page_images = render.render_pdf_pages(res["render_pdf"], fh, res["embed_pages"])
        elif res["image_doc"]:
            page_images = render.render_image_doc(path, fh)
    except _Recorded:
        raise
    except Exception as e:
        _log_skip(path.name, f"页图渲染失败（文本索引不受影响）: {e}")
        store_vec.add_file_error(fh, path.name, None, "render", str(e))
        page_images = {}
    finally:
        if res["render_temp"] and res["render_pdf"]:
            import shutil
            shutil.rmtree(res["render_pdf"].parent, ignore_errors=True)
    thumb = render.make_thumb(DATA_DIR / page_images[1], fh) if 1 in page_images else None

    # 文本块
    children = chunker.chunk(res["text"], fh) if res["text"] else []
    try:
        text_vecs = _embed_texts(client, model_fp, [c["text"] for c in children]) if children else []
    except Exception as e:
        raise _embed_failure(e, fh, path, resolved, st, "文本") from e

    # 图片块：嵌入图（滤小图标）+ 需整页编码的渲染页 + 图片文档页图
    raw_items = [im for im in res["images"] if len(im["bytes"]) >= MIN_IMAGE_BYTES]
    if res["image_doc"] and 1 in page_images:
        raw_items = [{"bytes": (DATA_DIR / page_images[1]).read_bytes(), "page": 1}]
    # 需整页编码的页：embed_pages 指定页；embed_all_pages（xlsx）= 已渲出的全部区域图
    encode_pages = set(res["embed_pages"])
    if res.get("embed_all_pages"):
        encode_pages |= set(page_images)
    for p in sorted(encode_pages):
        if p in page_images:
            raw_items.append({"bytes": (DATA_DIR / page_images[p]).read_bytes(), "page": p})
    img_items = []
    # 单文件图像编码总量收口（巨型文件策略二版）：嵌入图（文档顺序）+ 渲染页图（页码顺序）
    # 合并后截断到 MAX_EMBED_PAGES——「前 60 个图像向量」是用户可预期的口径，
    # 文本与页图资产（缩略图/懒渲染页图）不受影响
    truncated_imgs = max(len(raw_items) - MAX_EMBED_PAGES, 0)
    if truncated_imgs:
        store_vec.add_file_error(
            fh, path.name, None, "truncate",
            f"图像 {len(raw_items)} 个超上限，按策略只编码前 {MAX_EMBED_PAGES} 个"
            f"（文本已全量入库；剩余 {truncated_imgs} 个图像不可检索）")
        raw_items = raw_items[:MAX_EMBED_PAGES]
    for im in raw_items:
        try:
            img_items.append({"bytes": render.downscale_for_encode(im["bytes"]),
                              "page": im["page"]})
        except Exception as e:
            _log_skip(path.name, f"第{im['page']}页嵌入图无法解码已跳过: {e}")
            store_vec.add_file_error(fh, path.name, im["page"], "decode", str(e))
    try:
        img_vecs = _embed_images(client, model_fp, [im["bytes"] for im in img_items]) if img_items else []
    except Exception as e:
        raise _embed_failure(e, fh, path, resolved, st, "图像") from e
    emb_breaker.breaker.on_success()  # 文件级编码全通：重置连续失败计数（开态只能由探测闭合）

    seen_parents: set[str] = set()
    vec_items: list[tuple[str, str, str | None, str | None, str | None, list[float]]] = []

    def add_parent(pid: str, page: int | None, text: str):
        if pid not in seen_parents:
            seen_parents.add(pid)
            store.upsert_parent(pid, fh, path.name, page, text)

    for c, v in zip(children, text_vecs):
        store.upsert_child(c["chunk_id"], fh, path.name, c["page"], c["text"])
        vec_items.append((c["chunk_id"], "text", c["parent_id"],
                          thumb, page_images.get(c["page"]), v))
        add_parent(c["parent_id"], c["parent_page"], c["parent_text"])

    page_parent: dict = {}
    for c in children:
        page_parent.setdefault(c["page"], c["parent_id"])  # 同页图片块共享文字块父块
    for i, (im, v) in enumerate(zip(img_items, img_vecs)):
        page = im["page"]
        desc = f"[图片] {path.name}" + (f" 第{page}页" if page else "")
        pid = page_parent.get(page) or str(uuid.uuid5(NS, f"{fh}:imgp{i}"))
        cid = f"{fh}:img{i}"
        store.upsert_child(cid, fh, path.name, page, desc)
        vec_items.append((cid, "image", pid, thumb, page_images.get(page), v))
        add_parent(pid, page, desc)

    if not vec_items:
        # 空文件（无文本无图）也登记 files 行：删除清理链与统计口径一致，且 file_stats 有记录可跳过重试
        store.register_file(fh, str(path.resolve()), path.name)
        return {"source": path.name, "status": "empty", "chunks": 0}
    store_vec.upsert_batch(vec_items)
    store.register_file(fh, str(path.resolve()), path.name)
    return {"source": path.name, "status": "ingested", "chunks": len(vec_items)}


_IGNORED_DIRS = frozenset({"$RECYCLE.BIN", "node_modules"})
_FILE_ATTRIBUTE_HIDDEN = 0x2  # Windows FILE_ATTRIBUTE_HIDDEN


def is_ingestible(path: Path) -> bool:
    """统一摄入过滤口径（watcher 实时事件与全量扫描共用，防两处逻辑漂移）：
    - 格式白名单（EFFECTIVE_EXTS：共享白名单剔除桌面版不支持的老格式 .doc/.xls/.ppt）；
    - 路径任意一级以 . 开头（隐藏文件/目录：.DS_Store、.obsidian、.git、.trash 等）；
    - Office 锁文件 ~$ 前缀；系统/噪音目录黑名单（$RECYCLE.BIN、node_modules）；
    - 0 字节空文件：无可检索内容，且全空文件共享同一内容 hash（e3b0c442…）会互相顶替
      只跟踪一份，统计页「可摄入 vs 已向量化」出现无解释的差值（2026-10-09 实踩）；
    - Windows 隐藏属性文件（右键设为隐藏，不要求点开头）。
    已知边界：知识根目录本身若以 . 开头，其下文件全部被排除（不要用隐藏目录做知识库）；
    Windows 隐藏属性只查文件本身，父目录带隐藏属性时其下文件仍会被摄入；
    拷贝中瞬间 0 字节的文件被跳过，写入完成的 modified 事件会再触发摄入，不丢。
    """
    if path.suffix.lower() not in EFFECTIVE_EXTS:
        return False
    for part in path.parts:
        if part.startswith(".") or part in _IGNORED_DIRS:
            return False
    if path.name.startswith("~$"):
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    if st.st_size == 0:
        return False
    attrs = getattr(st, "st_file_attributes", 0)  # 仅 Windows 有此字段
    return not (attrs & _FILE_ATTRIBUTE_HIDDEN)


def iter_knowledge_files(kdir: Path) -> list[Path]:
    """受监控的可摄入文件清单（全量扫描与统计页 walk 共用，防口径漂移）。
    os.walk 手动下钻：隐藏/黑名单目录直接剪枝，不遍历 .git/node_modules 等内容。"""
    out = []
    for root, dirs, files in os.walk(kdir):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in _IGNORED_DIRS]
        for fn in files:
            p = Path(root) / fn
            if is_ingestible(p):
                out.append(p)
    return sorted(out)


def ingest_file(path: Path, client: BaseEmbedder, model_fp: str, force: bool = False) -> dict:
    try:
        st = path.stat()
        resolved = str(path.resolve())
        # 跳过名单快路径：登记在案且内容未变 → 直接跳过，连内容 hash 都不读盘
        # （超大文件全量读盘是大开销；跳过名单本身即「已评估」的事实）
        if not force and store_vec.is_skipped_current(resolved, st.st_mtime, st.st_size):
            return {"source": path.name, "status": "skipped_known", "chunks": 0}
        # 超大判定在 hash 之前：不摄入的文件不读盘（2026-10-16 大规模批次）
        if oversized(path, st.st_size):
            old_fh = store.hash_by_path(resolved)
            if old_fh and not force:
                prev = store_vec.stats_by_path(resolved)
                if prev is not None and prev["mtime"] is not None:
                    unchanged = store_vec.stat_unchanged(prev["mtime"], prev["size"],
                                                         st.st_mtime, st.st_size)
                else:
                    # 历史补录行 mtime NULL，无 stat 可判：读一次 hash 定论并写回统计
                    # （一次性成本，此后走 stat 快路径不再读盘）
                    unchanged = file_hash_of(path) == old_fh
                    if unchanged:
                        store_vec.touch_file_stats(old_fh, st.st_mtime, st.st_size)
                if unchanged and is_ingested(old_fh):
                    # grandfather：已索引且内容未变的文件不受策略追溯（成本早已付过，
                    # 删了是纯损失——0.3.2 体积上限曾误删本机 3 个已可检索文件）
                    return {"source": path.name, "status": "skipped_exists", "chunks": 0}
                # 内容已变（stat 不符）：旧 hash 是变更前内容的身份，不是磁盘当前内容——
                # 继续保留会让检索永远命中已不存在的内容且无任何提示（2026-10-16 审查
                # P1-① grandfather 盲区）。清旧索引 + 登记 oversized
                delete_by_hash(old_fh)
            elif old_fh:
                # reindex(force)/有元数据无向量中间态：按当前策略清干净，不留自相矛盾
                delete_by_hash(old_fh)
            register_oversized(path, st)
            return {"source": path.name, "status": "skipped_oversized", "chunks": 0}
        fh = file_hash_of(path)
    except OSError as e:
        # 文件在摄入窗口消失/不可读（批量循环无一兜底，一粒坏文件曾可炸穿全量重扫与
        # 启动 heal——heal 线程死亡还会让修复纪元永不推进，每次启动全量白跑。2026-09-28 审查）
        _log_skip(path.name, f"文件不可读: {e}")
        return {"source": path.name, "status": "skipped_error", "chunks": 0}
    with _ingest_lock:  # rescan 线程与 watcher 线程串行化（防并发写库与重复烧远程 API）
        # 文件内容变更（路径同、hash 变）：先清旧版本索引，防新旧两版同时参与召回
        old_fh = store.hash_by_path(resolved)
        if old_fh and old_fh != fh:
            delete_by_hash(old_fh)
        if is_ingested(fh) and not force:
            _touch_stats_mtime(fh, path)  # 快路径回填：升级前补录的行缺 mtime/size
            return {"source": path.name, "status": "skipped_exists", "chunks": 0}
        if force:
            delete_by_hash(fh, keep_stats=True)  # reindex 保留 file_stats 行，ingested_at 由 COALESCE 兜底
        t0 = time.time()
        try:
            r = _do_ingest(path, fh, client, model_fp, st)
        except _Recorded as e:
            _log_skip(path.name, str(e) if e.kind == "error" else f"不摄入（{e.kind}）: {e}")
            return {"source": path.name, "status": f"skipped_{e.kind}", "chunks": 0}
        except Exception as e:  # 未分类错误（chunker 等）：记 load 阶段兜底
            _log_skip(path.name, str(e))
            store_vec.add_file_error(fh, path.name, None, "load", f"未分类: {e}")
            return {"source": path.name, "status": "skipped_error", "chunks": 0}
        if r["status"] in ("ingested", "empty"):
            store_vec.unskip_path(resolved)  # 曾跳过（如超大后压缩替换）：摄入成功清登记
            try:
                st = path.stat()  # 摄入数秒内文件被移走/删除：丢本次统计更新，不炸批量循环
            except OSError:
                return r
            store_vec.upsert_file_stats(fh, path.name, st.st_mtime, st.st_size,
                                        r["chunks"], round(time.time() - t0, 1))
        return r


def _touch_stats_mtime(file_hash: str, path: Path):
    """skipped_exists 时回填 mtime/size（reconcile 补录的历史行为 NULL，下一次 rescan 才能走快路径）。
    文件在窗口期消失：静默跳过（下轮校对按「索引有、磁盘无」正常清理）。"""
    try:
        st = path.stat()
    except OSError:
        return
    store_vec.touch_file_stats(file_hash, st.st_mtime, st.st_size)


def ingest_knowledge_dir(kdir: Path, client: BaseEmbedder, model_fp: str,
                         force: bool = False) -> dict:
    """全量扫描摄入（首轮索引 / 手动重扫）。进度写 _progress 供 /api/ingest/status 轮询。
    force=True（重建索引场景）：逐文件先删旧索引再摄入（embed_cache 使命中内容不重烧 API）。
    非 force 时走 mtime+size 快路径：未变更文件不读字节直接跳过（大文件夹秒级）。"""
    files = iter_knowledge_files(kdir)

    def _size(f: Path) -> int:
        try:
            return f.stat().st_size
        except OSError:
            return 0

    # 先小后大：巨型文件（扫描报告/手册）单文件耗时几十分钟起，排在最后避免阻塞
    # 快速覆盖库的大头（2026-10-16 某台机器实踩：开工 1 小时卡在同一个 60 分钟文件上）
    files = sorted(files, key=_size)
    _progress.update(running=True, total=len(files), done=0, current="",
                     current_detail="", paused=False, errors=[])
    ok = 0
    try:
        for f in files:
            # 熔断打开（向量服务故障）：暂停等待恢复，不再逐文件空转烧重试
            # （2026-10-16 某台机器实踩：服务死后 40 分钟队列零进展）。恢复由 app 探测线程闭合
            while emb_breaker.breaker.is_open():
                _progress["paused"] = True
                time.sleep(BREAKER_WAIT_S)
            _progress["paused"] = False
            _progress["current"] = f.name
            _progress["current_detail"] = ""
            if not force and _unchanged(f):
                _progress["done"] += 1
                continue
            t0 = time.time()
            try:  # 一粒坏文件不炸穿全量扫描（剩余文件仍要摄入；详情进 ingest-skipped.jsonl）
                r = ingest_file(f, client, model_fp, force=force)
            except Exception as e:
                _log_skip(f.name, f"摄入异常（未分类兜底）: {e}")
                r = {"source": f.name, "status": "skipped_error", "chunks": 0}
            r["elapsed_s"] = round(time.time() - t0, 1)
            if r["status"] == "skipped_error":
                _progress["errors"].append({"file": f.name, "reason": "见 ingest-skipped.jsonl"})
            ok += r["status"] == "ingested"
            _progress["done"] += 1
            print(f"  [{r['status']}] {r['source']} chunks={r['chunks']} ({r['elapsed_s']}s)", flush=True)
    finally:
        _progress.update(running=False, current="", current_detail="", paused=False)
    return {"total": len(files), "ingested": ok}


def _unchanged(f: Path) -> bool:
    """mtime 快路径：path→file_stats 的 mtime+size 双等（判定收口 store_vec._stat_unchanged）
    视为未变更。空文件（chunks=0 无 children）凭 file_stats 跳过；其余再确认向量行在库
    （防 drop_vectors 中间态）。"""
    try:
        st = f.stat()
    except OSError:
        return False
    prev = store_vec.stats_by_path(str(f.resolve()))
    if not prev or not store_vec.stat_unchanged(prev["mtime"], prev["size"],
                                                st.st_mtime, st.st_size):
        return False
    row = store_vec.file_stats_row(prev["file_hash"])
    if row and row["chunks"] == 0:
        return True  # 空文件：无向量行可查，file_stats 即为事实
    return is_ingested(prev["file_hash"])

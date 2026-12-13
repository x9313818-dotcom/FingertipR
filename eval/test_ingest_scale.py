"""大规模摄入健壮性回归测试（2026-10-16 批次：2800 文件场景，某台机器日志复盘）。

不依赖真实向量服务与 Electron：monkeypatch 独立临时 index.db + 打桩 embed client。

覆盖场景：
- 超大文件：超过按格式的体积上限 → skipped_oversized + 登记 skipped_files，
  不进 ingest_errors、不读内容（hash 不计算）
- 假 xls（OLE2 头改后缀）→ skipped_unsupported；损坏 PDF → skipped_corrupt
- embed HTTP 400 → skipped_permanent，且不计入熔断（确定性失败不是服务故障）
- embed 连接/5xx 打满重试 → skipped_error + 计入熔断，连续 3 次熔断打开；
  熔断期 watcher 静默跳过（不调 ingest_file）；闭合后恢复
- 跳过快路径：登记在案且未变更 → skipped_known，不读盘算 hash
- reconcile 快路径：mtime+size 未变文件不读盘（信任已存 hash）；新增才读；
  skipped 文件磁盘删除后登记被 prune
- 扫描循环熔断暂停：打开时 _progress.paused=True 且不推进，闭合后续跑完成
- clear_skipped(kinds=("permanent",))：只清 permanent（emb 配置变更重评估口径）

用法：desktop/backend/.venv 的 python eval/test_ingest_scale.py（仓库根目录下运行）
"""
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ingest import chunker, loaders, store
from desktop.backend import emb_breaker, pipeline_desktop, store_vec, watch_desktop
from desktop.backend.embedders import EmbError

# 桌面版免 transformers：token 计数走注入（__main__ 同款字符估算）
chunker.set_token_counter(
    lambda s: sum(1 for c in s if "一" <= c <= "鿿") + (len(s) - sum(1 for c in s if "一" <= c <= "鿿")) // 4)


class StubClient:
    """打桩 embed client：按 mode 决定 embed_texts 行为（图像本批次用例不涉及）。
    抛 EmbError 类型化异常——熔断/永久分类的事实在类型上，不在消息文本上。"""

    def __init__(self, mode: str = "ok"):
        self.mode = mode
        self.calls = 0

    def embed_texts(self, texts, is_query=False):
        self.calls += 1
        if self.mode == "ok":
            return [[0.1, 0.2, 0.3, 0.4]] * len(texts)
        if self.mode == "http400":
            raise EmbError("向量 API HTTP 400: {\"error\":{\"message\":\"'input' must be a non-empty string\"}}",
                           permanent=True)
        if self.mode == "server500":
            raise EmbError("向量 API 调用失败（重试 3 次后）: HTTP 500: Internal Server Error",
                           permanent=False)
        raise AssertionError(self.mode)

    def embed_images(self, blobs):
        return [[0.1, 0.2, 0.3, 0.4]] * len(blobs)


class Fixture:
    def __init__(self, root: Path):
        self.root = root
        self.db = root / "index.db"
        store.CHUNKS_DB = self.db
        store_vec.CHUNKS_DB = self.db
        store.init_db()
        store_vec.init_stats_tables()
        self.kdir = root / "knowledge"
        self.kdir.mkdir()
        emb_breaker.breaker.close()  # 全局熔断器逐用例复位

    def add_indexed(self, name: str, content: bytes) -> str:
        p = self.kdir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        fh = pipeline_desktop.file_hash_of(p)
        store.register_file(fh, str(p.resolve()), p.name)
        store.upsert_child(f"{fh}:c0", fh, p.name, 1, f"{name} 的正文内容凑足长度")
        store.upsert_parent(f"{fh}:p0", fh, p.name, 1, f"{name} 的父块")
        store_vec.upsert_file_stats(fh, p.name, p.stat().st_mtime, p.stat().st_size, 1, 0.1)
        return fh

    def drain_queue(self) -> list:
        import queue
        items = []
        while True:
            try:
                items.append(watch_desktop._q.get_nowait())
            except queue.Empty:
                return items


def test_oversized(fx: Fixture):
    p = fx.kdir / "病态大文件.md"
    p.write_bytes(b"x" * 2048)
    with mock.patch.object(pipeline_desktop, "HARD_MAX_INGEST_BYTES", 1024):
        r = pipeline_desktop.ingest_file(p, StubClient(), "fp")
    assert r["status"] == "skipped_oversized", r
    rows = store_vec.skipped_rows()
    assert len(rows) == 1 and rows[0]["kind"] == "oversized", rows
    assert "500MB" in rows[0]["detail"]  # 单一兜底上限（体积分档已废除）
    assert store_vec.recent_errors(10) == []  # 超大不是问题文件，不进问题清单
    print("  ok 病态体积文件：登记跳过名单，不进问题清单")


def test_oversized_no_read(fx: Fixture):
    p = fx.kdir / "超大.md"
    p.write_bytes(b"y" * 2048)
    with mock.patch.object(pipeline_desktop, "HARD_MAX_INGEST_BYTES", 1024), \
         mock.patch.object(pipeline_desktop, "file_hash_of",
                           side_effect=AssertionError("超大文件不该读盘算 hash")):
        r = pipeline_desktop.ingest_file(p, StubClient(), "fp")
    assert r["status"] == "skipped_oversized", r
    print("  ok 超大判定在 hash 之前：巨型文件不读盘")


def test_oversized_grandfather(fx: Fixture):
    """已在库文件不受超大策略追溯（0.3.2 曾误删本机 3 个已可检索文件）：
    非 force → 索引原样保留（skipped_exists）；force（reindex）→ 清干净 + 登记跳过。"""
    fh = fx.add_indexed("变大.md", b"originally small but now way over the limit!!")
    p = fx.kdir / "变大.md"
    with mock.patch.object(pipeline_desktop, "HARD_MAX_INGEST_BYTES", 16):
        # is_ingested 依赖向量表：建 4 维表并插一行向量
        from contextlib import closing
        with closing(store_vec._connect(4)):
            pass
        store_vec.upsert_batch([(f"{fh}:c0", "text", f"{fh}:p0", None, None,
                                 [0.1, 0.2, 0.3, 0.4])])
        r = pipeline_desktop.ingest_file(p, StubClient(), "fp")
        assert r["status"] == "skipped_exists", r  # grandfather：保留
        assert store.path_by_hash(fh) is not None
        assert store_vec.skipped_rows() == []  # 不登记（文件仍在库可检索）
        r = pipeline_desktop.ingest_file(p, StubClient(), "fp", force=True)
        assert r["status"] == "skipped_oversized", r  # reindex：按当前策略清干净
        assert store.path_by_hash(fh) is None
        assert [row["kind"] for row in store_vec.skipped_rows()] == ["oversized"]
        assert store_vec.files_missing_vectors() == []
    print("  ok 超大 grandfather：已索引保留 / reindex 清干净")


def test_unskip_only_when_gone(fx: Fixture):
    """unskip 守卫（0.3.2 实踩 bug）：策略性清索引触发的 _do_delete 不得删跳过登记——
    文件还在盘上；只有文件真从磁盘消失才清登记。"""
    p = fx.kdir / "超大登记.md"
    p.write_bytes(b"z" * 2048)
    st = p.stat()
    store_vec.mark_skipped(str(p.resolve()), p.name, "oversized", "d", st.st_mtime, st.st_size)
    watch_desktop._do_delete(str(p))  # 文件仍在盘上（策略性删除事件）
    assert len(store_vec.skipped_rows()) == 1  # 登记保留
    p.unlink()
    watch_desktop._do_delete(str(p))  # 真删除
    assert store_vec.skipped_rows() == []  # 登记清除
    print("  ok unskip 守卫：文件在盘上登记保留，真删除才清")


def test_fake_xls_unsupported(fx: Fixture):
    p = fx.kdir / "假表格.xlsx"
    p.write_bytes(b"\xd0\xcf\x11\xe0" + b"z" * 512)  # OLE2 魔数 = 老版 .xls 改后缀
    r = pipeline_desktop.ingest_file(p, StubClient(), "fp")
    assert r["status"] == "skipped_unsupported", r
    rows = store_vec.skipped_rows()
    assert len(rows) == 1 and rows[0]["kind"] == "unsupported", rows
    assert store_vec.recent_errors(10) == []
    print("  ok 假 xls（OLE2 改后缀）：unsupported 登记，不报错不重试")


def test_corrupt_pdf(fx: Fixture):
    p = fx.kdir / "损坏.pdf"
    p.write_bytes(b"%PDF-1.7 broken")
    with mock.patch.object(loaders, "load",
                           side_effect=loaders.CorruptFileError("Could not read Null object")):
        r = pipeline_desktop.ingest_file(p, StubClient(), "fp")
    assert r["status"] == "skipped_corrupt", r
    rows = store_vec.skipped_rows()
    assert len(rows) == 1 and rows[0]["kind"] == "corrupt", rows
    print("  ok 损坏 PDF（pymupdf Null object）：corrupt 登记")


def test_load_boundary_translation(fx: Fixture):
    """第三方库确定性损坏文案在 loaders.load 边界统一转译为 CorruptFileError——
    pipeline 不反解第三方消息文本（2026-10-16 altitude 审查：分类知识收口 loaders）。"""
    for msg in ("File is not a zip file", "Package not found at 'x.docx'",
                "Could not read Null object"):
        with mock.patch.object(loaders, "LOADERS",
                               {".pdf": lambda p: (_ for _ in ()).throw(ValueError(msg))}):
            try:
                loaders.load(Path("x.pdf"))
                raise AssertionError(f"应抛异常: {msg}")
            except loaders.CorruptFileError:
                pass
    # 非已知模式的异常原样透传（不误标确定性）
    with mock.patch.object(loaders, "LOADERS",
                           {".pdf": lambda p: (_ for _ in ()).throw(ValueError("其他错误"))}):
        try:
            loaders.load(Path("x.pdf"))
            raise AssertionError("应抛异常")
        except ValueError as e:
            assert not isinstance(e, loaders.CorruptFileError)
    print("  ok loaders.load 边界：第三方损坏文案统一转译 CorruptFileError，未知异常透传")


def test_embed_400_permanent(fx: Fixture):
    p = fx.kdir / "空内容触发400.md"
    p.write_bytes("这是一段足够长的正文内容，用于通过 chunker 的最小长度门槛。".encode())
    r = pipeline_desktop.ingest_file(p, StubClient("http400"), "fp")
    assert r["status"] == "skipped_permanent", r
    rows = store_vec.skipped_rows()
    assert len(rows) == 1 and rows[0]["kind"] == "permanent", rows
    assert not emb_breaker.breaker.is_open()  # 确定性失败不计熔断（不是服务故障）
    # emb 配置变更口径：clear_skipped 只清 permanent，其他类别保留
    store_vec.mark_skipped(str((fx.kdir / "x").resolve()), "x", "corrupt", "d", 1.0, 1)
    store_vec.clear_skipped(kinds=("permanent",))
    kinds = [r2["kind"] for r2 in store_vec.skipped_rows()]
    assert kinds == ["corrupt"], kinds
    print("  ok embed HTTP 400：permanent 登记不熔断；clear_skipped 按类别清理")


def test_breaker_opens_and_watcher_skips(fx: Fixture):
    client = StubClient("server500")
    for i in range(3):  # 连续 3 次可恢复失败 → 熔断打开
        p = fx.kdir / f"f{i}.md"
        p.write_bytes(f"第 {i} 个文件的正文内容，长度足够通过门槛。".encode())
        r = pipeline_desktop.ingest_file(p, client, "fp")
        assert r["status"] == "skipped_error", r
    assert emb_breaker.breaker.is_open()
    assert len(store_vec.recent_errors(10)) == 3  # 可恢复失败仍记问题清单（恢复后自动补）
    # 熔断期 watcher 静默跳过：不调 ingest_file、不记错误、不重试
    p = fx.kdir / "期间新增.md"
    p.write_bytes("熔断期间新增的文件正文内容，长度足够。".encode())
    orig_cfp = watch_desktop._client_and_fp
    watch_desktop._client_and_fp = lambda: (object(), "fp")  # 不经过「client None 提前返回」
    try:
        with mock.patch.object(pipeline_desktop, "ingest_file",
                               side_effect=AssertionError("熔断期不该调 ingest_file")):
            watch_desktop._do_ingest(str(p))
    finally:
        watch_desktop._client_and_fp = orig_cfp
    emb_breaker.breaker.close()
    assert not emb_breaker.breaker.is_open()
    print("  ok 熔断：连续 3 次可恢复失败打开；熔断期 watcher 静默跳过")


def test_skip_fast_path_no_hash(fx: Fixture):
    p = fx.kdir / "已登记.md"
    p.write_bytes(b"some content here")
    st = p.stat()
    store_vec.mark_skipped(str(p.resolve()), p.name, "corrupt", "d", st.st_mtime, st.st_size)
    with mock.patch.object(pipeline_desktop, "file_hash_of",
                           side_effect=AssertionError("跳过名单命中不该读盘")):
        r = pipeline_desktop.ingest_file(p, StubClient(), "fp")
    assert r["status"] == "skipped_known", r
    # 内容变化（size 变）→ 快路径失效，重新评估
    p.write_bytes(b"some content here, changed")
    calls = []
    orig = pipeline_desktop.file_hash_of
    with mock.patch.object(pipeline_desktop, "file_hash_of",
                           side_effect=lambda q: (calls.append(q), orig(q))[1]):
        r = pipeline_desktop.ingest_file(p, StubClient("http400"), "fp")
    assert calls, "内容变化后应重新读盘评估"
    assert r["status"] == "skipped_permanent", r  # 重评估结果以新登记为准
    print("  ok 跳过快路径：未变更不读盘；内容变化自动重评估")


def test_reconcile_fast_path(fx: Fixture):
    fx.add_indexed("未变更.md", b"unchanged-content")
    (fx.kdir / "新增.md").write_bytes(b"brand new file")
    p_skip = fx.kdir / "跳过.md"
    p_skip.write_bytes(b"skip me")
    st = p_skip.stat()
    store_vec.mark_skipped(str(p_skip.resolve()), p_skip.name, "oversized", "d",
                           st.st_mtime, st.st_size)
    calls = []
    orig = pipeline_desktop.file_hash_of
    with mock.patch.object(pipeline_desktop, "file_hash_of",
                           side_effect=lambda q: (calls.append(Path(q).name), orig(q))[1]):
        watch_desktop._reconcile(fx.kdir)
    assert calls == ["新增.md"], calls  # 未变更与跳过名单文件都不读盘
    fx.drain_queue()
    # 磁盘删除 skipped 文件 → 下轮校对 prune 清登记
    p_skip.unlink()
    watch_desktop._reconcile(fx.kdir)
    assert store_vec.skipped_rows() == []
    fx.drain_queue()
    print("  ok reconcile 快路径：未变更信任已存 hash；skipped 不读盘、消失即清")


def test_embed_pages_truncation(fx: Fixture):
    """图像编码上限（巨型文件策略二版）：单文件图像（嵌入图+页图）超 MAX_EMBED_PAGES
    截断为前 60 个编码，文本全量入库，截断事实记 stage='truncate'。"""
    import io
    from PIL import Image

    big_jpg = None
    img = Image.effect_noise((256, 256), 64).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=95)
    big_jpg = buf.getvalue()
    assert len(big_jpg) >= 8192  # MIN_IMAGE_BYTES 之上才会进编码列表

    res = {"text": [{"text": "这是一段足够长的正文内容，用于通过 chunker 的最小长度门槛。", "page": 1}],
           "images": [{"bytes": big_jpg, "page": i} for i in range(1, 101)],  # 100 张嵌入图
           "render_pdf": None, "render_temp": False, "embed_pages": [],
           "image_doc": False, "render_office": False, "office_pages": 0,
           "embed_all_pages": False}
    p = fx.kdir / "图片超多.md"
    p.write_bytes("占位".encode())
    client = StubClient()
    seen_batches: list[int] = []
    orig_images = client.embed_images

    def spy(blobs):
        seen_batches.append(len(blobs))
        return orig_images(blobs)

    client.embed_images = spy
    with mock.patch.object(loaders, "load", return_value=res):
        r = pipeline_desktop.ingest_file(p, client, "fp")
    assert r["status"] == "ingested", r
    assert sum(seen_batches) == 60, seen_batches  # 100 张截断到 60
    errs = store_vec.recent_errors(10)
    assert any(e["stage"] == "truncate" and "60" in e["message"] for e in errs), errs
    assert store_vec.count() == 61  # 1 文本 chunk + 60 图像向量（文本全量不受影响）
    print("  ok 图像编码截断：100 张→前 60，文本全量，truncate 浮出统计")


def test_skip_epoch_reevaluates(fx: Fixture):
    """分类口径升级（SKIP_EPOCH +1）后旧登记重评估（0.3.3 实踩：0.3.2 的 10MB 误伤登记
    不随策略升级重评估的话，被误删的文件永远回不来）。"""
    from contextlib import closing
    p = fx.kdir / "旧登记.md"
    p.write_bytes("被旧口径登记跳过的文件正文内容，长度足够。".encode())
    st = p.stat()
    store_vec.mark_skipped(str(p.resolve()), p.name, "oversized", "d", st.st_mtime, st.st_size)
    with closing(store_vec._connect()) as db:  # 模拟旧纪元登记
        db.execute("UPDATE skipped_files SET epoch=0")
        db.commit()
    assert not store_vec.is_skipped_current(str(p.resolve()), st.st_mtime, st.st_size)
    r = pipeline_desktop.ingest_file(p, StubClient(), "fp")
    assert r["status"] == "ingested", r  # 重评估后正常入库
    assert store_vec.skipped_rows() == []  # 成功摄入清登记
    print("  ok SKIP_EPOCH：旧纪元登记重评估，误伤文件回库")


def test_scan_pauses_on_breaker(fx: Fixture):
    p = fx.kdir / "扫描文件.md"
    p.write_bytes("扫描循环熔断暂停用例的正文内容，长度足够通过门槛。".encode())
    emb_breaker.breaker.on_failure()
    emb_breaker.breaker.on_failure()
    emb_breaker.breaker.on_failure()
    assert emb_breaker.breaker.is_open()
    with mock.patch.object(pipeline_desktop, "BREAKER_WAIT_S", 0.05):
        t = threading.Thread(target=pipeline_desktop.ingest_knowledge_dir,
                             args=(fx.kdir, StubClient(), "fp"), daemon=True)
        t.start()
        time.sleep(0.3)
        prog = pipeline_desktop.progress()
        assert prog["paused"] and prog["done"] == 0, prog  # 暂停等待而非空转烧文件
        emb_breaker.breaker.close()
        t.join(timeout=10)
    assert not t.is_alive()
    prog = pipeline_desktop.progress()
    assert prog["done"] == 1 and not prog["paused"], prog
    assert store_vec.count() > 0  # 闭合后续跑完成，向量落库
    print("  ok 扫描循环：熔断暂停不推进，闭合后续跑完成")


def test_pdf_page_readable(fx: Fixture):
    """P0-①（2026-10-16 审查，生产库实证 19 个 PDF / 603 chunk 全 image、0 text）：
    _page_readable 乱码判定曾丢字符写成 count("")——str.count("") 恒返回 len+1，
    乱码率恒 >0.01 → 任何 PDF 文本层恒判不可读，文本从未入库。"""
    body = "这是一段正常的中文合同正文内容，" * 10  # 远长于 20 字阈值
    assert loaders._page_readable(body) is True
    assert loaders._page_readable("太短") is False  # 过短=扫描页
    garbled = body[:20] + "\ufffd" * 20  # 50% 乱码=字体子集嵌入
    assert loaders._page_readable(garbled) is False
    print("  ok _page_readable：正常文本可读，过短/乱码页判扫描件")


def test_oversized_grandfather_content_changed(fx: Fixture):
    """P1-①（2026-10-16 审查）：grandfather 盲区——watcher 路。已索引文件内容变更后
    超上限，旧 hash 只代表变更前内容：stat 已变 → 清旧索引 + 登记 oversized
    （旧行为静默保留已不存在内容的索引，永不纠正）；stat 未变 → grandfather 照旧。"""
    from contextlib import closing
    fh = fx.add_indexed("变大.md", b"originally small")
    p = fx.kdir / "变大.md"
    with closing(store_vec._connect(4)):
        pass
    store_vec.upsert_batch([(f"{fh}:c0", "text", f"{fh}:p0", None, None,
                             [0.1, 0.2, 0.3, 0.4])])
    with mock.patch.object(pipeline_desktop, "HARD_MAX_INGEST_BYTES", 8):
        # stat 未变 → grandfather 保留
        r = pipeline_desktop.ingest_file(p, StubClient(), "fp")
        assert r["status"] == "skipped_exists", r
        assert store.path_by_hash(fh) is not None
        assert store_vec.skipped_rows() == []
        # 内容变更（仍超上限）→ 清旧索引 + 登记 oversized
        p.write_bytes(b"now way over the limit!!")
        r = pipeline_desktop.ingest_file(p, StubClient(), "fp")
        assert r["status"] == "skipped_oversized", r
        assert store.path_by_hash(fh) is None
        assert [row["kind"] for row in store_vec.skipped_rows()] == ["oversized"]
    print("  ok grandfather 盲区（watcher 路）：未变保留 / 已变清旧索引+登记")


def test_reconcile_oversized_content_changed(fx: Fixture):
    """P1-① reconcile 路：校对不得把旧 hash 当磁盘当前内容的身份——stat 已变的
    已索引超大文件：清旧索引 + 登记 oversized（旧行为每轮启动重复同一误判）。"""
    from contextlib import closing
    fh = fx.add_indexed("变大.md", b"originally small")
    p = fx.kdir / "变大.md"
    with closing(store_vec._connect(4)):
        pass
    store_vec.upsert_batch([(f"{fh}:c0", "text", f"{fh}:p0", None, None, [0.1] * 4)])
    with mock.patch.object(pipeline_desktop, "HARD_MAX_INGEST_BYTES", 8):
        watch_desktop._reconcile(fx.kdir)  # 未变更：grandfather，索引保留
        assert store.path_by_hash(fh) is not None
        fx.drain_queue()
        p.write_bytes(b"now way over the limit!!")  # 内容变更
        watch_desktop._reconcile(fx.kdir)
        assert store.path_by_hash(fh) is None  # 旧索引已清
        assert [row["kind"] for row in store_vec.skipped_rows()] == ["oversized"]
        fx.drain_queue()
    print("  ok grandfather 盲区（reconcile 路）：内容变更后清旧索引 + 登记")


def test_embed_count_mismatch_raises(fx: Fixture):
    """P3-①（2026-10-16 审查）：适配器返回数量不符且不抛错时，zip 截断 + None 过滤
    会让向量与 chunk 静默错位（比报错更危险）。管线层收口：数量不符即 raise。"""
    class ShortClient(StubClient):
        def embed_texts(self, texts, is_query=False):
            return [[0.1, 0.2, 0.3, 0.4]] * (len(texts) - 1)  # 少返回一条且不抛错

    try:
        pipeline_desktop._embed_texts(ShortClient(), "fp", ["甲", "乙"])
        raise AssertionError("数量不符应 raise")
    except RuntimeError as e:
        assert "数量不符" in str(e), e
    print("  ok embed 数量契约收口：适配器少返回 → raise，拒绝静默错位")


def main():
    tests = (
        test_oversized,
        test_oversized_no_read,
        test_oversized_grandfather,
        test_oversized_grandfather_content_changed,
        test_reconcile_oversized_content_changed,
        test_pdf_page_readable,
        test_embed_count_mismatch_raises,
        test_unskip_only_when_gone,
        test_fake_xls_unsupported,
        test_corrupt_pdf,
        test_load_boundary_translation,
        test_embed_400_permanent,
        test_breaker_opens_and_watcher_skips,
        test_skip_fast_path_no_hash,
        test_reconcile_fast_path,
        test_embed_pages_truncation,
        test_skip_epoch_reevaluates,
        test_scan_pauses_on_breaker,
    )
    for fn in tests:  # 每个用例独立临时库，防跨用例污染（仓库惯例同 test_hardening）
        with tempfile.TemporaryDirectory() as tmp:
            fn(Fixture(Path(tmp)))
    print("全部通过：大规模摄入健壮性（超大/分类跳过/熔断/快路径/截断）")


if __name__ == "__main__":
    main()

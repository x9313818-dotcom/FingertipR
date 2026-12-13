"""健壮性加固回归测试（2026-09-28 对抗审查修复批次）。

不依赖真实向量服务与 Electron：monkeypatch 独立临时 index.db / 直调纯函数。

覆盖场景：
- SPA catch-all 路径穿越：.. 段与 Windows 绝对路径均回退 index.html，不读 dist 外文件
- store_vec.search：reindex drop_vectors 竞态（表被删）→ 返回空而非 500
- store_vec.delete_orphan_vectors：delete_by_hash 中断残留的孤儿向量被清理
- pipeline_desktop.ingest_file：文件在摄入窗口消失 → skipped_error 不抛（批量循环不中断）
- wemm._embed：服务端返回数量不符 → raise（防静默错位 + embed_cache 污染）
- render_office._err_text：.NET 异常取头部异常行，非异常输出取尾部
- render_office._check：≥5KB 损坏 PNG → failed 不抛（不炸整文件渲染）
- loaders.load_xlsx：单 sheet 超行数上限截断（monkeypatch 上限为 5 行验证逻辑）
- pipeline_desktop.is_ingestible：0 字节空文件排除（2026-10-09，空文件共享 hash 互相顶替）
- app.configure：启动探针成功不覆写存量模型指纹（needs_reindex 跨重启保持，2026-10-10）
- app.put_config：切模型确认收口后端——只改保留周期不弹 model_confirm；真切模型且库非空
  弹确认且不落盘；dim 0 与显式默认档同指纹不弹；确认重发才落盘（2026-10-11，双端漂移修复）
- 维度错配浮出：服务端模型被换/未加载（如 bge-small 顶替 EG2 出 384 维）时
  _status().emb_dim_mismatch 浮出 + search 维度错配打日志不静默（2026-10-11 实测发现）

用法：desktop/backend/.venv 的 python eval/test_hardening.py（仓库根目录下运行）
"""
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ingest import store
from desktop.backend import pipeline_desktop, store_vec
from desktop.backend.render_office import _check, _err_text


def _fresh_db(root: Path):
    db = root / "index.db"
    store.CHUNKS_DB = db
    store_vec.CHUNKS_DB = db
    store.init_db()
    store_vec.init_stats_tables()


def test_spa_path_traversal():
    from desktop.backend import app as app_mod
    assert hasattr(app_mod, "spa"), "web/dist 不存在导致 SPA 路由未注册（先 npm run build）"
    winini = Path(r"C:\Windows\win.ini")
    if not winini.exists():
        print("  skip SPA 穿越（无 C:\\Windows\\win.ini 参照物）")
        return
    marker = winini.read_bytes()[:40]
    for evil in ("..\\..\\..\\Windows\\win.ini", "..%2F..%2FWindows%2Fwin.ini",
                 r"C:\Windows\win.ini", "C:%5CWindows%5Cwin.ini"):
        r = app_mod.spa(evil)
        body = Path(r.path).read_bytes() if hasattr(r, "path") else b""
        assert marker not in body, f"穿越成功: {evil}"
        assert Path(r.path).name == "index.html", f"未回退 index.html: {evil} -> {r.path}"
    ok = app_mod.spa("index.html")
    assert Path(ok.path).name == "index.html"
    print("  ok SPA catch-all：.. 段与绝对路径穿越均回退 index.html")


def test_search_survives_drop_vectors():
    from contextlib import closing
    with tempfile.TemporaryDirectory() as td:
        _fresh_db(Path(td))
        with closing(store_vec._connect(4)):  # 建向量表
            pass
        store_vec.drop_vectors()
        assert store_vec.search([0.1, 0.2, 0.3, 0.4], "text", 5) == []
    print("  ok search：reindex drop_vectors 竞态返回空（不 500）")


def test_delete_orphan_vectors():
    from contextlib import closing
    with tempfile.TemporaryDirectory() as td:
        _fresh_db(Path(td))
        with closing(store_vec._connect(4)):
            pass
        # 正常 chunk（children 有行）+ 孤儿 chunk（children 无行）
        store.register_file("fh1", str(Path(td) / "a.md"), "a.md")
        store.upsert_child("fh1:c0", "fh1", "a.md", 1, "正文")
        store_vec.upsert_batch([("fh1:c0", "text", None, None, None, [0.1, 0.2, 0.3, 0.4]),
                                ("orphan:x", "text", None, None, None, [0.1, 0.2, 0.3, 0.4])])
        assert store_vec.delete_orphan_vectors() == 1
        hits = store_vec.search([0.1, 0.2, 0.3, 0.4], "text", 5)
        assert [cid for cid, _ in hits] == ["fh1:c0"], hits
        assert store_vec.delete_orphan_vectors() == 0  # 幂等
    print("  ok delete_orphan_vectors：孤儿清理且幂等")


def test_ingest_file_vanished(tmp_root: Path):
    _fresh_db(tmp_root)
    ghost = tmp_root / "不存在.md"
    r = pipeline_desktop.ingest_file(ghost, mock.Mock(), "fp")
    assert r["status"] == "skipped_error" and r["chunks"] == 0, r
    print("  ok ingest_file：文件消失 → skipped_error（批量循环不中断）")


def test_wemm_count_mismatch():
    from desktop.backend.embedders.wemm import WemmEmbedder
    emb = WemmEmbedder(base_url="http://x", api_key="")
    fake = {"data": [{"index": 0, "embedding": [0.1]}]}  # 请求 2 条只回 1 条
    with mock.patch.object(WemmEmbedder, "_post", return_value=fake):
        try:
            emb.embed_texts(["甲", "乙"])
            raise AssertionError("数量不符未抛出")
        except RuntimeError as e:
            assert "数量不符" in str(e)
    print("  ok wemm：返回数量不符 → raise（不错位、不污染 cache）")


def test_err_text_extracts_exception_line():
    dotnet = ("Unhandled exception. System.IO.IOException: The process cannot access "
              "the file because it is being used by another process.\n"
              "   at Foo.Bar()\n"
              "   at System.CommandLine.Invocation.InvocationPipeline.Invoke(ParseResult parseResult)")
    r = subprocess.CompletedProcess([], 1, "", dotnet)
    assert _err_text(r).startswith("System.IO.IOException"), _err_text(r)
    plain = subprocess.CompletedProcess([], 1, "", "Error: capture ceiling exceeded\n tail")
    assert "capture ceiling" in _err_text(plain)  # 非异常输出取尾部，_shot 的 ceiling 判断不受损
    print("  ok _err_text：.NET 异常取头部异常行，普通输出取尾部")


def test_check_corrupt_png_is_failed(tmp_root: Path):
    bad = tmp_root / "bad.png"
    bad.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 6000)  # ≥5KB 但非法内容
    assert _check(bad) == "failed"
    print("  ok _check：损坏 PNG → failed（单页失败不炸整文件渲染）")


def test_load_xlsx_row_cap(tmp_root: Path):
    import openpyxl
    from ingest import loaders
    p = tmp_root / "大表.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    for i in range(20):
        ws.append([f"行{i}", i])
    wb.save(p)
    with mock.patch.object(loaders, "MAX_XLSX_TEXT_ROWS", 5):
        res = loaders.load_xlsx(p)
    text = "\n".join(b["text"] for b in res["text"])
    assert "行4" in text and "行5" not in text, text[:200]
    print("  ok load_xlsx：超行数上限截断")


def test_empty_file_not_ingestible(tmp_root: Path):
    """2026-10-09：0 字节文件不可摄入——空内容共享同一 hash 会互相顶替只跟踪一份，
    统计页「可摄入 vs 已向量化」出现无解释差值。"""
    empty = tmp_root / "空.md"
    empty.write_bytes(b"")
    full = tmp_root / "有内容.md"
    full.write_text("正文", encoding="utf-8")
    assert not pipeline_desktop.is_ingestible(empty)
    assert pipeline_desktop.is_ingestible(full)
    scanned = pipeline_desktop.iter_knowledge_files(tmp_root)  # 同目录有其他用例残留文件，只断言包含关系
    assert full in scanned and empty not in scanned, scanned
    print("  ok is_ingestible：0 字节文件排除，非空正常")


def test_configure_preserves_stored_fingerprint():
    """2026-10-10 审查发现：configure() 启动探针成功即无条件 set_fingerprint，把
    「设置页切了模型但没点重建」的 needs_reindex 判定在重启后抹掉（stored 被改写
    成当前指纹 → 判等失效），维度错配时向量路被 OperationalError 吞掉静默返空。
    修复：仅无存量指纹时（首启/全新库）才落。"""
    from desktop.backend import app as app_mod
    from desktop.backend.embedders.base import BaseEmbedder
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _fresh_db(root)
        store_vec.set_fingerprint("wemm||http://old:18010|dim=0")  # 旧模型指纹存量
        kdir = root / "knowledge"
        kdir.mkdir()
        cfg = {"knowledge_dir": str(kdir),
               "emb": {"style": "embeddinggemma", "base_url": "http://127.0.0.1:9",
                       "api_key": "", "model": "", "dim": 768},
               "expiry": {"months": 0}, "watch": {"enabled": False}}
        fake_probe = lambda self: {"ok": True, "text_dim": 4, "image_dim": 4,
                                   "latency_s": 0}
        with mock.patch.object(BaseEmbedder, "test_connection", fake_probe):
            app_mod.configure(cfg, "t", 1)
        assert store_vec.stored_fingerprint() == "wemm||http://old:18010|dim=0", \
            store_vec.stored_fingerprint()
    # 全新库（无存量指纹）→ 正常落当前指纹
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _fresh_db(root)
        kdir = root / "knowledge"
        kdir.mkdir()
        cfg = {"knowledge_dir": str(kdir),
               "emb": {"style": "wemm", "base_url": "http://h:18010",
                       "api_key": "", "model": "", "dim": 0},
               "expiry": {"months": 0}, "watch": {"enabled": False}}
        fake_probe = lambda self: {"ok": True, "text_dim": 4, "image_dim": 4,
                                   "latency_s": 0}
        with mock.patch.object(BaseEmbedder, "test_connection", fake_probe):
            app_mod.configure(cfg, "t", 1)
        assert store_vec.stored_fingerprint() == "wemm||http://h:18010|dim=0", \
            store_vec.stored_fingerprint()
    print("  ok configure：存量指纹不被启动探针覆写，全新库正常落指纹")


def test_put_config_model_confirm():
    """2026-10-11 实测发现：改保留周期也弹「切换向量模型并重建」。
    根因：前端复制了指纹算法做保存前预检，后端加 DEFAULT_DIM 归一/FP_TAG 后前端没跟上
    （双端漂移）。修复：判定收口后端 put_config（dir_confirm 同模式），此处锁定后端口径。"""
    import os
    from contextlib import closing
    from desktop.backend import app as app_mod, desk_settings
    from desktop.backend.embedders.base import BaseEmbedder
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _fresh_db(root)
        with closing(store_vec._connect(4)):
            pass
        store.register_file("fh1", str(root / "a.md"), "a.md")
        store.upsert_child("fh1:c0", "fh1", "a.md", 1, "正文")
        store_vec.upsert_batch([("fh1:c0", "text", None, None, None, [0.1, 0.2, 0.3, 0.4])])
        assert store_vec.count() > 0
        kdir = root / "knowledge"
        kdir.mkdir()
        wemm = {"style": "wemm", "base_url": "http://h:18010", "api_key": "", "model": "", "dim": 0}
        eg = {"style": "embeddinggemma", "base_url": "http://127.0.0.1:8888/v1",
              "api_key": "", "model": "eg2", "dim": 0}
        app_mod._state["cfg"] = {"knowledge_dir": str(kdir), "emb": wemm,
                                 "expiry": {"months": 36}, "watch": {"enabled": False}}
        app_mod._state["emb_client"] = None
        app_mod._state["root_missing"] = False
        client = mock.Mock()
        client.test_connection.return_value = {"ok": True, "text_dim": 4, "image_dim": 4,
                                               "latency_s": 0}
        env = {"JIANSUO_NO_WATCH": "1"}
        with mock.patch.object(desk_settings, "save") as m_save, \
             mock.patch.object(desk_settings, "apply"), \
             mock.patch.object(app_mod, "_emb_client", return_value=client), \
             mock.patch.object(BaseEmbedder, "test_connection",
                               lambda self: client.test_connection()), \
             mock.patch.dict(os.environ, env):
            def put(emb, months=0, confirm=False):
                return app_mod.put_config(app_mod.ConfigPut(
                    knowledge_dir=str(kdir), emb=emb, expiry={"months": months},
                    watch={"enabled": False}, confirm_model_switch=confirm))
            # ① 只改保留周期（emb 原样回传）→ 不弹确认，正常保存
            r = put(dict(wemm), months=0)
            assert r.get("ok") and "model_confirm" not in r, r
            assert m_save.call_count == 1
            # ② 真切模型（wemm → embeddinggemma）且库非空 → 弹确认且不落盘
            r = put(dict(eg))
            assert not r.get("ok") and r["model_confirm"]["style"] == "embeddinggemma", r
            assert m_save.call_count == 1, "未确认就落盘"
            # ③ 确认重发 → 落盘
            r = put(dict(eg), confirm=True)
            assert r.get("ok"), r
            assert m_save.call_count == 2
            # ④ dim 0 与显式默认档（EG DEFAULT_DIM=768）同指纹 → 不弹（归一口径端到端）
            app_mod._state["cfg"] = {"knowledge_dir": str(kdir), "emb": eg,
                                     "expiry": {"months": 0}, "watch": {"enabled": False}}
            r = put({**eg, "dim": 768})
            assert r.get("ok") and "model_confirm" not in r, r
    print("  ok put_config：切模型确认收口后端，改保留周期/同档 dim 不再误弹")


def test_dim_mismatch_visibility():
    """2026-10-11 实测发现：Unsloth 服务端实际服务模型被换成 bge-small-en-v1.5（384 维
    纯文本），EG2 索引 768 维 → 查询向量维度错配，向量路 OperationalError 静默返空，
    检索只剩关键词命中、用户毫无线索。修复：探针维度 ≠ 索引维度时 status 浮出
    emb_dim_mismatch（前端 banner），search 维度错配打日志不静默。"""
    from contextlib import closing
    from desktop.backend import app as app_mod
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _fresh_db(root)
        with closing(store_vec._connect(768)):  # 索引按 768 维建表
            pass
        store.register_file("fh1", str(root / "a.md"), "a.md")
        store.upsert_child("fh1:c0", "fh1", "a.md", 1, "正文")
        store_vec.upsert_batch([("fh1:c0", "text", None, None, None, [0.1] * 768)])
        app_mod._state["cfg"] = {"knowledge_dir": str(root), "emb": None,
                                 "expiry": {"months": 0}, "watch": {"enabled": False}}
        app_mod._state.pop("emb_probe_dim", None)
        assert app_mod._status()["emb_dim_mismatch"] is None  # 无探针记录不误报
        app_mod._state["emb_probe_dim"] = 768
        assert app_mod._status()["emb_dim_mismatch"] is None  # 一致不浮出
        app_mod._state["emb_probe_dim"] = 384  # bge-small 顶替场景
        assert app_mod._status()["emb_dim_mismatch"] == {"index_dim": 768, "server_dim": 384}
        # 维度错配检索：返空不炸（日志分支），正常维度检索有命中
        assert store_vec.search([0.1] * 384, "text", 5) == []
        assert len(store_vec.search([0.1] * 768, "text", 5)) == 1
        # 探针部分失败（文本通/图像挂=纯文本模型顶替形态）也必须带 text_dim——
        # 否则维度错配 banner 恰恰在该场景永不触发
        from desktop.backend.embedders.base import BaseEmbedder

        class _TextOnly(BaseEmbedder):
            def _embed_texts(self, texts, is_query):
                return [[0.1] * 384 for _ in texts]

            def _embed_images(self, blobs):
                raise RuntimeError("向量 API HTTP 400: 'input' must be a non-empty string...")

        with mock.patch("desktop.backend.embedders.base._tcp_reachable", return_value=True):
            r = _TextOnly("http://x").test_connection()
        assert not r["ok"] and r["text_dim"] == 384 and "图像" in r["detail"], r
        app_mod._state.pop("emb_probe_dim", None)
    print("  ok 维度错配：status 浮出 emb_dim_mismatch + search 返空打日志不静默 + 部分失败探针带 text_dim")


def test_spa_unknown_api_404():
    """P3-②（2026-10-16 审查）：未匹配的 /api/* 不得回退 index.html（200 HTML）——
    调用方（MCP 客户端等）按 JSON 解析会把「端点拼错」浮成解码异常。应为 404。"""
    from fastapi import HTTPException
    from desktop.backend import app as app_mod
    assert hasattr(app_mod, "spa"), "web/dist 不存在导致 SPA 路由未注册（先 npm run build）"
    for p in ("api/nonexistent", "api/config/typo"):
        try:
            app_mod.spa(p)
            raise AssertionError(f"/{p} 应 404")
        except HTTPException as e:
            assert e.status_code == 404, e
    ok = app_mod.spa("index.html")  # 静态资源不受影响
    assert Path(ok.path).name == "index.html"
    print("  ok SPA catch-all：未知 /api/* 回 404，静态资源不受影响")


def test_put_config_root_missing_no_watch():
    """P0-②（2026-10-16 审查，安全装置自身的缺口）：root_missing 状态下保存无关设置，
    PUT 热应用段曾因 current_dir() is None 命中 _start_watch → watch() mkdir 重建空目录
    → reconcile 按「磁盘空」级联清全库。修复：目录未变更且 root_missing 时不拉起监控
    （目录恢复交给 root_probe 探测线程）。"""
    from desktop.backend import app as app_mod, desk_settings
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _fresh_db(root)
        store.register_file("fh1", str(root / "a.md"), "a.md")  # 索引非空是 root_missing 前提
        missing_dir = root / "被改名目录"  # 不存在
        emb = {"style": "wemm", "base_url": "http://h:18010",
               "api_key": "", "model": "", "dim": 0}
        app_mod._state["cfg"] = {"knowledge_dir": str(missing_dir), "emb": emb,
                                 "expiry": {"months": 0}, "watch": {"enabled": True}}
        app_mod._state["emb_client"] = None
        app_mod._state["root_missing"] = True
        client = mock.Mock()
        client.test_connection.return_value = {"ok": True, "text_dim": 4, "image_dim": 4,
                                               "latency_s": 0}
        with mock.patch.object(desk_settings, "save"), \
             mock.patch.object(desk_settings, "apply"), \
             mock.patch.object(app_mod, "_emb_client", return_value=client), \
             mock.patch.object(app_mod, "_start_watch") as m_watch, \
             mock.patch.object(app_mod, "_start_root_probe"), \
             mock.patch("desktop.backend.watch_desktop.current_dir", return_value=None):
            r = app_mod.put_config(app_mod.ConfigPut(
                knowledge_dir=str(missing_dir), emb=dict(emb), expiry={"months": 6},
                watch={"enabled": True}))
        assert r.get("ok"), r
        assert m_watch.call_count == 0, "root_missing 下保存无关设置不得拉起 watcher"
        assert app_mod._state["root_missing"] is True  # 目录仍不存在：标记保留，探测继续
        app_mod._state["root_missing"] = False
    print("  ok P0-②：root_missing 下保存配置不拉起 watcher（不建空目录、不清库）")


def test_put_config_dir_applied_presaves_before_model_confirm():
    """P1-②（2026-10-16 审查）：同轮换目录（已确认/自动 remap，库已改）+ 切模型
    （待确认）时，目录变更必须先落盘再返回 model_confirm——否则用户取消模型切换后，
    库已 remap 到新目录而 config.json 仍是旧目录，重启按旧目录校对会级联误删
    remap 后的索引。确认重发须带 confirm_dir_switch（前端同轮贯通），不重复弹窗。"""
    import os
    from contextlib import closing
    from desktop.backend import app as app_mod, desk_settings
    from desktop.backend.embedders.base import BaseEmbedder
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _fresh_db(root)
        with closing(store_vec._connect(4)):
            pass
        kdir1 = root / "库一"
        kdir2 = root / "库二"
        kdir1.mkdir()
        kdir2.mkdir()
        content = "同一内容，换目录 hash 命中自动 remap。".encode()
        (kdir1 / "a.md").write_bytes(content)
        (kdir2 / "a.md").write_bytes(content)
        fh = pipeline_desktop.file_hash_of(kdir1 / "a.md")
        store.register_file(fh, str((kdir1 / "a.md").resolve()), "a.md")
        store.upsert_child(f"{fh}:c0", fh, "a.md", 1, "正文")
        store_vec.upsert_batch([(f"{fh}:c0", "text", None, None, None, [0.1] * 4)])
        wemm = {"style": "wemm", "base_url": "http://h:18010",
                "api_key": "", "model": "", "dim": 0}
        eg = {"style": "embeddinggemma", "base_url": "http://127.0.0.1:8888/v1",
              "api_key": "", "model": "eg2", "dim": 0}
        app_mod._state["cfg"] = {"knowledge_dir": str(kdir1), "emb": wemm,
                                 "expiry": {"months": 0}, "watch": {"enabled": False}}
        app_mod._state["emb_client"] = None
        app_mod._state["root_missing"] = False
        client = mock.Mock()
        client.test_connection.return_value = {"ok": True, "text_dim": 4, "image_dim": 4,
                                               "latency_s": 0}
        env = {"JIANSUO_NO_WATCH": "1"}
        with mock.patch.object(desk_settings, "save") as m_save, \
             mock.patch.object(desk_settings, "apply"), \
             mock.patch.object(app_mod, "_emb_client", return_value=client), \
             mock.patch.object(BaseEmbedder, "test_connection",
                               lambda self: client.test_connection()), \
             mock.patch.object(pipeline_desktop, "ingest_knowledge_dir"), \
             mock.patch.dict(os.environ, env):
            # ① 同轮换目录（hash 全命中自动 remap）+ 切模型 → model_confirm，但目录已落盘
            r = app_mod.put_config(app_mod.ConfigPut(
                knowledge_dir=str(kdir2), emb=dict(eg), expiry={"months": 0},
                watch={"enabled": False}))
            assert not r.get("ok") and r.get("model_confirm"), r
            assert m_save.call_count == 1, "目录已应用就必须先落盘"
            assert m_save.call_args.args[0]["knowledge_dir"] == str(kdir2)
            assert store.path_by_hash(fh) == str((kdir2 / "a.md").resolve())  # remap 已生效
            # ② 确认重发（双确认 flag 同带，即前端修复后的行为）→ 落盘执行，不再弹窗
            r = app_mod.put_config(app_mod.ConfigPut(
                knowledge_dir=str(kdir2), emb=dict(eg), expiry={"months": 0},
                watch={"enabled": False},
                confirm_dir_switch=True, confirm_model_switch=True))
            assert r.get("ok"), r
            assert m_save.call_count == 2
    print("  ok P1-②：目录已应用先落盘再走模型确认；确认重发不重复弹窗")


def main():
    tests = [
        ("SPA 路径穿越", lambda: test_spa_path_traversal()),
        ("SPA 未知 API 404", lambda: test_spa_unknown_api_404()),
        ("search 竞态", lambda: test_search_survives_drop_vectors()),
        ("孤儿向量清理", lambda: test_delete_orphan_vectors()),
        ("wemm 数量校验", lambda: test_wemm_count_mismatch()),
        ("_err_text 提取", lambda: test_err_text_extracts_exception_line()),
        ("configure 指纹保护", lambda: test_configure_preserves_stored_fingerprint()),
        ("put_config 模型确认", lambda: test_put_config_model_confirm()),
        ("put_config root_missing 不起监控", lambda: test_put_config_root_missing_no_watch()),
        ("put_config 目录已应用先落盘", lambda: test_put_config_dir_applied_presaves_before_model_confirm()),
        ("维度错配浮出", lambda: test_dim_mismatch_visibility()),
    ]
    for name, fn in tests:
        fn()
    with tempfile.TemporaryDirectory() as td:  # 需要临时库/文件的用例
        root = Path(td)
        test_ingest_file_vanished(root)
        test_check_corrupt_png_is_failed(root)
        test_load_xlsx_row_cap(root)
        test_empty_file_not_ingestible(root)
    print("全部通过：健壮性加固批次")


if __name__ == "__main__":
    main()

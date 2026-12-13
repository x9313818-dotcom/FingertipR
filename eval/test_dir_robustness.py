"""外部目录变更健壮性测试（第一期：P0-a 换目录 diff + P0-b 移动原子化；
第二期：P1-a 目录级移动批量映射 + P1-b 打开自愈 + hash-first 启动校对 + 写入锁重试）。

不依赖真实向量服务与 Electron：monkeypatch 独立临时 index.db，直接验证存储层/管线/watcher 口径。

覆盖场景：
- store.update_path：改名后 files/children/parents 三表路径与文件名同步（检索卡片不留旧名）
- store_vec.rename_file_stats：统计表/错误清单文件名同步
- watcher _do_move：同内容移动 → remap 零重摄入；移动同时改内容 → 退化删旧摄新
- dir_switch_diff/apply_dir_switch：「原文件夹被改名」= 全量 remap；消失清索引；新增待摄入
- _do_dir_move：目录改名 → 其下同内容文件批量改路径；移动中改内容的清旧；目录外文件不动
- _do_dir_delete：目录删除 → 其下（含子目录）索引级联清除
- _reconcile（hash-first）：停机期改名/移动 remap，删除入队清索引，新增入队摄入
- app._relocate：打开时路径失效 → 同名候选 + hash 校验重定位并更新映射
- _do_ingest 重试：skipped_error 指数退避重试 3 次后不再排程

用法：desktop/backend/.venv 的 python eval/test_dir_robustness.py（仓库根目录下运行）
"""
import queue
import sys
import tempfile
import threading
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ingest import store
from desktop.backend import app as app_mod
from desktop.backend import pipeline_desktop, store_vec, watch_desktop


class Fixture:
    """独立临时库：store/store_vec 的 CHUNKS_DB 均 from-bind，须逐模块打补丁。"""

    def __init__(self, root: Path):
        self.root = root
        self.db = root / "index.db"
        store.CHUNKS_DB = self.db
        store_vec.CHUNKS_DB = self.db
        store.init_db()
        store_vec.init_stats_tables()
        self.kdir = root / "knowledge"
        self.kdir.mkdir()

    def add_indexed(self, name: str, content: bytes) -> str:
        """磁盘写文件 + 索引登记（files/children/file_stats 三表），返回 file_hash。"""
        p = self.kdir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        fh = pipeline_desktop.file_hash_of(p)
        store.register_file(fh, str(p.resolve()), p.name)
        store.upsert_child(f"{fh}:c0", fh, p.name, 1, f"{name} 的正文")
        store.upsert_parent(f"{fh}:p0", fh, p.name, 1, f"{name} 的父块")
        store_vec.upsert_file_stats(fh, p.name, p.stat().st_mtime, p.stat().st_size, 1, 0.1)
        return fh


def test_update_path(fx: Fixture):
    fh = fx.add_indexed("旧名.md", b"content-a")
    new_path = fx.kdir / "sub" / "新名.md"
    store.update_path(fh, str(new_path.resolve()), "新名.md")
    assert store.path_by_hash(fh) == str(new_path.resolve())
    assert store.hash_by_path(str(new_path.resolve())) == fh
    child = store.children_by_ids([f"{fh}:c0"])[0]
    assert child["source"] == "新名.md", child
    assert store.get_parent(f"{fh}:p0")["source"] == "新名.md"
    print("  ok store.update_path 三表路径/文件名同步")


def test_rename_file_stats(fx: Fixture):
    fh = fx.add_indexed("统计旧名.md", b"content-b")
    store_vec.add_file_error(fh, "统计旧名.md", None, "render", "渲染失败")
    store_vec.rename_file_stats(fh, "统计新名.md")
    assert store_vec.file_stats_row(fh)["source"] == "统计新名.md"
    errors = [e for e in store_vec.recent_errors(10) if e["file_hash"] == fh]
    assert errors and errors[0]["source"] == "统计新名.md", errors
    print("  ok store_vec.rename_file_stats 统计/错误清单同步")


def test_move_same_content_remaps(fx: Fixture, calls: list):
    fh = fx.add_indexed("移动我.md", b"content-c")
    src = fx.kdir / "移动我.md"
    dest = fx.kdir / "移动后.md"
    src.rename(dest)
    watch_desktop._do_move(str(src), str(dest))
    assert calls == [], calls  # 同内容：不得走删旧摄新
    assert store.path_by_hash(fh) == str(dest.resolve())
    assert store.children_by_ids([f"{fh}:c0"])[0]["source"] == "移动后.md"
    print("  ok watcher 同内容移动 → remap 零重摄入")


def test_move_changed_content_fallback(fx: Fixture, calls: list):
    fx.add_indexed("改内容.md", b"content-d-old")
    src = fx.kdir / "改内容.md"
    dest = fx.kdir / "改内容后.md"
    src.rename(dest)
    dest.write_bytes(b"content-d-new")  # 移动同时改了内容
    watch_desktop._do_move(str(src), str(dest))
    assert ("delete", str(src)) in calls and ("ingest", str(dest)) in calls, calls
    print("  ok watcher 移动+改内容 → 退化删旧摄新")


def test_dir_switch_diff_and_apply(fx: Fixture):
    fh_keep = fx.add_indexed("原位置.md", b"keep")          # 相对布局不变（根目录改名后路径仍变）
    fh_moved = fx.add_indexed("old/旧名.md", b"moved")       # 将被改名+换子目录
    fh_gone = fx.add_indexed("已删除.md", b"gone")           # 新目录中消失
    # 模拟「原文件夹被改名/重组」：新目录 = 同内容不同布局
    new_kdir = fx.root / "knowledge-renamed"
    new_kdir.mkdir()
    (new_kdir / "原位置.md").write_bytes(b"keep")
    (new_kdir / "new").mkdir()
    (new_kdir / "new" / "新名.md").write_bytes(b"moved")
    (new_kdir / "新增.md").write_bytes(b"brand-new")
    (fx.kdir / "已删除.md").unlink()

    diff = pipeline_desktop.dir_switch_diff(new_kdir)
    assert diff["indexed"] == 3, diff
    assert sorted(r["file_hash"] for r in diff["remap"]) == sorted([fh_keep, fh_moved]), diff["remap"]
    assert [r["file_hash"] for r in diff["missing"]] == [fh_gone], diff["missing"]
    assert [p.name for p in diff["new"]] == ["新增.md"], diff["new"]
    matched = diff["indexed"] - len(diff["missing"])
    assert matched == 2  # 命中率 2/3 ≥ 50% → app 层自动执行（不弹确认）

    summary = pipeline_desktop.apply_dir_switch(diff)
    assert summary == {"remapped": 2, "removed": 1, "new": 1}, summary
    assert store.path_by_hash(fh_moved) == str((new_kdir / "new" / "新名.md").resolve())
    assert store.children_by_ids([f"{fh_moved}:c0"])[0]["source"] == "新名.md"
    assert store.path_by_hash(fh_keep) == str((new_kdir / "原位置.md").resolve())
    assert store.path_by_hash(fh_gone) is None            # 消失文件级联清索引
    assert not store.children_by_ids([f"{fh_gone}:c0"])
    print("  ok dir_switch_diff/apply：改名目录全量 remap，消失清索引，新增待摄入")


# ---------- 第二期 ----------

def test_dir_move_batch(fx: Fixture):
    fh_a = fx.add_indexed("A/a.md", b"aaa")
    fh_b = fx.add_indexed("A/b.md", b"bbb-old")
    fh_c = fx.add_indexed("C/c.md", b"ccc")
    (fx.kdir / "A").rename(fx.kdir / "B")           # 目录改名（watchdog 只报目录事件）
    (fx.kdir / "B" / "b.md").write_bytes(b"bbb-new")  # 移动中改了内容
    watch_desktop._do_dir_move(str(fx.kdir / "A"), str(fx.kdir / "B"))
    # 同内容：批量改路径零重摄入
    assert store.path_by_hash(fh_a) == str((fx.kdir / "B" / "a.md").resolve())
    # 移动中改内容：清旧索引（补扫摄入需 emb client，本测试不验）
    assert store.path_by_hash(fh_b) is None
    # 目录外文件不动
    assert store.path_by_hash(fh_c) == str((fx.kdir / "C" / "c.md").resolve())
    print("  ok 目录级移动：同内容批量 remap，改内容清旧，目录外不动")


def test_dir_delete(fx: Fixture):
    fh_a = fx.add_indexed("D/a.md", b"da")
    fh_b = fx.add_indexed("D/sub/b.md", b"db")
    fh_c = fx.add_indexed("E/c.md", b"ec")
    watch_desktop._do_dir_delete(str(fx.kdir / "D"))
    assert store.path_by_hash(fh_a) is None
    assert store.path_by_hash(fh_b) is None  # 子目录内同样级联
    assert store.path_by_hash(fh_c) is not None
    print("  ok 目录级删除：含子目录级联清索引")


def test_reconcile_hash_first(fx: Fixture):
    fh_ren = fx.add_indexed("旧名.md", b"ren")
    fh_mov = fx.add_indexed("sub/移动.md", b"mov")
    fh_del = fx.add_indexed("删掉.md", b"del")
    old_del_path = store.path_by_hash(fh_del)
    # 停机期变更：改名、跨目录移动、删除、新增
    (fx.kdir / "旧名.md").rename(fx.kdir / "新名.md")
    (fx.kdir / "other").mkdir()
    (fx.kdir / "sub" / "移动.md").rename(fx.kdir / "other" / "移动.md")
    (fx.kdir / "删掉.md").unlink()
    (fx.kdir / "全新.md").write_bytes(b"new-file")

    watch_desktop._reconcile(fx.kdir)
    # 改名/移动：停机期也零重摄入 remap
    assert store.path_by_hash(fh_ren) == str((fx.kdir / "新名.md").resolve())
    assert store.children_by_ids([f"{fh_ren}:c0"])[0]["source"] == "新名.md"
    assert store.path_by_hash(fh_mov) == str((fx.kdir / "other" / "移动.md").resolve())
    # 删除/新增：入队由 worker 处理
    items = []
    while True:
        try:
            items.append(watch_desktop._q.get_nowait())
        except queue.Empty:
            break
    assert ("delete", old_del_path) in items, items
    assert any(i[0] == "ingest" and i[1].endswith("全新.md") for i in items), items
    print("  ok hash-first 启动校对：停机期改名/移动 remap，删/增入队")


def test_open_relocate(fx: Fixture):
    fh = fx.add_indexed("定位我.md", b"loc")
    (fx.kdir / "moved").mkdir()
    (fx.kdir / "定位我.md").rename(fx.kdir / "moved" / "定位我.md")  # watcher 关闭期被移动
    app_mod._state["cfg"] = {"knowledge_dir": str(fx.kdir)}
    found = app_mod._relocate(fh)
    assert found == str((fx.kdir / "moved" / "定位我.md").resolve()), found
    assert store.path_by_hash(fh) == found  # 映射已更新（下次打开直接命中）
    # 索引里没有的 hash：返回 None 不误伤
    assert app_mod._relocate("deadbeef") is None
    print("  ok 打开自愈：同名候选 + hash 校验重定位")


def test_ingest_retry(fx: Fixture):
    p = fx.kdir / "占用中.md"
    p.write_bytes(b"lock")
    watch_desktop._client_and_fp = lambda: (object(), "fp")
    with mock.patch.object(pipeline_desktop, "ingest_file",
                           return_value={"source": p.name, "status": "skipped_error", "chunks": 0}):
        delays = []

        class FakeTimer:
            def __init__(self, delay, fn):
                delays.append(delay)
                self.daemon = True

            def start(self):
                pass

        with mock.patch.object(threading, "Timer", FakeTimer):
            watch_desktop._do_ingest(str(p))      # attempt 0 → 排 2s 重试
            watch_desktop._do_ingest(str(p), 3)   # 已重试 3 次 → 不再排程
    assert delays == [2], delays
    print("  ok 摄入失败指数退避重试（3 次封顶）")


def main():
    calls: list = []
    orig_ingest, orig_delete = watch_desktop._do_ingest, watch_desktop._do_delete
    # 第一期用例：_do_move 退化路径不真摄入/真删库（只验证分流口径）；remap 走真实存储
    watch_desktop._do_ingest = lambda src, _attempt=0: calls.append(("ingest", src))
    watch_desktop._do_delete = lambda src: calls.append(("delete", src))
    # is_ingested 依赖向量表（本测试不建），移动/remap 场景恒为已摄入
    # （批量预载版谓词是 watcher 目录级循环的接缝，与单文件版一并打桩）
    pipeline_desktop.is_ingested = lambda fh: True
    pipeline_desktop.ingested_checker = lambda: (lambda fh: True)

    # 每个用例独立临时库，防索引行跨用例污染（diff 断言依赖精确计数）
    with tempfile.TemporaryDirectory() as tmp:
        test_update_path(Fixture(Path(tmp)))
    with tempfile.TemporaryDirectory() as tmp:
        test_rename_file_stats(Fixture(Path(tmp)))
    with tempfile.TemporaryDirectory() as tmp:
        test_move_same_content_remaps(Fixture(Path(tmp)), calls)
    calls.clear()
    with tempfile.TemporaryDirectory() as tmp:
        test_move_changed_content_fallback(Fixture(Path(tmp)), calls)
    with tempfile.TemporaryDirectory() as tmp:
        test_dir_switch_diff_and_apply(Fixture(Path(tmp)))

    # 第二期用例：恢复真实删除/摄入（摄入在无 emb client 时自然跳过，重试用例自行打桩）
    watch_desktop._do_ingest, watch_desktop._do_delete = orig_ingest, orig_delete
    with tempfile.TemporaryDirectory() as tmp:
        test_dir_move_batch(Fixture(Path(tmp)))
    with tempfile.TemporaryDirectory() as tmp:
        test_dir_delete(Fixture(Path(tmp)))
    with tempfile.TemporaryDirectory() as tmp:
        test_reconcile_hash_first(Fixture(Path(tmp)))
    with tempfile.TemporaryDirectory() as tmp:
        test_open_relocate(Fixture(Path(tmp)))
    with tempfile.TemporaryDirectory() as tmp:
        test_ingest_retry(Fixture(Path(tmp)))
    print("全部通过：外部目录变更健壮性（第一期 + 第二期）")


if __name__ == "__main__":
    main()

"""FingertipR 桌面版知识目录 watcher：watchdog 监听用户配置的文件夹，增删改 → 增量同步索引。

防抖、临时文件过滤、单 worker 串行、hash-first 启动校对；绑定桌面版管线（pipeline_desktop / store_vec）。
统一原则：内容 hash 是文件身份，路径只是属性——文件级/目录级移动改名都走 remap 零重摄入；
写入锁/半成品（Office 保存瞬间）摄入失败指数退避重试 3 次。

目录热切换：knowledge_dir 在设置页可改——watch()/stop() 由 app 层在配置变更时调用，
观察者随之切换新目录并对新目录跑一次启动校对。
注意：KNOWLEDGE_DIR 必须运行时从 settings 读（config 热更新后才生效），不能 from-import 早绑定。
"""
import os
import queue
import threading
import time
from pathlib import Path

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from config import settings
from ingest import store

from desktop.backend import desk_settings, emb_breaker, expiry, pipeline_desktop, store_vec

_observer: Observer | None = None
_handler: "_Handler | None" = None  # stop() 取消 pending 防抖定时器用
_worker_started = False
_q: queue.Queue = queue.Queue()


def _ok(path: str) -> bool:
    """支持格式且非临时/隐藏文件。口径统一委托 pipeline_desktop.is_ingestible（两处实现合并，防漂移）。"""
    return pipeline_desktop.is_ingestible(Path(path))


def _client_and_fp():
    from desktop.backend import app as app_mod  # 延迟导入避免环
    cfg = app_mod._state.get("cfg") or {}
    return app_mod._state.get("emb_client"), desk_settings.emb_fingerprint(cfg.get("emb"))


def _do_ingest(src: str, _attempt: int = 0):
    p = Path(src)
    if not (p.exists() and _ok(src)):
        return
    client, fp = _client_and_fp()
    if client is None:
        return  # 向量 API 未配置：跳过（配置后由 rescan 补齐）
    if emb_breaker.breaker.is_open():
        return  # 向量服务熔断期：静默跳过（不记错误不重试），恢复后启动校对统一补齐
    r = pipeline_desktop.ingest_file(p, client, fp)
    print(f"[watcher] {r['status']}: {r['source']} chunks={r['chunks']}", flush=True)
    # 写入锁/半成品（Word 保存瞬间文件被占用）等可恢复摄入失败：指数退避重试 3 次（P2 加固）。
    # 仍失败则错误记录留在 ingest_errors，启动校对每轮会再试。
    # 确定性不摄入（skipped_unsupported/corrupt/oversized/permanent/known）状态不匹配
    # skipped_error，天然不进重试链（2026-10-16 起永久错误不再每次事件全价重试）
    if r["status"] == "skipped_error" and _attempt < 3:
        delay = (2, 10, 60)[_attempt]
        print(f"[watcher] {p.name} 摄入失败，{delay}s 后重试（第 {_attempt + 1}/3 次）", flush=True)
        t = threading.Timer(delay, lambda: _q.put(("retry", src, _attempt + 1)))
        t.daemon = True
        t.start()


def _do_delete(src: str):
    fh = store.hash_by_path(str(Path(src).resolve()))
    if fh:
        n = pipeline_desktop.delete_by_hash(fh)
        print(f"[watcher] deleted: {Path(src).name} 移除 {n} chunks", flush=True)
    # 摄入失败的文件不在 files 表（无 hash 映射），按文件名兜底清错误清单
    store_vec.delete_errors_by_source(Path(src).name)
    # 跳过登记只在文件真的从磁盘消失时才清——策略性清索引（如超大/截断流程触发的
    # 删除队列）文件还在盘上，登记必须保留（0.3.2 实踩：登记被同轮 reconcile 的
    # delete 事件误删，「未摄入文件」清单为空、差值无解释）
    if not Path(src).exists():
        store_vec.unskip_path(str(Path(src).resolve()))


def _do_move(src: str, dest: str):
    """移动/改名原子化（P0-b）：内容 hash 一致且已摄入 → 原地改路径，零重摄入（秒级）；
    hash 不一致（移动同时改了内容）或未摄入 → 退化为删旧摄新。"""
    dest_p = Path(dest)
    fh = store.hash_by_path(str(Path(src).resolve()))
    if fh and _ok(dest) and dest_p.exists():
        try:
            same = pipeline_desktop.file_hash_of(dest_p) == fh
        except OSError:
            same = False
        if same and pipeline_desktop.is_ingested(fh):
            pipeline_desktop.remap_path(fh, dest_p)
            print(f"[watcher] moved: {Path(src).name} → {dest_p.name}（改路径，免重摄入）", flush=True)
            return
    _do_delete(src)
    _do_ingest(dest)  # _do_ingest 内部自带 exists/_ok 检查（移出监控目录/改成不支持格式则只删）


def _under(path: Path, parent: Path) -> Path | None:
    """path 在 parent 下则返回相对路径（Windows 大小写不敏感），否则 None。"""
    ps, gs = os.path.normcase(str(path)), os.path.normcase(str(parent))
    if ps == gs:
        return Path()
    prefix = gs + os.sep
    if ps.startswith(prefix):
        return Path(str(path)[len(prefix):])
    return None


def _do_dir_scan(d: str):
    """目录级事件后的子树补扫：批量移入/拷入的文件逐个校对，未摄入的摄入
    （已摄入的同 hash 文件跳过——files 表路径以索引为准，副本场景是已知限制）。"""
    # 逐文件 is_ingested 每次新开 2 连接（8.8ms/次），循环前一次预载（2026-10-18 P2-3）
    is_ingested = pipeline_desktop.ingested_checker()
    for f in pipeline_desktop.iter_knowledge_files(Path(d)):
        try:
            st = f.stat()
        except OSError:
            continue
        rp = str(f.resolve())
        # 与 reconcile 同口径的预过滤：跳过名单命中 / 超大 → 不读盘算 hash
        if store_vec.is_skipped_current(rp, st.st_mtime, st.st_size):
            continue
        if pipeline_desktop.oversized(f, st.st_size):
            _do_ingest(str(f))  # 走 ingest_file 登记跳过名单（超大判定在 hash 之前，不读盘）
            continue
        try:
            if not is_ingested(pipeline_desktop.file_hash_of(f)):
                _do_ingest(str(f))
        except OSError:
            continue


def _do_dir_move(src: str, dest: str):
    """目录级移动/改名（P1-a）：watchdog 只报目录事件、文件不逐个上报，逐索引行相对路径映射。
    同内容 → remap 零重摄入；移动中消失/内容变化的 → 清旧索引，由新位置子树补扫统一摄入。"""
    src_p, dest_p = Path(src).resolve(), Path(dest).resolve()
    n_remap = 0
    # 逐文件 is_ingested 每次新开 2 连接，循环前一次预载（2026-10-18 P2-3）
    is_ingested = pipeline_desktop.ingested_checker()
    for row in store.all_files():
        rel = _under(Path(row["path"]), src_p)
        if rel is None:
            continue
        cand = dest_p / rel
        fh = row["file_hash"]
        if cand.exists() and is_ingested(fh):
            try:
                same = pipeline_desktop.file_hash_of(cand) == fh
            except OSError:
                same = False
            if same:
                pipeline_desktop.remap_path(fh, cand)
                n_remap += 1
                continue
        _do_delete(row["path"])
    print(f"[watcher] dir moved: {src_p.name} → {dest_p.name}（改路径 {n_remap} 个，免重摄入）",
          flush=True)
    if dest_p.is_dir():
        _do_dir_scan(str(dest_p))


def _do_dir_delete(src: str):
    """目录级删除：级联清掉其下所有索引行（移出监控目录同此路径）。"""
    src_p = Path(src).resolve()
    for row in store.all_files():
        if _under(Path(row["path"]), src_p) is not None:
            _do_delete(row["path"])


def _worker(q: queue.Queue):
    while True:
        item = q.get()
        kind, src = item[0], item[1]
        try:
            if kind == "move":
                _do_move(src, item[2])
            elif kind == "dirmove":
                _do_dir_move(src, item[2])
            elif kind == "dirscan":
                _do_dir_scan(src)
            elif kind == "dirdel":
                _do_dir_delete(src)
            elif kind == "retry":
                _do_ingest(src, item[2])
            elif kind == "ingest":
                _do_ingest(src)
            else:
                _do_delete(src)
        except Exception as e:
            print(f"[watcher] ERROR {kind} {Path(src).name}: {e}", flush=True)
        q.task_done()


def _reconcile(kdir: Path):
    """启动校对（hash-first）：补齐 watcher 停机期间的变更，与运行期同一套 remap 语义——
    内容 hash 命中的改名/移动/重组原地改路径（零重摄入）；未见过的摄入；消失的清索引。

    快路径（2026-10-16 大规模批次，2800 文件实踩全量读盘太重）：
    - stats/skipped 两表循环前一次性批量预载成 dict，循环内零 DB 连接
      （逐行查询是每文件 ~1.5ms 连接开关，2800 文件每次启动白烧数秒）；
    - file_stats 里 mtime+size 未变（判定收口 store_vec.stat_unchanged）的文件信任已存
      hash，不读盘——未变更文件从「全量读几十 GB」降为纯 stat；
    - 跳过名单（超大/不支持/损坏/permanent）命中且未变更的不重评估、不读盘；
    - 超大判定在 hash 之前，巨型文件永远不读盘。"""
    disk: dict[str, tuple[Path, os.stat_result]] = {}
    stats = store_vec.all_stats_by_path()  # 批量预载（path → hash/mtime/size）
    skipped = {r["path"]: r for r in store_vec.skipped_rows()}  # 批量预载（path → 登记行）
    for f in pipeline_desktop.iter_knowledge_files(kdir):
        try:
            st = f.stat()  # 扫描瞬间被移走/占用：跳过，watcher 事件兜底
        except OSError:
            continue
        rp = str(f.resolve())
        sk = skipped.get(rp)
        if (sk and sk["epoch"] >= store_vec.SKIP_EPOCH
                and store_vec.stat_unchanged(sk["mtime"], sk["size"], st.st_mtime, st.st_size)):
            continue
        if pipeline_desktop.oversized(f, st.st_size):
            prev = stats.get(rp)
            if prev and store_vec.stat_unchanged(prev["mtime"], prev["size"],
                                                 st.st_mtime, st.st_size):
                # grandfather：已索引且内容未变的文件不受策略追溯，照常进 disk 映射（策略只拦新摄入）
                disk.setdefault(prev["file_hash"], (f, st))
            elif prev and prev["mtime"] is None:
                # 历史补录行 mtime NULL 无 stat 可判：读一次 hash 定论（一次性，下轮起走 stat 快路径）
                try:
                    fh = pipeline_desktop.file_hash_of(f)
                except OSError:
                    continue
                if fh == prev["file_hash"]:
                    disk.setdefault(fh, (f, st))
                    store_vec.touch_file_stats(fh, st.st_mtime, st.st_size)
                else:
                    pipeline_desktop.delete_by_hash(prev["file_hash"])
                    pipeline_desktop.register_oversized(f, st)
            elif prev:
                # stat 已变：旧 hash 是变更前内容的身份，不能当磁盘当前内容的身份——
                # 否则索引永远停留在已不存在的内容上且每轮启动重复同一误判、永无纠正
                # （2026-10-16 审查 P1-①）。清旧索引 + 登记 oversized
                pipeline_desktop.delete_by_hash(prev["file_hash"])
                pipeline_desktop.register_oversized(f, st)
            else:
                pipeline_desktop.register_oversized(f, st)
            continue
        prev = stats.get(rp)
        if prev and store_vec.stat_unchanged(prev["mtime"], prev["size"],
                                             st.st_mtime, st.st_size):
            disk.setdefault(prev["file_hash"], (f, st))  # 未变更：信任已存 hash，不读盘
            continue
        try:
            disk.setdefault(pipeline_desktop.file_hash_of(f), (f, st))
        except OSError:
            continue
    # 跳过名单清尸：知识目录内已消失/已变化的登记删掉（变化文件本轮已走正常评估链）
    # kdir.resolve()：macOS 上 /var → /private/var 符号链接，登记路径均为 resolved，
    # 不 resolve 前缀永不匹配
    store_vec.prune_skipped(str(kdir.resolve()))
    backfill: list[tuple[str, float, int]] = []  # mtime 漂移写回（循环后一次批量提交）
    # 逐文件 is_ingested 每次新开 2 连接（470 文件 ~4s 纯开销/轮），循环前一次预载（P2-3）
    is_ingested = pipeline_desktop.ingested_checker()
    for row in store.all_files():
        ent = disk.pop(row["file_hash"], None)
        if ent is None:
            _q.put(("delete", row["path"]))
            continue
        hit, hit_st = ent
        if not is_ingested(row["file_hash"]):
            _q.put(("ingest", str(hit)))  # 有元数据无向量（上次中断残留）：重摄入补齐
        elif hit.resolve() != Path(row["path"]):
            pipeline_desktop.remap_path(row["file_hash"], hit)
            print(f"[reconcile] 改路径: {row['source']} → {hit}", flush=True)
        else:
            # hash 是读盘算出来的（快路径未命中）而内容未变：把最新 mtime/size 写回统计行，
            # 下次启动免读盘。NULL 补录与 mtime 漂移（云盘重同步改时间戳不改内容）同一判定
            prev2 = stats.get(row["path"])
            if prev2 and not store_vec.stat_unchanged(prev2["mtime"], prev2["size"],
                                                      hit_st.st_mtime, hit_st.st_size):
                backfill.append((row["file_hash"], hit_st.st_mtime, hit_st.st_size))
    store_vec.touch_file_stats_many(backfill)
    if pipeline_desktop.progress()["running"]:
        # 全量扫描进行中：扫描循环覆盖全部新文件，不重复入队（首轮索引曾双倍排队等锁，
        # 同文件 [ingested]+[skipped_exists] 同耗时成对出现）
        return
    for f, _st in disk.values():
        _q.put(("ingest", str(f)))


def request_reconcile():
    """外部事件（向量服务熔断恢复等）后补齐：对当前监控目录重跑一次启动校对（幂等）。
    扫描循环熔断期是暂停而非跳过（自带续跑），本函数主要补 watcher 事件的静默跳过。"""
    if _observer is None:
        return
    kdir = settings.KNOWLEDGE_DIR
    if kdir and Path(kdir).is_dir():
        print("[reconcile] 熔断恢复，重新校对补齐", flush=True)
        _reconcile(Path(kdir))


class _Handler(FileSystemEventHandler):
    def __init__(self, q: queue.Queue):
        self._timers: dict[str, threading.Timer] = {}
        self._q = q

    def _debounce(self, key: str, fn):
        old = self._timers.pop(key, None)
        if old:
            old.cancel()
        # 运行时读：设置页改防抖周期后新事件立即生效，observer 无需重启
        t = threading.Timer(settings.WATCH_DEBOUNCE_S, fn)
        t.daemon = True
        self._timers[key] = t
        t.start()

    def cancel_pending(self):
        for t in self._timers.values():
            t.cancel()
        self._timers.clear()

    def _enqueue_ingest(self, src: str):
        self._timers.pop(f"ing:{src}", None)
        self._q.put(("ingest", src))

    def _enqueue_dirscan(self, src: str):
        self._timers.pop(f"dscan:{src}", None)
        self._q.put(("dirscan", src))

    def on_created(self, e):
        if e.is_directory:
            # 目录拷入/移入（Windows 同卷移入不逐个报文件事件）：子树补扫兜底
            self._debounce(f"dscan:{e.src_path}", lambda: self._enqueue_dirscan(e.src_path))
        elif _ok(e.src_path):
            self._debounce(f"ing:{e.src_path}", lambda: self._enqueue_ingest(e.src_path))

    def on_modified(self, e):
        if not e.is_directory and _ok(e.src_path):
            self._debounce(f"ing:{e.src_path}", lambda: self._enqueue_ingest(e.src_path))

    def on_deleted(self, e):
        self._q.put(("dirdel", e.src_path) if e.is_directory else ("delete", e.src_path))

    def on_moved(self, e):
        # 原子 move 事件（同内容只改路径）：文件级见 _do_move，目录级批量映射见 _do_dir_move
        self._q.put(("dirmove", e.src_path, e.dest_path) if e.is_directory
                    else ("move", e.src_path, e.dest_path))


def watch(kdir: Path, run_expiry: bool = True):
    """启动/切换监控目录（幂等：同目录重复调用无副作用）。
    run_expiry=False：调用方已做过过期清理（app.configure 启动路径同步执行过），避免重复扫描。"""
    global _observer, _handler, _worker_started
    # 目录一致性校验：root 恢复探测线程比对 cfg 后到本函数执行之间，用户可能已在设置页
    # 确认切到别的目录（check-then-act 竞态）——继续对本 kdir 跑 expiry sweep 会误删真实
    # 文件（send2trash），_reconcile 会把新目录索引误判「磁盘无」级联清掉。settings
    # 由 apply 热补丁，是最新事实（2026-09-28 对抗审查）。
    if os.path.normcase(str(kdir)) != os.path.normcase(str(settings.KNOWLEDGE_DIR)):
        print(f"[watcher] 放弃启动：{kdir} 已非当前知识目录（竞态防护）", flush=True)
        return
    if not _worker_started:
        threading.Thread(target=_worker, args=(_q,), daemon=True).start()
        _worker_started = True
    if _observer is not None:
        _observer.stop()
        _observer.join(timeout=5)
    kdir.mkdir(parents=True, exist_ok=True)
    if run_expiry:
        # 目录热切换/关→开：与启动同一口径，先清过期再校对（校对按「索引有、磁盘无」级联清索引）
        expiry.sweep_from_cfg(kdir)
    _reconcile(kdir)
    _handler = _Handler(_q)
    _observer = Observer()
    _observer.schedule(_handler, str(kdir), recursive=True)
    _observer.daemon = True
    _observer.start()
    print(f"[watcher] 监控 {kdir} (防抖 {settings.WATCH_DEBOUNCE_S}s)", flush=True)


def stop():
    """停止监控（设置页关闭开关）。worker 线程保留（queue 阻塞零开销），重开直接复用。
    残留竞态：stop 瞬间已入队事件仍会被消费——摄入幂等，无害。"""
    global _observer
    if _handler is not None:
        _handler.cancel_pending()
    if _observer is not None:
        _observer.stop()
        _observer.join(timeout=5)
        _observer = None
        print("[watcher] 监控已停止", flush=True)


def current_dir() -> Path | None:
    return settings.KNOWLEDGE_DIR if _observer is not None else None

"""FingertipR 桌面版向量存储：sqlite-vec（与 ingest/store.py 共用同一个 index.db）。

设计：元数据/父块/关键词路复用 ingest/store.py（parents/children/files 表原样），
本模块管向量与展示资产：vec_chunks 虚拟表（chunk_id + embedding）+ chunk_meta 普通表
（modality/thumb_path/page_img_path——本机版在 Qdrant payload 里的字段）。
维度在首次建表时固定（与 embedding 模型指纹绑定）；指纹变更由 app 层提示重建索引
（drop 本表即可，元数据表保留）。

检索走 vec0 KNN 快速路径（embedding MATCH + modality partition key，C 层精确暴力余弦，
非 ANN 近似——与全表 SQL 同一度量、召回等价）。0.4.0 前的旧表无 modality 列，
启动时由 migrate_partition_key() 一次性迁移（2026-10-18 排查 P0-1：旧 SQL 全表物化
+ 临时 B 树排序，25k×768 维单次 13.7s，KNN 路径 ~60ms）。
"""
import json
import sqlite3
import struct
from contextlib import closing

import sqlite_vec

from config.settings import CHUNKS_DB


def _connect(dim: int | None = None) -> sqlite3.Connection:
    db = sqlite3.connect(CHUNKS_DB, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")      # 摄入/检索并发读写防 database is locked
    db.execute("PRAGMA busy_timeout=10000")
    db.enable_load_extension(True)
    sqlite_vec.load(db)
    if dim:
        db.execute(
            # 注意必须用 CREATE VIRTUAL TABLE：CREATE TABLE...USING 简写在部分 SQLite 构建上报语法错误
            # distance_metric=cosine：MATCH 返回的距离与 vec_distance_cosine 完全一致
            # （缺省 L2，归一化向量下序等价但分数尺度不同，2026-10-19 实测踩出）
            f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0("
            f"chunk_id TEXT PRIMARY KEY, embedding float[{dim}] distance_metric=cosine,"
            f" modality TEXT partition key)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS vec_meta(k TEXT PRIMARY KEY, v TEXT)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS chunk_meta("
            "chunk_id TEXT PRIMARY KEY, modality TEXT NOT NULL, parent_id TEXT,"
            "thumb_path TEXT, page_img_path TEXT)"
        )
        db.execute("INSERT OR IGNORE INTO vec_meta(k, v) VALUES ('dim', ?)", (str(dim),))
        db.commit()
    return db


def set_fingerprint(fp: str):
    """向量模型指纹持久化（重启后仍能检测模型变更）。"""
    with closing(_connect()) as db:
        db.execute("CREATE TABLE IF NOT EXISTS vec_meta(k TEXT PRIMARY KEY, v TEXT)")
        db.execute("INSERT OR REPLACE INTO vec_meta(k, v) VALUES ('fingerprint', ?)", (fp,))
        db.commit()


def stored_fingerprint() -> str | None:
    if not CHUNKS_DB.exists():
        return None
    with closing(_connect()) as db:
        row = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='vec_meta'"
        ).fetchone()
        if not row:
            return None
        r = db.execute("SELECT v FROM vec_meta WHERE k='fingerprint'").fetchone()
        return r[0] if r else None


def current_dim() -> int | None:
    """已建向量表的维度（未建=None）。embedding 配置变更检测用。"""
    if not CHUNKS_DB.exists():
        return None
    with closing(_connect()) as db:
        row = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='vec_chunks'"
        ).fetchone()
        if not row:
            return None
        return int(db.execute("SELECT v FROM vec_meta WHERE k='dim'").fetchone()[0])


def _pack(vec: list[float]) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def upsert_batch(items: list[tuple[str, str, str | None, str | None, str | None, list[float]]]):
    """items: [(chunk_id, modality, parent_id, thumb_path, page_img_path, vector)]。"""
    if not items:
        return
    with closing(_connect(len(items[0][5]))) as db:
        # vec0 TEXT PRIMARY KEY 实测不支持 OR REPLACE 冲突合并（冲突即报 UNIQUE 错误，
        # 0.1.9 四种声明组合全验过）——靠调用方「先删后建」保证无冲突，本语句保持现状
        if _has_partition_schema(db):
            db.executemany("INSERT OR REPLACE INTO vec_chunks(chunk_id, embedding, modality) VALUES (?, ?, ?)",
                           [(cid, _pack(v), m) for cid, m, _, _, _, v in items])
        else:  # 迁移未跑/失败的旧格式兜底
            db.executemany("INSERT OR REPLACE INTO vec_chunks(chunk_id, embedding) VALUES (?, ?)",
                           [(cid, _pack(v)) for cid, _, _, _, _, v in items])
        db.executemany(
            "INSERT OR REPLACE INTO chunk_meta(chunk_id, modality, parent_id, thumb_path, page_img_path)"
            " VALUES (?, ?, ?, ?, ?)",
            [(cid, m, pid, t, p) for cid, m, pid, t, p, _ in items])
        db.commit()


def _tables_exist(db: sqlite3.Connection) -> bool:
    row = db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='vec_chunks'"
    ).fetchone()
    return row is not None


def delete_by_chunk_ids(chunk_ids: list[str]):
    if not chunk_ids:
        return
    with closing(_connect()) as db:
        if not _tables_exist(db):
            return  # 重建索引已清表（drop_vectors 后强制重摄入会走到这里）
        db.executemany("DELETE FROM vec_chunks WHERE chunk_id=?", [(c,) for c in chunk_ids])
        db.executemany("DELETE FROM chunk_meta WHERE chunk_id=?", [(c,) for c in chunk_ids])
        db.commit()


def ids_by_hash(file_hash: str) -> list[str]:
    with closing(_connect()) as db:
        rows = db.execute("SELECT chunk_id FROM children WHERE file_hash=?", (file_hash,)).fetchall()
    return [r[0] for r in rows]


def delete_orphan_vectors() -> int:
    """清理孤儿向量（chunk_meta/vec_chunks 有、children 无的 chunk_id），返回清理条数。
    delete_by_hash 跨两个连接（vec 先删、三表后删）非原子，进程中断会留孤儿——孤儿在
    search 的 JOIN 中仍命中、占 top_k 名额，组装层因 children 无行静默丢弃，有效召回缩水，
    且 files_missing_vectors 方向相反发现不了（2026-09-28 对抗审查）。启动时跑一次。"""
    if not CHUNKS_DB.exists():
        return 0
    with closing(_connect()) as db:
        if not _tables_exist(db):
            return 0
        orphans = [r[0] for r in db.execute(
            "SELECT m.chunk_id FROM chunk_meta m "
            "LEFT JOIN children c ON c.chunk_id = m.chunk_id WHERE c.chunk_id IS NULL"
        ).fetchall()]
        if orphans:
            db.executemany("DELETE FROM vec_chunks WHERE chunk_id=?", [(c,) for c in orphans])
            db.executemany("DELETE FROM chunk_meta WHERE chunk_id=?", [(c,) for c in orphans])
            db.commit()
    return len(orphans)


_partition_schema: bool | None = None  # vec_chunks 是否为新格式（含 modality partition key），进程级缓存


def _has_partition_schema(db: sqlite3.Connection) -> bool:
    """新旧表格式探测（迁移未跑/失败时检索降级旧 SQL，不炸）。结果进程级缓存——
    迁移只在启动 configure 执行，检索路径不会再变。"""
    global _partition_schema
    if _partition_schema is None:
        if not _tables_exist(db):
            return False  # 重建索引中间态：不缓存，下次再探
        cols = [r[1] for r in db.execute("PRAGMA table_info(vec_chunks)")]
        _partition_schema = "modality" in cols
    return _partition_schema


def search(vec: list[float], modality: str, limit: int) -> list[tuple[str, float]]:
    """按模态过滤的余弦检索。返回 [(chunk_id, score)] 降序。重建索引期间（表已删）返回空。"""
    with closing(_connect()) as db:
        try:
            if _has_partition_schema(db):
                # vec0 KNN 快速路径：C 层精确暴力扫描本模态分区取 top-k（partition key
                # 约束下 k 按分区计，实测 25k×768 维 ~60ms；与旧全表 SQL 同一
                # vec_distance_cosine 度量，分数序列逐位一致，仅同分 tie 顺序可能不同）
                rows = db.execute(
                    "SELECT chunk_id, distance FROM vec_chunks "
                    "WHERE embedding MATCH ? AND k = ? AND modality = ?",
                    (_pack(vec), limit, modality),
                ).fetchall()
                rows.sort(key=lambda r: (r[1], r[0]))  # distance 升序，同分按 chunk_id 定序
                return [(r[0], 1.0 - float(r[1])) for r in rows[:limit]]
            rows = db.execute(
                """
                SELECT v.chunk_id, 1 - vec_distance_cosine(v.embedding, ?) AS score
                FROM vec_chunks v JOIN chunk_meta m ON m.chunk_id = v.chunk_id
                WHERE m.modality = ?
                ORDER BY score DESC LIMIT ?
                """,
                (_pack(vec), modality, limit),
            ).fetchall()
        except sqlite3.OperationalError as e:
            # reindex 的 drop_vectors 与在途检索竞态：表在两语句间被删（_tables_exist 预检
            # 与 SELECT 非原子，预检挡不住）。reindex 中间态语义本就是空结果，返回 [] 不 500
            if "no such table" not in str(e):
                # 其余 OperationalError 几乎都是维度错配（服务端模型被换/未加载，查询向量
                # 维度 ≠ 表维度）——静默返空会让用户只看到关键词命中却毫无线索
                # （2026-10-11 实踩），打日志留痕，界面层由 status.emb_dim_mismatch 浮出
                print(f"[search] 向量检索失败返回空（疑似维度错配）: {e}", flush=True)
            return []
    return [(r[0], float(r[1])) for r in rows]


def get_meta(chunk_ids: list[str]) -> dict[str, dict]:
    """chunk_id → {modality, parent_id, thumb_path, page_img_path}（检索结果组装用）。"""
    if not chunk_ids:
        return {}
    with closing(_connect()) as db:
        if not _tables_exist(db):
            return {}
        marks = ",".join("?" * len(chunk_ids))
        rows = db.execute(
            "SELECT chunk_id, modality, parent_id, thumb_path, page_img_path "
            f"FROM chunk_meta WHERE chunk_id IN ({marks})",
            chunk_ids,
        ).fetchall()
    return {r[0]: {"modality": r[1], "parent_id": r[2], "thumb_path": r[3],
                   "page_img_path": r[4]} for r in rows}


def count() -> int:
    if not CHUNKS_DB.exists():
        return 0
    with closing(_connect()) as db:
        row = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='vec_chunks'"
        ).fetchone()
        if not row:
            return 0
        return db.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0]


def drop_vectors():
    """重建索引：清向量/展示资产/指纹与维度记录，元数据（parents/children/files）由管线逐文件重建。"""
    if not CHUNKS_DB.exists():
        return
    global _partition_schema
    _partition_schema = None  # 表已删，重建后按新格式重探（防缓存陈旧写错列）
    with closing(_connect()) as db:
        db.execute("DROP TABLE IF EXISTS vec_chunks")
        db.execute("DROP TABLE IF EXISTS chunk_meta")
        db.execute("DROP TABLE IF EXISTS vec_meta")
        db.commit()


def migrate_partition_key() -> bool:
    """0.4.0 一次性迁移：vec_chunks 重建为 modality partition key + cosine 度量格式，
    检索走 vec0 KNN 快速路径（2026-10-18 排查 P0-1：旧 SQL 25k×768 维全表扫 13.7s，
    KNN ~60ms）。返回是否执行了迁移。幂等：已是新格式跳过。

    实现要点（全部在真实库备份副本上实测，2026-10-19）：
    - 向量从影子表 vec_chunks_rowids + vec_chunks_vector_chunks00 按 chunk_offset
      substr 直取，比经 vec0 虚拟表读快 ~10 倍（25k 向量 12.7s vs 135s）；影子表布局
      绑定 sqlite-vec 版本，CREATE_VERSION ≠ v0.1.9 时回退 INSERT...SELECT 慢路径；
    - vec0 ALTER RENAME 不同步影子表（改完查询即报 no such table: xxx_chunks），
      必须手工同步改名影子表；vec_chunks_info 只存版本号不存表名，改名安全；
    - 拷贝+改名在同一事务（崩溃整体回滚）；CREATE 临时表在事务外 autocommit，
      唯一可残留的崩溃形态是 vec_chunks_new 半成品，下轮启动清掉重跑；
    - 迁移结果与旧表逐字节等价（抽样 vec_distance_cosine=0 验证 + 计数校验）。
    失败回滚保旧表：检索自动降级旧 SQL（_has_partition_schema 探测），不影响使用。
    """
    if not CHUNKS_DB.exists():
        return False
    global _partition_schema
    with closing(_connect()) as db:
        names = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'vec_chunks%'").fetchall()}
        if "vec_chunks" in names:
            cols = [r[1] for r in db.execute("PRAGMA table_info(vec_chunks)")]
            if "modality" in cols:
                return False  # 已是新格式
        if "vec_chunks_new" in names:
            db.execute("DROP TABLE vec_chunks_new")  # 上轮拷贝阶段崩溃的残留，清掉重来
            db.commit()
        if "vec_chunks" not in names:
            return False  # 空库：首次建表即新格式，无需迁移

        has_meta = db.execute(
            "SELECT name FROM sqlite_master WHERE name='vec_meta'").fetchone() is not None
        row = db.execute("SELECT v FROM vec_meta WHERE k='dim'").fetchone() if has_meta else None
        dim = int(row[0]) if row else None
        if dim is None:
            r = db.execute("SELECT LENGTH(embedding)/4 FROM vec_chunks LIMIT 1").fetchone()
            if not r:  # 空表且无维度记录：直接删，由 _connect(dim) 按新格式重建
                db.execute("DROP TABLE vec_chunks")
                db.commit()
                _partition_schema = None
                return True
            dim = int(r[0])

        ddl = (f"CREATE VIRTUAL TABLE vec_chunks_new USING vec0(chunk_id TEXT PRIMARY KEY,"
               f" embedding float[{dim}] distance_metric=cosine, modality TEXT partition key)")
        ver = db.execute(
            "SELECT value FROM vec_chunks_info WHERE key='CREATE_VERSION'").fetchone() \
            if "vec_chunks_info" in names else None
        try:
            db.execute(ddl)  # autocommit（DDL 不进隐式事务），崩溃残留由开头清理兜底
            if ver and ver[0] == "v0.1.9":
                db.execute(
                    "INSERT INTO vec_chunks_new(chunk_id, embedding, modality) "
                    "SELECT r.id, substr(v.vectors, r.chunk_offset * ? + 1, ?), m.modality "
                    "FROM vec_chunks_rowids r "
                    "JOIN vec_chunks_vector_chunks00 v ON v.rowid = r.chunk_id "
                    "JOIN chunk_meta m ON m.chunk_id = r.id", (dim * 4, dim * 4))
                n_old = db.execute("SELECT COUNT(*) FROM vec_chunks_rowids").fetchone()[0]
            else:
                db.execute(
                    "INSERT INTO vec_chunks_new(chunk_id, embedding, modality) "
                    "SELECT v.chunk_id, v.embedding, m.modality FROM vec_chunks v "
                    "JOIN chunk_meta m ON m.chunk_id = v.chunk_id")
                n_old = db.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0]
            n_new = db.execute("SELECT COUNT(*) FROM vec_chunks_new").fetchone()[0]
            if n_new != n_old:
                raise RuntimeError(f"迁移计数不符: 新 {n_new} / 旧 {n_old}")
            db.execute("DROP TABLE vec_chunks")
            db.execute("ALTER TABLE vec_chunks_new RENAME TO vec_chunks")
            # LIKE 无 ESCAPE 子句时反斜杠不转义（\_ 仍是通配），影子表筛选用 Python 前缀
            shadows = [r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'vec_chunks_new_%'").fetchall()
                       if r[0].startswith("vec_chunks_new_")]
            for s in shadows:
                db.execute(f"ALTER TABLE {s} RENAME TO {'vec_chunks' + s[len('vec_chunks_new'):]}")
            db.execute("INSERT OR REPLACE INTO vec_meta(k, v) VALUES ('schema', '2')")
            # 改名后自检：vec0 影子表不齐时 COUNT 即报错，把失败拦在提交前（2026-10-19 实踩）
            if db.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0] != n_old:
                raise RuntimeError("迁移自检失败：改名后计数不符（影子表未同步）")
            db.commit()
        except Exception as e:
            db.rollback()
            print(f"[startup] vec_chunks 迁移失败（保留旧格式，检索降级旧路径）: {e}", flush=True)
            return False
    _partition_schema = True
    return True


def cache_get(key: str) -> list[float] | None:
    """embedding 内容哈希缓存（跨重建复用：重建索引时内容不变就不重烧 API）。
    双格式读：0.3.5 起写 float32 blob，旧 JSON 文本值兼容读出（2026-10-18 排查 P1-2）。"""
    if not CHUNKS_DB.exists():
        return None
    with closing(_connect()) as db:
        db.execute("CREATE TABLE IF NOT EXISTS embed_cache(k TEXT PRIMARY KEY, v TEXT)")
        row = db.execute("SELECT v FROM embed_cache WHERE k=?", (key,)).fetchone()
    if not row:
        return None
    v = row[0]
    if isinstance(v, str):  # 旧格式：json.dumps 的文本（首字节 '['）
        return json.loads(v)
    return list(struct.unpack(f"{len(v) // 4}f", v))


def cache_put(key: str, vec: list[float]):
    with closing(_connect()) as db:
        db.execute("CREATE TABLE IF NOT EXISTS embed_cache(k TEXT PRIMARY KEY, v TEXT)")
        db.execute("INSERT OR REPLACE INTO embed_cache(k, v) VALUES (?, ?)",
                   (key, sqlite3.Binary(_pack(vec))))  # blob ~3KB/条，旧 JSON ~20KB/条
        db.commit()


def migrate_embed_cache_blob(batch: int = 1000) -> int:
    """embed_cache 旧 JSON 文本值批量重写为 float32 blob（521MB→~76MB，P1-2）。
    幂等可续跑（typeof(v)='text' 即旧值，每批独立提交，中断下轮接着转）；
    读侧双格式兼容，迁移与摄入并发安全（busy_timeout + 行级原子）。
    后台线程调用（configure），返回迁移条数。"""
    if not CHUNKS_DB.exists():
        return 0
    total = 0
    with closing(_connect()) as db:
        db.execute("CREATE TABLE IF NOT EXISTS embed_cache(k TEXT PRIMARY KEY, v TEXT)")
        while True:
            rows = db.execute(
                "SELECT k, v FROM embed_cache WHERE typeof(v)='text' LIMIT ?", (batch,)).fetchall()
            if not rows:
                break
            db.executemany(
                "UPDATE embed_cache SET v=? WHERE k=?",
                [(sqlite3.Binary(_pack(json.loads(j))), k) for k, j in rows])
            db.commit()
            total += len(rows)
    return total


def vacuum_if_cache_migrated() -> bool:
    """embed_cache 二进制化完成后 VACUUM 回收磁盘（685MB→~170MB 一次性）。
    只在没有残留旧文本值且未做过时执行（vec_meta 标记）；VACUUM 需排他锁，
    与摄入并发冲突即放弃（下轮启动再试，不把启动卡死）。"""
    if not CHUNKS_DB.exists():
        return False
    with closing(_connect()) as db:
        db.execute("CREATE TABLE IF NOT EXISTS vec_meta(k TEXT PRIMARY KEY, v TEXT)")
        if db.execute("SELECT v FROM vec_meta WHERE k='cache_blob_vacuumed'").fetchone():
            return False
        left = db.execute("SELECT COUNT(*) FROM embed_cache WHERE typeof(v)='text'").fetchone()[0]
        if left:
            return False
        try:
            db.execute("VACUUM")
        except sqlite3.OperationalError:
            return False  # 有并发写占用，下轮启动再试
        db.execute("INSERT OR REPLACE INTO vec_meta(k, v) VALUES ('cache_blob_vacuumed', '1')")
        db.commit()
    return True


def counts_by_hash() -> dict[str, int]:
    """children 表 file_hash → chunk 数（单连接 GROUP BY 一次聚合）——reconcile/扫描循环/
    sources 批量预载用：逐文件 ids_by_hash 每次新开连接，470 文件白烧 ~4s
    （2026-10-18 排查 P2-3/P3-1）。注意不含 vec_chunks 非空判定：reindex 中间态
    vec 空但 children 有行，需要 is_ingested 等价语义时调用方自行叠 count()>0。"""
    if not CHUNKS_DB.exists():
        return {}
    with closing(_connect()) as db:
        rows = db.execute("SELECT file_hash, COUNT(*) FROM children GROUP BY file_hash").fetchall()
    return {r[0]: r[1] for r in rows}


# ---------- 向量化统计（桌面版专属，统计页数据源；与共享 ingest/store.py 解耦） ----------
#
# file_stats：每文件一行。ingested_at=首次向量化时间（重摄入/reindex 不刷新，
#             UPSERT 用 COALESCE 保留）；NULL=升级前 reconcile 补录的历史文件，
#             不计入 1d/7d 新增。mtime/size 供 rescan 快路径跳过未变更文件。
# ingest_errors：当前问题清单（非历史流水）——每次摄入前按 file_hash 清旧写新，
#             文件修复后重摄入成功即自动消失，无需清理任务。
# skipped_files：不摄入文件登记（超大/内容不支持/损坏/确定性编码失败），语义与
#             ingest_errors 相反——不是「待修问题」，是「按策略不处理」：不计问题清单、
#             启动校对不自动重试、watcher 不重摄入，统计页单列「未摄入文件」展示。
#             path 为主键（超大文件连内容 hash 都不读盘，path+mtime+size 即身份）；
#             内容变化（mtime/size 不符）或分类纪元（SKIP_EPOCH）落后时下轮校对自动重评估。

_STATS_DDL = """
CREATE TABLE IF NOT EXISTS file_stats(
    file_hash   TEXT PRIMARY KEY,
    source      TEXT NOT NULL,
    ingested_at TEXT,
    mtime       REAL,
    size        INTEGER,
    chunks      INTEGER NOT NULL DEFAULT 0,
    elapsed_s   REAL
);
CREATE TABLE IF NOT EXISTS ingest_errors(
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    file_hash TEXT,
    source    TEXT NOT NULL,
    page      INTEGER,
    stage     TEXT NOT NULL,
    message   TEXT NOT NULL,
    ts        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ingest_errors_ts ON ingest_errors(ts DESC);
CREATE TABLE IF NOT EXISTS ingest_meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS skipped_files(
    path    TEXT PRIMARY KEY,
    source  TEXT NOT NULL,
    kind    TEXT NOT NULL,
    detail  TEXT,
    mtime   REAL,
    size    INTEGER,
    epoch   INTEGER NOT NULL DEFAULT 0,
    ts      TEXT NOT NULL
);
"""

# 跳过分类规则纪元：分类口径（超大阈值/确定性错误模式）变更时 +1，
# 旧记录下轮启动校对重评估一次（仍该跳过的会以新纪元重新登记，不再每次启动空转）。
# 2（2026-10-16，0.3.3）：体积分档（10MB/200MB）废除改 500MB 兜底 + 图像编码截断——
# 0.3.2 误伤登记的文件必须重评估回库
SKIP_EPOCH = 2

# 摄入/渲染链路修复纪元：每次修复发版 +1。启动自愈据此对历史错误文件强制重摄入一次，
# 让「修复自动消失」对「错误文件整体摄入成功、之后永远 skipped_exists」的场景也成立
# （2026-09-15 某台机器：GBK/WMF 修复后旧错误记录挂了两天没人清）。
INGEST_FIX_EPOCH = 6
# 6（2026-10-16，0.3.4）：PDF 文本层判定恒 False 修复（loaders._page_readable 的
#   count("") → count("\ufffd")）——所有已索引 PDF 从未抽过文本，需全量重摄入补文本路


def init_stats_tables():
    """建统计表（幂等）。app.configure() 在 store.init_db() 后调用。"""
    with closing(_connect()) as db:
        db.executescript(_STATS_DDL)
        # 一次性清理：桌面版老格式（.doc/.xls/.ppt）已从可摄入口径剔除（EFFECTIVE_EXTS），
        # 历史版本反复尝试摄入留下的「请另存为新格式」错误不再可行动，启动时清掉
        db.execute("DELETE FROM ingest_errors WHERE message LIKE '%另存为新格式%'")
        db.commit()


def upsert_file_stats(file_hash: str, source: str, mtime: float | None, size: int | None,
                      chunks: int, elapsed_s: float | None):
    """摄入完成（含 empty）写统计。ingested_at 只在首次插入时赋值：
    UPDATE 完全不动它（reindex/重摄入不算新增；reconcile 补录的 NULL 也保持 NULL）。"""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with closing(_connect()) as db:
        db.executescript(_STATS_DDL)  # 防御：reindex drop_vectors 后表仍在（本函数不依赖 dim 建表）
        db.execute(
            "INSERT INTO file_stats(file_hash, source, ingested_at, mtime, size, chunks, elapsed_s)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(file_hash) DO UPDATE SET"
            "  source=excluded.source, mtime=excluded.mtime, size=excluded.size,"
            "  chunks=excluded.chunks, elapsed_s=excluded.elapsed_s",
            (file_hash, source, now, mtime, size, chunks, elapsed_s))
        db.commit()


def delete_file_stats(file_hash: str):
    """级联清理（文件删除时）。reindex 的 force 同 hash 场景勿调（keep_stats）。"""
    if not CHUNKS_DB.exists():
        return
    with closing(_connect()) as db:
        db.execute("DELETE FROM file_stats WHERE file_hash=?", (file_hash,))
        db.execute("DELETE FROM ingest_errors WHERE file_hash=?", (file_hash,))
        db.commit()


def rename_file_stats(file_hash: str, source: str):
    """改名/移动后同步统计表与错误清单的文件名（路径不在本表，以 files 表为准）。"""
    if not CHUNKS_DB.exists():
        return
    with closing(_connect()) as db:
        if not db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='file_stats'").fetchone():
            return
        db.execute("UPDATE file_stats SET source=? WHERE file_hash=?", (source, file_hash))
        db.execute("UPDATE ingest_errors SET source=? WHERE file_hash=?", (source, file_hash))
        db.commit()


def delete_errors_by_source(source: str):
    """按文件名清错误清单：摄入失败的文件不在 files 表（无 hash 映射），删除事件按名兜底。"""
    if not CHUNKS_DB.exists():
        return
    with closing(_connect()) as db:
        db.execute("DELETE FROM ingest_errors WHERE source=?", (source,))
        db.commit()


def replace_expiry_errors(failures: list[dict]):
    """过期清理失败清单（stage='expiry'）：每次启动清理清旧写新——清理成功的文件已从磁盘
    消失（旧记录随之失效），失败的下一次启动自动重试。语义同 ingest_errors 当前问题清单。"""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with closing(_connect()) as db:
        db.executescript(_STATS_DDL)
        db.execute("DELETE FROM ingest_errors WHERE stage='expiry'")
        db.executemany(
            "INSERT INTO ingest_errors(file_hash, source, page, stage, message, ts)"
            " VALUES (NULL, ?, NULL, 'expiry', ?, ?)",
            [(f["source"], f["message"][:500], now) for f in failures])
        db.commit()


def replace_file_errors(file_hash: str):
    """摄入开始前清空该文件旧错误（当前问题清单语义）。"""
    with closing(_connect()) as db:
        db.executescript(_STATS_DDL)
        db.execute("DELETE FROM ingest_errors WHERE file_hash=?", (file_hash,))
        db.commit()


def ingest_fix_epoch() -> int:
    """库中已完成的修复纪元（0=从未跑过纪元重试）。"""
    if not CHUNKS_DB.exists():
        return 0
    with closing(_connect()) as db:
        db.executescript(_STATS_DDL)
        r = db.execute("SELECT v FROM ingest_meta WHERE k='fix_epoch'").fetchone()
        return int(r[0]) if r else 0


def set_ingest_fix_epoch(epoch: int):
    with closing(_connect()) as db:
        db.executescript(_STATS_DDL)
        db.execute("INSERT OR REPLACE INTO ingest_meta(k, v) VALUES ('fix_epoch', ?)",
                   (str(epoch),))
        db.commit()


def files_with_errors() -> list[tuple[str, str]]:
    """有非过期类错误记录的文件 (file_hash, source) 去重清单——纪元自愈的重试对象。
    file_hash NULL（从未登记入 files 表）的不含：启动校对每轮本就会重试它们。"""
    if not CHUNKS_DB.exists():
        return []
    with closing(_connect()) as db:
        db.executescript(_STATS_DDL)
        rows = db.execute(
            "SELECT DISTINCT file_hash, source FROM ingest_errors"
            " WHERE stage != 'expiry' AND file_hash IS NOT NULL").fetchall()
        return [(r[0], r[1]) for r in rows]


def add_file_error(file_hash: str | None, source: str, page: int | None,
                   stage: str, message: str):
    from datetime import datetime, timezone
    with closing(_connect()) as db:
        db.executescript(_STATS_DDL)
        db.execute(
            "INSERT INTO ingest_errors(file_hash, source, page, stage, message, ts)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (file_hash, source, page, stage, message[:500],
             datetime.now(timezone.utc).isoformat()))
        db.commit()


def count_vectorized_files() -> int:
    """已向量化文件数：当前向量库里有向量行的文件（children JOIN chunk_meta，
    chunk_meta 与 vec_chunks 同 drop/重建，reindex 中间态随进度从 0 增长），
    空文件（无文本无图可编码）凭 file_stats chunks=0 计入。files 表为基准，
    force 重摄入"先删后建"中处理中的文件自然不计。"""
    if not CHUNKS_DB.exists():
        return 0
    with closing(_connect()) as db:
        if not db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='file_stats'").fetchone():
            return 0
        has_vec = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='chunk_meta'"
        ).fetchone()
        vec_cond = (
            "EXISTS (SELECT 1 FROM children c JOIN chunk_meta m ON m.chunk_id = c.chunk_id"
            " WHERE c.file_hash = f.file_hash)" if has_vec else "0")
        return db.execute(
            f"SELECT COUNT(*) FROM files f WHERE {vec_cond}"
            " OR EXISTS (SELECT 1 FROM file_stats s"
            "  WHERE s.file_hash = f.file_hash AND s.chunks = 0)").fetchone()[0]


def files_missing_vectors() -> list[str]:
    """有摄入记录（children 有行）但向量表无行的文件路径——reindex/重摄入中断的残留，
    检索结构性搜不到。空文件（file_stats.chunks=0）本就没向量，不算缺失。"""
    if not CHUNKS_DB.exists():
        return []
    with closing(_connect()) as db:
        if not db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='chunk_meta'").fetchone():
            return []
        return [r[0] for r in db.execute(
            "SELECT f.path FROM files f"
            " WHERE EXISTS (SELECT 1 FROM children c WHERE c.file_hash = f.file_hash)"
            " AND NOT EXISTS (SELECT 1 FROM children c JOIN chunk_meta m ON m.chunk_id = c.chunk_id"
            "                 WHERE c.file_hash = f.file_hash)")]


def count_new_since(days: int) -> int:
    """最近 N 天新向量化的文件数（ingested_at IS NULL 的历史补录不计入）。"""
    if not CHUNKS_DB.exists():
        return 0
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with closing(_connect()) as db:
        if not db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='file_stats'").fetchone():
            return 0
        return db.execute(
            "SELECT COUNT(*) FROM file_stats WHERE ingested_at IS NOT NULL AND ingested_at >= ?",
            (since,)).fetchone()[0]


def recent_errors(limit: int = 200) -> list[dict]:
    if not CHUNKS_DB.exists():
        return []
    with closing(_connect()) as db:
        if not db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ingest_errors'").fetchone():
            return []
        rows = db.execute(
            "SELECT id, file_hash, source, page, stage, message, ts"
            " FROM ingest_errors ORDER BY ts DESC, id DESC LIMIT ?", (limit,)).fetchall()
    return [{"id": r[0], "file_hash": r[1], "source": r[2], "page": r[3],
             "stage": r[4], "message": r[5], "ts": r[6]} for r in rows]


def stats_by_path(path: str) -> dict | None:
    """mtime 快路径：path → {file_hash, mtime, size}（files JOIN file_stats）。"""
    if not CHUNKS_DB.exists():
        return None
    with closing(_connect()) as db:
        if not db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='file_stats'").fetchone():
            return None
        row = db.execute(
            "SELECT f.file_hash, s.mtime, s.size FROM files f"
            " JOIN file_stats s ON s.file_hash = f.file_hash WHERE f.path=?",
            (path,)).fetchone()
    return {"file_hash": row[0], "mtime": row[1], "size": row[2]} if row else None


def all_stats_by_path() -> dict[str, dict]:
    """files JOIN file_stats 全量一次取出（path → {file_hash, mtime, size}）——
    reconcile 批量预载用：2800 文件逐行 stats_by_path 是 2800 次连接开关（实测 ~1.5ms/次，
    每次启动校对白烧数秒），批量一次查询毫秒级（2026-10-16 审查）。单文件路径仍用 stats_by_path。"""
    if not CHUNKS_DB.exists():
        return {}
    with closing(_connect()) as db:
        if not db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='file_stats'").fetchone():
            return {}
        rows = db.execute(
            "SELECT f.path, f.file_hash, s.mtime, s.size FROM files f"
            " JOIN file_stats s ON s.file_hash = f.file_hash").fetchall()
    return {r[0]: {"file_hash": r[1], "mtime": r[2], "size": r[3]} for r in rows}


def file_stats_row(file_hash: str) -> dict | None:
    if not CHUNKS_DB.exists():
        return None
    with closing(_connect()) as db:
        if not db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='file_stats'").fetchone():
            return None
        row = db.execute(
            "SELECT source, ingested_at, mtime, size, chunks, elapsed_s"
            " FROM file_stats WHERE file_hash=?", (file_hash,)).fetchone()
    return {"source": row[0], "ingested_at": row[1], "mtime": row[2],
            "size": row[3], "chunks": row[4], "elapsed_s": row[5]} if row else None


def touch_file_stats(file_hash: str, mtime: float, size: int):
    """skipped_exists 时回填 mtime/size（不动 ingested_at/chunks）。"""
    if not CHUNKS_DB.exists():
        return
    with closing(_connect()) as db:
        db.execute("UPDATE file_stats SET mtime=?, size=? WHERE file_hash=?",
                   (mtime, size, file_hash))
        db.commit()


def touch_file_stats_many(rows: list[tuple[str, float, int]]):
    """批量回填 mtime/size（reconcile 的 mtime 漂移写回）：一次 executemany + 一次 commit——
    云盘重同步致全库漂移时 2800 次单连接写会白烧数秒（2026-10-16 审查）。
    rows: [(file_hash, mtime, size)]。"""
    if not rows or not CHUNKS_DB.exists():
        return
    with closing(_connect()) as db:
        db.executemany("UPDATE file_stats SET mtime=?, size=? WHERE file_hash=?",
                       [(m, s, fh) for fh, m, s in rows])
        db.commit()


def reconcile_file_stats():
    """启动时把 files 表已有但 file_stats 缺失的行补录（ingested_at=NULL，不计入 1d/7d）。"""
    if not CHUNKS_DB.exists():
        return
    with closing(_connect()) as db:
        db.executescript(_STATS_DDL)
        db.execute(
            "INSERT OR IGNORE INTO file_stats(file_hash, source, ingested_at, chunks)"
            " SELECT f.file_hash, f.source, NULL,"
            "  (SELECT COUNT(*) FROM children c WHERE c.file_hash = f.file_hash)"
            " FROM files f")
        db.commit()


# ---------- skipped_files：不摄入文件登记（超大/不支持/损坏/确定性失败） ----------

def mark_skipped(path: str, source: str, kind: str, detail: str,
                 mtime: float | None, size: int | None):
    """登记不摄入文件（同路径重复登记=更新）。kind: oversized/unsupported/corrupt/permanent。"""
    from datetime import datetime, timezone
    with closing(_connect()) as db:
        db.executescript(_STATS_DDL)
        db.execute(
            "INSERT OR REPLACE INTO skipped_files(path, source, kind, detail, mtime, size, epoch, ts)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (path, source, kind, (detail or "")[:300], mtime, size, SKIP_EPOCH,
             datetime.now(timezone.utc).isoformat()))
        db.commit()


def unskip_path(path: str):
    """文件被删除/修复后重新摄入成功：清除跳过登记。"""
    if not CHUNKS_DB.exists():
        return
    with closing(_connect()) as db:
        db.execute("DELETE FROM skipped_files WHERE path=?", (path,))
        db.commit()


def stat_unchanged(row_mtime: float | None, row_size: int | None,
                   mtime: float, size: int) -> bool:
    """「内容未变更」唯一判定（mtime 0.5s 容差防 FAT/网络盘粒度 + size 双等）。
    所有 mtime 快路径共用（rescan _unchanged / reconcile / skipped_files 两处）——
    判据漂移会让「校对信任旧 hash」与「rescan 重摄入」互相打架（2026-10-16 审查共识）。"""
    return row_mtime is not None and abs(row_mtime - mtime) < 0.5 and row_size == size


def is_skipped_current(path: str, mtime: float, size: int) -> bool:
    """跳过名单快路径：登记在案、内容未变化、分类纪元未落后 → 跳过不重评估
    （超大文件因此不读盘算 hash）。"""
    if not CHUNKS_DB.exists():
        return False
    with closing(_connect()) as db:
        if not db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='skipped_files'").fetchone():
            return False
        row = db.execute(
            "SELECT mtime, size, epoch FROM skipped_files WHERE path=?", (path,)).fetchone()
    if not row or row[2] < SKIP_EPOCH:
        return False
    return stat_unchanged(row[0], row[1], mtime, size)


def skipped_rows() -> list[dict]:
    if not CHUNKS_DB.exists():
        return []
    with closing(_connect()) as db:
        if not db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='skipped_files'").fetchone():
            return []
        rows = db.execute(
            "SELECT path, source, kind, detail, mtime, size, ts, epoch"
            " FROM skipped_files ORDER BY ts DESC").fetchall()
    return [{"path": r[0], "source": r[1], "kind": r[2], "detail": r[3] or "",
             "mtime": r[4], "size": r[5], "ts": r[6], "epoch": r[7]} for r in rows]


def count_skipped() -> int:
    if not CHUNKS_DB.exists():
        return 0
    with closing(_connect()) as db:
        if not db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='skipped_files'").fetchone():
            return 0
        return db.execute("SELECT COUNT(*) FROM skipped_files").fetchone()[0]


def clear_skipped(kinds: tuple[str, ...] | None = None):
    """清空跳过登记：确认换库（dir switch）全清；emb 配置变更只清 permanent
    （换模型/密钥后确定性编码失败需重评估一次）。"""
    if not CHUNKS_DB.exists():
        return
    with closing(_connect()) as db:
        if kinds:
            marks = ",".join("?" * len(kinds))
            db.execute(f"DELETE FROM skipped_files WHERE kind IN ({marks})", kinds)
        else:
            db.execute("DELETE FROM skipped_files")
        db.commit()


def prune_skipped(kdir_prefix: str) -> int:
    """启动校对后清理失效登记：知识目录内的跳过行，文件已不存在或内容已变化
    （mtime/size 不符——变化文件本轮已走正常评估链）→ 删行。返回清理条数。"""
    import os
    if not CHUNKS_DB.exists():
        return 0
    prefix = os.path.normcase(kdir_prefix.rstrip(os.sep)) + os.sep
    stale: list[str] = []
    for r in skipped_rows():
        if not os.path.normcase(r["path"]).startswith(prefix):
            continue
        try:
            st = os.stat(r["path"])
            unchanged = stat_unchanged(r["mtime"], r["size"], st.st_mtime, st.st_size)
        except OSError:
            unchanged = False
        if not unchanged:
            stale.append(r["path"])
    if stale:
        with closing(_connect()) as db:
            db.executemany("DELETE FROM skipped_files WHERE path=?", [(p,) for p in stale])
            db.commit()
    return len(stale)

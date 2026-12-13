"""SQLite 父块存储：parent_id → 原文；按 file_hash 整文件删除。

Qdrant payload 只放子块 text；父块上下文查本库，避免向量库存储重复文本。
另含两条文本检索通道：keyword_search（子串匹配，专名兜底）与 bm25_search
（纯 Python BM25，P6 混合检索用；语料数千 chunk，内存索引 + 行数变化触发重建）。
"""
import re
import sqlite3
from collections import Counter
from contextlib import closing

from config.settings import CHUNKS_DB

_DDL = """
CREATE TABLE IF NOT EXISTS parents (
    parent_id TEXT PRIMARY KEY,
    file_hash TEXT NOT NULL,
    source    TEXT NOT NULL,
    page      INTEGER,
    text      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_parents_hash ON parents(file_hash);
CREATE TABLE IF NOT EXISTS files (
    file_hash TEXT PRIMARY KEY,
    path      TEXT NOT NULL UNIQUE,
    source    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS children (
    chunk_id  TEXT PRIMARY KEY,
    file_hash TEXT NOT NULL,
    source    TEXT NOT NULL,
    page      INTEGER,
    text      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_children_hash ON children(file_hash);
-- FTS5 trigram 全文索引（关键词路子串匹配的加速层，2026-10-19 FTS5 立项落地）：
-- trigram 对 CJK 按码点切三元组，≥3 字符查询与 LIKE 子串召回逐位一致（win23 全量词
-- + 200 随机子串零差异实测）；<3 字符查询索引覆盖不了，keyword_search 回退 LIKE。
-- 外部内容模式 + 三触发器自动同步。注意：SQLite 默认 recursive_triggers=OFF 时
-- INSERT OR REPLACE 的冲突删除不触发 AFTER DELETE（2026-10-19 探针实证，旧文本
-- entry 残留 FTS 索引）——写路径 upsert_child 因此用「先删后插」同事务替代
-- OR REPLACE，勿改回。
CREATE VIRTUAL TABLE IF NOT EXISTS children_fts USING fts5(
    text, content='children', content_rowid='rowid', tokenize='trigram');
CREATE TABLE IF NOT EXISTS fts_meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TRIGGER IF NOT EXISTS children_ai AFTER INSERT ON children BEGIN
    INSERT INTO children_fts(rowid, text) VALUES (new.rowid, new.text); END;
CREATE TRIGGER IF NOT EXISTS children_ad AFTER DELETE ON children BEGIN
    INSERT INTO children_fts(children_fts, rowid, text) VALUES('delete', old.rowid, old.text); END;
CREATE TRIGGER IF NOT EXISTS children_au AFTER UPDATE ON children BEGIN
    INSERT INTO children_fts(children_fts, rowid, text) VALUES('delete', old.rowid, old.text);
    INSERT INTO children_fts(rowid, text) VALUES (new.rowid, new.text); END;
"""


def ensure_fts_sync() -> bool:
    """children_fts 未建/未建成时 rebuild 全量重建，返回是否重建（25k 行 ~7s 一次性）。

    漂移检测用 fts_meta 标记而非行数对比：外部内容表的 COUNT(*) 落到内容表
    （空索引也返回 children 行数，实测），行数对比无效。rebuild 与标记写入同事务，
    崩溃即整体回滚、下轮启动重建，不存在半成品窗口。运行期一致性由触发器保证
    （触发器存在库里不随 app 版本走，降级运行也不漂移）。
    """
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        db.executescript(_DDL)  # 幂等建表/触发器
        marker = db.execute(
            "SELECT v FROM fts_meta WHERE k='built'").fetchone()
        if marker:
            return False
        import time
        t0 = time.time()
        n = db.execute("SELECT COUNT(*) FROM children").fetchone()[0]
        db.execute("INSERT INTO children_fts(children_fts) VALUES('rebuild')")
        db.execute("INSERT OR REPLACE INTO fts_meta(k, v) VALUES('built', '1')")
        db.commit()
        print(f"[startup] children_fts 全文索引重建 {n} 行（{time.time()-t0:.0f}s）", flush=True)
        return True


def init_db():
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        db.executescript(_DDL)


def register_file(file_hash: str, path: str, source: str):
    """记录 路径→file_hash 映射，供 watcher 在文件已删除时反查。"""
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        db.execute(
            "INSERT OR REPLACE INTO files(file_hash, path, source) VALUES (?,?,?)",
            (file_hash, path, source),
        )
        db.commit()


def hash_by_path(path: str) -> str | None:
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        row = db.execute("SELECT file_hash FROM files WHERE path=?", (path,)).fetchone()
    return row[0] if row else None


def path_by_hash(file_hash: str) -> str | None:
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        row = db.execute("SELECT path FROM files WHERE file_hash=?", (file_hash,)).fetchone()
    return row[0] if row else None


def update_path(file_hash: str, path: str, source: str):
    """改名/移动/目录重组后的路径与文件名同步（内容 hash 不变，索引零重摄入）。
    children/parents 的 source 是冗余文件名字段（检索卡片/详情直接展示），必须一并更新，
    否则用户改名后检索结果仍显示旧文件名。"""
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        db.execute("UPDATE files SET path=?, source=? WHERE file_hash=?",
                   (path, source, file_hash))
        db.execute("UPDATE children SET source=? WHERE file_hash=?", (source, file_hash))
        db.execute("UPDATE parents SET source=? WHERE file_hash=?", (source, file_hash))
        db.commit()


def all_files() -> list[dict]:
    """files 表全量（watcher 启动校对用）。"""
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        rows = db.execute("SELECT file_hash, path, source FROM files").fetchall()
    return [dict(zip(("file_hash", "path", "source"), r)) for r in rows]


def upsert_child(chunk_id: str, file_hash: str, source: str, page: int | None, text: str):
    """子块原文入库，供关键词检索（向量召回之外的关键词路）。
    先删后插（同事务）：SQLite 默认 recursive_triggers=OFF 时 INSERT OR REPLACE 的
    冲突删除不触发 AFTER DELETE，外部内容 FTS 的旧文本 entry 会残留（2026-10-19
    审查探针实证），rowid 被新行复用后旧文本查询即假阳性——与 vec_chunks 的
    「先删后建」前提对齐。"""
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        db.execute("DELETE FROM children WHERE chunk_id=?", (chunk_id,))
        db.execute(
            "INSERT INTO children(chunk_id, file_hash, source, page, text) VALUES (?,?,?,?,?)",
            (chunk_id, file_hash, source, page, text),
        )
        db.commit()


def children_by_ids(chunk_ids: list[str]) -> list[dict]:
    """按 chunk_id 批量取子块（桌面版检索结果组装用）。"""
    if not chunk_ids:
        return []
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        marks = ",".join("?" * len(chunk_ids))
        rows = db.execute(
            f"SELECT chunk_id, file_hash, source, page, text FROM children WHERE chunk_id IN ({marks})",
            chunk_ids,
        ).fetchall()
    return [dict(zip(("chunk_id", "file_hash", "source", "page", "text"), r)) for r in rows]


def keyword_search(terms: list[str], limit: int = 30) -> list[dict]:
    """子块原文子串匹配（专名兜底路）。按命中词数降序、文本长度升序返回。

    ≥3 字符词走 FTS5 trigram 索引（毫秒级，召回与 LIKE 逐位一致——win23 全量词 +
    200 条语料随机子串零差异实测，2026-10-19）；<3 字符词 trigram 覆盖不了，
    回退 LIKE 全表扫描（当前规模 ~50ms/词；20 万文件规模下是已知瓶颈）。
    """
    if not terms:
        return []
    hits: dict[str, dict] = {}
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        has_fts = db.execute(
            "SELECT name FROM sqlite_master WHERE name='children_fts'").fetchone() is not None
        for t in terms:
            rows = None
            if has_fts and len(t) >= 3:
                try:
                    rows = db.execute(
                        "SELECT c.chunk_id, c.file_hash, c.source, c.page, c.text "
                        "FROM children_fts f JOIN children c ON c.rowid = f.rowid "
                        "WHERE children_fts MATCH ?",
                        ('"' + t.replace('"', '""') + '"',),
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = None  # MATCH 语法边角（罕见）→ LIKE 兜底
            if rows is None:
                rows = db.execute(
                    "SELECT chunk_id, file_hash, source, page, text FROM children "
                    "WHERE text LIKE ? ESCAPE '\\'",
                    ("%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",),
                ).fetchall()
            for row in rows:
                h = hits.setdefault(row[0], {"chunk_id": row[0], "file_hash": row[1],
                                             "source": row[2], "page": row[3],
                                             "text": row[4], "terms": set()})
                h["terms"].add(t)
    ranked = sorted(hits.values(), key=lambda h: (-len(h["terms"]), len(h["text"])))
    for h in ranked:
        h["terms"] = sorted(h["terms"])
    return ranked[:limit]


def upsert_parent(parent_id: str, file_hash: str, source: str, page: int | None, text: str):
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        db.execute(
            "INSERT OR REPLACE INTO parents(parent_id, file_hash, source, page, text) VALUES (?,?,?,?,?)",
            (parent_id, file_hash, source, page, text),
        )
        db.commit()


def get_parent(parent_id: str) -> dict | None:
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        row = db.execute(
            "SELECT parent_id, source, page, text FROM parents WHERE parent_id=?",
            (parent_id,),
        ).fetchone()
    return dict(zip(("parent_id", "source", "page", "text"), row)) if row else None


def delete_by_hash(file_hash: str) -> int:
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        cur = db.execute("DELETE FROM parents WHERE file_hash=?", (file_hash,))
        db.execute("DELETE FROM children WHERE file_hash=?", (file_hash,))
        db.execute("DELETE FROM files WHERE file_hash=?", (file_hash,))
        db.commit()
        return cur.rowcount


# ---- BM25（P6 混合检索）----
# 纯 Python 实现：语料为数千 chunk，内存索引 + 行数变化触发懒重建（watcher 摄入后自动生效）。
# 分词：拉丁词整词 + 中文 bigram（单字也保留，防两字词切不出）。
_K1, _B = 1.5, 0.75
_BM25: dict = {"docs": None, "df": None, "avgdl": 0.0, "rows": -1}


def _bm25_tokens(text: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9][a-z0-9_.\-]*", text.lower())
    for run in re.findall(r"[一-鿿]+", text):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def _bm25_index() -> dict:
    with closing(sqlite3.connect(CHUNKS_DB)) as db:
        n = db.execute("SELECT COUNT(*) FROM children").fetchone()[0]
        if _BM25["docs"] is not None and n == _BM25["rows"]:
            return _BM25
        rows = db.execute("SELECT chunk_id, text FROM children").fetchall()
    docs = {cid: Counter(_bm25_tokens(t)) for cid, t in rows}
    df: Counter = Counter()
    for terms in docs.values():
        df.update(terms.keys())
    avgdl = sum(sum(t.values()) for t in docs.values()) / max(len(docs), 1)
    _BM25.update(docs=docs, df=df, avgdl=avgdl, rows=n)
    return _BM25


def bm25_search(query: str, limit: int = 20) -> list[dict]:
    """BM25 打分，返回 [{chunk_id, score}] 降序。零命中返回 []。"""
    import math

    idx = _bm25_index()
    docs, df, avgdl = idx["docs"], idx["df"], idx["avgdl"]
    if not docs:
        return []
    n_docs = len(docs)
    qterms = set(_bm25_tokens(query))
    scores = []
    for cid, terms in docs.items():
        dl = sum(terms.values())
        s = 0.0
        for t in qterms:
            f = terms.get(t, 0)
            if not f:
                continue
            idf = math.log(1 + (n_docs - df[t] + 0.5) / (df[t] + 0.5))
            s += idf * f * (_K1 + 1) / (f + _K1 * (1 - _B + _B * dl / avgdl))
        if s > 0:
            scores.append({"chunk_id": cid, "score": s})
    scores.sort(key=lambda x: x["score"], reverse=True)
    return scores[:limit]

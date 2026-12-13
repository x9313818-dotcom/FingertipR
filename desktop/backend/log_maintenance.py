"""FingertipR 桌面版日志维护：48h 时间窗清理 + 单文件大小兜底 + sidecar 日志落盘（Tee 双写）。

日志文件两类格式（清理时按行解析时间戳，解析不出的行一律保留，宁多勿丢）：
- *.jsonl（retrieve-log / ingest-skipped）：每行 JSON，ts 字段为 ISO 时间；
- *.log（sidecar.log / main-error.log）：行首 ISO 时间戳（Tee 写入时逐行前缀）。

清理时机：sidecar 启动时（install）与设置页切换日志目录时（switch）各跑一次；
运行期不做时间窗清理（桌面应用按天开关，启动清理足够逼近 48h），
JSONL 由 append_jsonl 在每次写入后做大小兜底。

sidecar 日志落盘：__main__ 启动早期 install() 把 sys.stdout/sys.stderr 换成 _Tee
（原管道照常写，Electron 握手行不受影响；watcher/uvicorn/异常栈全部进 sidecar.log）。
"""
import json
import os
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

RETAIN_HOURS = 48
MAX_BYTES = 10 * 1024 * 1024  # 单文件兜底上限：超出截尾保最新

_ISO_HEAD = re.compile(r"^(\d{4}-\d{2}-\d{2}T[\d:.]+(?:[+-]\d{2}:?\d{2}|Z)?)")


def _line_ts(line: str) -> datetime | None:
    m = _ISO_HEAD.match(line)
    if m:
        try:
            return datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
        except ValueError:
            return None
    if line.startswith("{"):
        try:
            ts = json.loads(line).get("ts")
            if ts:
                return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except (ValueError, json.JSONDecodeError):
            return None
    return None


def _truncate_tail(path: Path) -> None:
    data = path.read_bytes()[-MAX_BYTES:]
    nl = data.find(b"\n")  # 首行可能是残行，截到换行边界
    if 0 <= nl < len(data) - 1:
        data = data[nl + 1:]
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _clean_file(path: Path, cutoff: datetime) -> None:
    try:
        raw = path.read_bytes()
    except OSError:
        return
    kept = []
    for line in raw.decode("utf-8", errors="replace").splitlines(keepends=True):
        ts = _line_ts(line)
        if ts is not None:
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts < cutoff:
                continue
        kept.append(line)
    data = "".join(kept).encode("utf-8")
    if len(data) == len(raw):
        if len(data) <= MAX_BYTES:
            return  # 无变化且未超限，不动文件
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
        if path.stat().st_size > MAX_BYTES:
            _truncate_tail(path)
    except OSError:
        tmp.unlink(missing_ok=True)


def cleanup(log_dir: Path) -> None:
    """时间窗清理 log_dir 下全部日志文件（*.log / *.jsonl）。启动与目录切换时调用。"""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=RETAIN_HOURS)
    try:
        files = [p for p in log_dir.iterdir()
                 if p.is_file() and p.suffix in (".log", ".jsonl")]
    except OSError:
        return
    for p in files:
        _clean_file(p, cutoff)


def dir_size_bytes(log_dir: Path) -> int:
    total = 0
    try:
        for p in log_dir.iterdir():
            if p.is_file():
                total += p.stat().st_size
    except OSError:
        pass
    return total


def append_jsonl(path: Path, entry: dict) -> None:
    """JSONL 追加写入 + 大小兜底（时间窗清理由 cleanup 负责，此处不重复）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    try:
        if path.stat().st_size > MAX_BYTES:
            _truncate_tail(path)
    except OSError:
        pass


def retrieve_stats(path: Path, tail: int = 200) -> dict | None:
    """检索总耗时统计（统计页「检索总耗时」行）：retrieve-log 尾部 tail 条 elapsed_ms
    聚合。retrieve-log 是检索端到端耗时的唯一事实源——embed 埋点只覆盖查询编码一步
    （2026-10-18 排查 P1-1：统计页「检索查询 222ms」掩盖了 16s 的真实检索耗时）。
    读日志聚合零状态：无重启归零、无配置保存迁移问题。"""
    try:
        data = path.read_bytes()[-512 * 1024:]
    except OSError:
        return None
    entries: list[tuple[str, float]] = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue  # 截尾边界的残行
        v = e.get("elapsed_ms")
        if isinstance(v, (int, float)):
            entries.append((str(e.get("ts") or ""), float(v)))
    if not entries:
        return None
    entries = entries[-tail:]
    ms = [v for _, v in entries]
    return {"count": len(ms), "avg_ms": sum(ms) / len(ms), "last_ms": ms[-1],
            "since": entries[0][0] or None}


class _Tee:
    """stdout/stderr 双写：原管道（Electron 握手 / 开发终端）+ sidecar.log（逐行加 ISO 时间戳）。"""

    def __init__(self, stream, path: Path):
        self._stream = stream
        self._buf = ""
        self._lock = threading.Lock()
        self._fh = open(path, "a", encoding="utf-8", errors="replace", buffering=1)

    def retarget(self, path: Path):
        with self._lock:
            old = self._fh
            self._fh = open(path, "a", encoding="utf-8", errors="replace", buffering=1)
            old.close()

    def _write_line(self, line: str):
        ts = datetime.now().astimezone().isoformat(timespec="milliseconds")
        try:
            self._fh.write(f"{ts} {line}\n")
        except Exception:
            pass

    def write(self, s: str) -> int:
        try:
            self._stream.write(s)
        except Exception:
            pass
        with self._lock:
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                self._write_line(line)
        return len(s)

    def flush(self):
        try:
            self._stream.flush()
        except Exception:
            pass
        with self._lock:
            if self._buf:
                self._write_line(self._buf)
                self._buf = ""
        try:
            self._fh.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        # uvicorn logging 等会访问 isatty/encoding/fileno 等流属性，全部委托原始流
        return getattr(self._stream, name)


_tees: list[_Tee] = []


def emit_raw(line: str) -> None:
    """只写原始 stdout 管道、不落 sidecar.log（握手行含 token：落盘则任何能读日志的
    本地进程即得 port+token → 全 API 访问，本地鉴权被架空。2026-09-28 对抗审查发现）。"""
    if _tees:
        try:
            _tees[0]._stream.write(line + "\n")
            _tees[0]._stream.flush()
            return
        except Exception:
            pass
    print(line, flush=True)  # Tee 未装（install 失败）时兜底直写


def install(log_dir: Path) -> None:
    """sidecar 启动早期调用：清理日志目录 → stdout/stderr 双写 sidecar.log。任何失败不阻塞启动。"""
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        cleanup(log_dir)
        # main-error.log 恒在默认数据目录（Electron 主进程写，不知会自定义日志目录）
        from desktop.backend import desk_settings
        default_dir = desk_settings.data_dir() / "logs"
        if default_dir != log_dir:
            default_dir.mkdir(parents=True, exist_ok=True)
            cleanup(default_dir)
        path = log_dir / "sidecar.log"
        if sys.stdout is not None:
            sys.stdout = _Tee(sys.stdout, path)
            _tees.append(sys.stdout)
        if sys.stderr is not None:
            sys.stderr = _Tee(sys.stderr, path)
            _tees.append(sys.stderr)
    except Exception:
        pass


def switch(log_dir: Path) -> None:
    """日志目录热切换（设置页改路径）：清理新目录 → Tee 重定向到新 sidecar.log。"""
    if not _tees:
        return
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        cleanup(log_dir)
        for t in _tees:
            t.retarget(log_dir / "sidecar.log")
    except Exception:
        pass

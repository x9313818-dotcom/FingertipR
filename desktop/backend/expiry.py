"""FingertipR 桌面版过期文件自动清理：启动时把监控目录里 mtime 超过保留周期的可摄入文件移入回收站。

- 口径与摄入一致：只扫 pipeline_desktop.iter_knowledge_files（白名单后缀 + 隐藏/临时文件过滤）；
- 删除一律走系统回收站（send2trash，可恢复），不提供永久删除；
- 失败清单写入 ingest_errors（stage='expiry'，当前问题清单语义），统计页展示，下次启动自动重试；
- 成功删除写 expiry-deleted.jsonl（append_jsonl 收口）；
- 索引无需手动清：清理跑在 watcher 启动校对之前，校对按「索引有、磁盘无」自动级联。

调用点：app.configure() 启动时同步执行（结果确定性可供前端启动提示）；
watch_desktop.watch() 目录热切换/关→开时执行（run_expiry=True）。
"""
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from send2trash import send2trash

from config import settings as cs
from config.settings import DATA_DIR

from desktop.backend import log_maintenance, pipeline_desktop, store_vec

# 保留周期选项（月）；0 = 永不过期。天数取整月近似值，可预期优先于历法精确
EXPIRY_ORDER = [3, 6, 12, 24, 36, 48, 60, 0]
EXPIRY_LABELS = {3: "3个月", 6: "6个月", 12: "1年", 24: "2年",
                 36: "3年", 48: "4年", 60: "5年", 0: "永不过期"}
EXPIRY_DAYS = {3: 91, 6: 183, 12: 365, 24: 730, 36: 1095, 48: 1460, 60: 1825}
ALLOWED_MONTHS = set(EXPIRY_ORDER)
DEFAULT_MONTHS = 0


def months_of(cfg: dict) -> int:
    """配置里的保留周期（月）。缺省/异常值回退默认永不过期。"""
    try:
        m = int((cfg.get("expiry") or {}).get("months", DEFAULT_MONTHS))
    except (TypeError, ValueError):
        return DEFAULT_MONTHS
    return m if m in ALLOWED_MONTHS else DEFAULT_MONTHS


def _cutoff(months: int) -> float:
    days = EXPIRY_DAYS.get(months, round(months * 30.44))
    return time.time() - days * 86400


def expired_files(kdir: Path, months: int) -> list[tuple[Path, float, int]]:
    """过期文件清单：[(路径, mtime, size)]。months<=0（永不过期）返回空。"""
    if months <= 0 or not kdir.is_dir():
        return []
    cutoff = _cutoff(months)
    out = []
    for f in pipeline_desktop.iter_knowledge_files(kdir):
        try:
            st = f.stat()
        except OSError:
            continue
        if st.st_mtime < cutoff:
            out.append((f, st.st_mtime, st.st_size))
    return out


def preview(kdir: Path, months: int) -> dict:
    """设置页预览：按当前周期，下次启动将清理的文件数与示例。"""
    files = expired_files(kdir, months)
    return {"count": len(files),
            "samples": [f.name for f, _, _ in files[:5]],
            "total_bytes": sum(sz for _, _, sz in files)}


def _log_deleted(path: Path, mtime: float, size: int):
    # LOG_DIR 运行时读：设置页改日志目录后立即生效（同 pipeline_desktop._log_skip 模式）
    log = getattr(cs, "LOG_DIR", DATA_DIR / "logs") / "expiry-deleted.jsonl"
    log_maintenance.append_jsonl(log, {
        "source": path.name, "path": str(path), "mtime": mtime, "size": size,
        "ts": datetime.now(timezone.utc).isoformat()})


def sweep(kdir: Path, months: int) -> dict:
    """执行一轮清理：过期文件移入回收站；失败清单入 ingest_errors（清旧写新）。"""
    deleted = 0
    failed: list[dict] = []
    for f, mtime, size in expired_files(kdir, months):
        try:
            send2trash(str(f))
            deleted += 1
            _log_deleted(f, mtime, size)
        except Exception as e:  # 占用/权限等：单文件失败不中断，下次启动自动重试
            failed.append({"source": f.name, "message": str(e)[:300]})
    store_vec.replace_expiry_errors(failed)
    result = {"deleted": deleted, "failed": len(failed),
              "at": datetime.now(timezone.utc).isoformat()}
    if deleted or failed:
        print(f"[expiry] 清理过期文件 {deleted} 个，失败 {len(failed)} 个（周期 {EXPIRY_LABELS.get(months, months)}）",
              flush=True)
    return result


def sweep_from_cfg(kdir: Path) -> dict | None:
    """按当前配置执行启动清理。监控关闭 / 永不过期 / 测试模式（JIANSUO_NO_WATCH）时跳过。
    结果存 app._state['last_sweep'] 供 /api/expiry/last 与统计页读取。"""
    from desktop.backend import app as app_mod  # 延迟导入避免环（同 watch_desktop 模式）
    cfg = app_mod._state.get("cfg") or {}
    watch_cfg = cfg.get("watch") or {}
    months = months_of(cfg)
    if (not cfg.get("knowledge_dir") or not watch_cfg.get("enabled", True)
            or os.environ.get("JIANSUO_NO_WATCH") == "1" or months <= 0):
        return None
    result = sweep(kdir, months)
    app_mod._state["last_sweep"] = result
    return result

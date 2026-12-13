"""向量服务熔断器（2026-10-16 大规模摄入健壮性批次）。

问题（某台机器 2800 文件实踩）：向量服务（本机 llama.cpp / 远程服务）中途故障后，
摄入链路没有「服务已死」的概念——仍逐文件渲染 + 每文件 4 次 API 尝试（~47s）+
watcher 3 次退避重试，服务死 40 分钟 = 队列空转 40 分钟零进展，用户看到「卡住」。

机制：连续 OPEN_AFTER 次可恢复失败（连接级错误/5xx 打满重试，由 pipeline 判定上报）
→ 打开：摄入循环在文件间暂停等待（不记文件错误、不算跳过），watcher 静默跳过事件；
app 层探测线程 30s 轻量探活（TCP + 单条文本编码），恢复后闭合并触发启动校对补齐
故障期跳过的文件。确定性失败（HTTP 4xx / 返回数量不符）不计数——那是文件/配置问题，
不是服务故障。PUT /api/config 重建 client 时 close 复位（新配置重新评估）。
"""
import threading
import time

OPEN_AFTER = 3  # 连续可恢复失败次数阈值


class EmbBreaker:
    def __init__(self):
        self._lock = threading.Lock()
        self._failures = 0
        self._open_since: float | None = None
        self.on_open = None  # app 层挂载：打开时启动探测线程（只挂一次，重复打开不重复起）

    def is_open(self) -> bool:
        with self._lock:
            return self._open_since is not None

    def on_success(self):
        with self._lock:
            self._failures = 0  # 打开状态只能由探测线程闭合（close），不因单次成功自动关

    def on_failure(self) -> bool:
        """记一次可恢复失败，返回本次是否触发了打开（供调用方打日志）。"""
        with self._lock:
            self._failures += 1
            if self._failures >= OPEN_AFTER and self._open_since is None:
                self._open_since = time.time()
                cb = self.on_open
            else:
                cb = None
        if cb:  # 锁外回调：app 层启动探测线程，防回调内再访问 breaker 死锁
            cb()
        return cb is not None

    def close(self):
        with self._lock:
            self._failures = 0
            self._open_since = None

    def state(self) -> dict:
        with self._lock:
            return {"open": self._open_since is not None, "since": self._open_since,
                    "consecutive_failures": self._failures}


breaker = EmbBreaker()  # 全局单例：pipeline/watcher 上报，app 探测与状态浮出共用

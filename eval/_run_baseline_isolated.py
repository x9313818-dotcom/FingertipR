"""隔离复跑 win23 基线：独立数据目录起 sidecar → 指向仓库 46 篇语料 → 摄入完成 → 跑 recall。
正式索引零接触（JIANSUO_DATA_DIR 隔离 + JIANSUO_NO_WATCH=1 防 watcher/expiry 动语料）。
用法：用 desktop/backend/.venv 里的 python 跑 eval/_run_baseline_isolated.py <save_tag>
"""
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
PORT = 18399
TOKEN = "eval-isolated-token"


def main():
    # recall 子进程输出可能含 GBK 不可编码字符（如 U+FFFD），print 直连 GBK 控制台会崩
    # （2026-10-16 实踩：结果已保存，runner 死在打印上）
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    tag = sys.argv[1] if len(sys.argv) > 1 else "m6-hardening"
    data_dir = Path(tempfile.mkdtemp(prefix="jiansuo-eval-"))
    print(f"[iso] 数据目录: {data_dir}", flush=True)
    sys.path.insert(0, str(ROOT))
    from desktop.backend import desk_settings  # 统一走 data_dir()，不手拼路径（大小写漂移过）
    cfg = json.loads(desk_settings.config_path().read_text(encoding="utf-8"))
    import os
    # env 覆盖 emb 配置（跑非本机 config.json 通路的对照基线，如 embeddinggemma）
    override = os.environ.get("JIANSUO_EVAL_EMB_JSON")
    emb = json.loads(override) if override else cfg["emb"]
    assert emb and emb.get("style"), f"emb 配置缺失: {emb}"
    env = dict(os.environ, JIANSUO_DATA_DIR=str(data_dir), JIANSUO_NO_WATCH="1",
               PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "desktop.backend",
         "--port", str(PORT), "--token", TOKEN],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        # 显式 UTF-8：text=True 默认走系统 locale（中文 Windows=GBK），sidecar 输出中文
        # 时 _readerthread 崩溃、stdout 静默丢失（与 render_office._run 同坑同修法）
        text=True, encoding="utf-8", errors="replace")
    try:
        http = httpx.Client(base_url=f"http://127.0.0.1:{PORT}",
                            headers={"x-jiansuo-token": TOKEN}, timeout=120)
        for _ in range(60):  # 等 sidecar 起来
            try:
                if http.get("/health").status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(1)
        else:
            raise RuntimeError("sidecar 未起来")

        r = http.put("/api/config", json={
            "knowledge_dir": str(ROOT / "data" / "knowledge"), "emb": emb,
            "expiry": {"months": 0}})  # 双保险：隔离环境永不过期清理
        r.raise_for_status()
        assert r.json().get("ok"), r.text[:300]
        print("[iso] config 已指向语料目录，等待摄入完成...", flush=True)

        t0 = time.time()
        while True:
            st = http.get("/api/ingest/status").json()
            if not st.get("running") and st.get("done", 0) > 0:
                break
            if time.time() - t0 > 1800:
                raise RuntimeError(f"摄入超时: {st}")
            print(f"  [iso] {st.get('done')}/{st.get('total')} {st.get('current', '')}", flush=True)
            time.sleep(5)
        print(f"[iso] 摄入完成（{time.time()-t0:.0f}s），跑基线", flush=True)

        # 防污染闸门：向量服务没起时摄入「正常跑完」但全是失败（每文件重试后记错误），
        # 照跑 recall 会存一份 0/23 结果进 eval/results（2026-10-10 审查发现）
        st = http.get("/api/status").json()
        if st.get("chunks", 0) == 0:
            raise RuntimeError("摄入结束但向量化 0 条——向量服务不可达？拒绝跑基线污染结果")

        r = subprocess.run(
            [sys.executable, str(ROOT / "eval/win_desktop_recall.py"),
             "--port", str(PORT), "--token", TOKEN, "--save", tag],
            cwd=ROOT, text=True, encoding="utf-8", errors="replace",
            capture_output=True, timeout=1800)
        print(r.stdout)
        # 退出码 1 = 有 miss（结果已正常保存），属正常产出；其他非零才是脚本失败
        if r.returncode == 1:
            print("[iso] 有 miss 用例（结果已保存），与对照基线比较后判断是否回归", flush=True)
        elif r.returncode != 0:
            print(r.stderr[-2000:], file=sys.stderr)
            raise RuntimeError("recall 脚本失败")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        import shutil
        shutil.rmtree(data_dir, ignore_errors=True)  # 隔离索引副本不留盘


if __name__ == "__main__":
    main()

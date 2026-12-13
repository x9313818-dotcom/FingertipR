/** 向量化统计页（桌面版专属）：受监控文件夹的索引全景 + 向量接口延迟 + 问题文件清单。
 * 数据全部按需拉取（进入 /stats 才请求，离开即停；摄入中才 2s 轮询进度），
 * 后端无后台统计任务——打开页面时才算，不给系统增加常驻负担。
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { useLocation } from "react-router-dom";
import {
  IngestError, SkippedItem, StatsOverview, getStatsErrors, getStatsOverview,
  getStatsSkipped, ingestStatus,
} from "../desktop";

const STAGE_LABEL: Record<string, string> = {
  load: "读取", render: "渲染", decode: "解码", embed: "编码", expiry: "过期清理",
  truncate: "截断",
};

// 未摄入类别（按策略不处理，不是问题）：label + 用户可行动的引导
const SKIP_KIND: Record<string, { label: string; hint: string }> = {
  oversized: {
    label: "超大文件",
    hint: "超过 500MB 的文件不摄入（病态文件防护）。普通大文件不受影响：文本会全量入库，图像页超过 60 页的部分按策略截断（见问题文件「截断」条目）。",
  },
  unsupported: {
    label: "格式不支持",
    hint: "文件内容不是扩展名所示的新格式（常见：老版 .xls/.doc/.ppt 直接改了后缀）。用 Excel/WPS/Word「另存为」新格式后自动摄入。",
  },
  corrupt: {
    label: "文件损坏",
    hint: "文件内容损坏无法读取。重新导出或修复后放入，会自动重新评估。",
  },
  permanent: {
    label: "编码被拒",
    hint: "向量服务确定性地拒绝了该文件的内容（非网络问题，重试无意义）。更换向量模型或修复服务配置后自动重新评估。",
  },
};

const ERR_PAGE_SIZE = 10;

/** 分页钳制：刷新后清单变长/变短都不让页码悬空（问题文件与未摄入文件共用） */
function clampSlice<T>(items: T[] | null, page: number): { pages: number; page: number; slice: T[] | undefined } {
  const pages = items && items.length > 0 ? Math.ceil(items.length / ERR_PAGE_SIZE) : 0;
  const p = Math.min(page, Math.max(pages - 1, 0));
  return { pages, page: p, slice: items?.slice(p * ERR_PAGE_SIZE, (p + 1) * ERR_PAGE_SIZE) };
}

function Pager({ page, pages, total, onChange }: {
  page: number; pages: number; total: number; onChange: (p: number) => void;
}) {
  if (pages <= 1) return null;
  return (
    <div className="pager">
      <button disabled={page === 0} onClick={() => onChange(page - 1)}>‹ 上一页</button>
      <span>第 {page + 1} / {pages} 页（共 {total} 条）</span>
      <button disabled={page >= pages - 1} onClick={() => onChange(page + 1)}>下一页 ›</button>
    </div>
  );
}

function fmtMs(ms: number): string {
  if (!ms) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)}s` : `${Math.round(ms)}ms`;
}

function fmtTs(iso: string): string {
  try {
    return new Date(iso).toLocaleString("zh-CN", { hour12: false });
  } catch {
    return iso;
  }
}

export default function StatsPage() {
  const { pathname } = useLocation();
  const active = pathname.startsWith("/stats");  // keep-alive 常驻挂载：以路由为拉数触发
  const [ov, setOv] = useState<StatsOverview | null>(null);
  const [errors, setErrors] = useState<IngestError[] | null>(null);
  const [skipped, setSkipped] = useState<SkippedItem[] | null>(null);
  const [err, setErr] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);
  const [errPage, setErrPage] = useState(0);
  const [skipPage, setSkipPage] = useState(0);
  const timer = useRef<ReturnType<typeof setInterval> | null>(null);
  const refreshSeq = useRef(0); // 单调序号：并发刷新（摄入收尾轮询 + 手动点击）只落地最新响应

  const refresh = useCallback(async () => {
    const seq = ++refreshSeq.current;
    setRefreshing(true);
    try {
      const [o, e, sk] = await Promise.all([getStatsOverview(), getStatsErrors(), getStatsSkipped()]);
      if (seq !== refreshSeq.current) return; // 已有更新的刷新在飞，丢弃过期响应
      setOv(o);
      setErrors(e.errors);
      setSkipped(sk.items);
      setErr("");
      setUpdatedAt(new Date());
      setErrPage(0); // 新清单回第一页：防清单缩容后页码悬空、扩容后视图停在旧页
      setSkipPage(0);
    } catch (e2) {
      if (seq !== refreshSeq.current) return;
      setErr(String(e2));
    } finally {
      if (seq === refreshSeq.current) setRefreshing(false);
    }
  }, []);

  // 进入 /stats 拉一次；离开即停（无后台轮询）
  useEffect(() => {
    if (active) refresh();
  }, [active, refresh]);

  // 摄入运行中才轮询进度（复用设置页 2s 模式），结束后最后刷新一次全量数据
  useEffect(() => {
    if (!active || !ov?.ingest.running) return;
    timer.current = setInterval(async () => {
      const ing = await ingestStatus().catch(() => null);  // sidecar 重启期静默等下轮
      if (!ing) return;
      if (!ing.running) {
        refresh();
      } else {
        setOv((s) => s && { ...s, ingest: ing });
      }
    }, 2000);
    return () => { if (timer.current) clearInterval(timer.current); };
  }, [active, ov?.ingest.running, refresh]);

  if (!active) return null;

  const f = ov?.files;
  // 覆盖率分母剔除「按策略不摄入」的文件——它们永远不会向量化，计入分母会让覆盖率永远差一截
  const ingestible = f ? Math.max(f.total_in_dir - f.skipped, 0) : 0;
  const coverage = f && ingestible > 0 ? Math.min(Math.round((f.vectorized / ingestible) * 100), 100) : null;
  const ing = ov?.ingest;

  // 两张清单的分页钳制（同一 helper，防两份复制漂移）
  const errV = clampSlice(errors, errPage);
  const skipV = clampSlice(skipped, skipPage);

  return (
    <div className="settings-page stats-page">
      <div className="stats-head">
        <h1>向量化统计</h1>
        <div className="stats-head-actions">
          {updatedAt && (
            <span className="settings-hint">
              更新于 {updatedAt.toLocaleTimeString("zh-CN", { hour12: false })}
            </span>
          )}
          <button onClick={refresh} disabled={refreshing}>
            {refreshing ? "刷新中…" : "刷新"}
          </button>
        </div>
      </div>

      {ov && !ov.watch.enabled && (
        <p className="notice">文件夹监控已关闭：新文件不会自动入库。可到设置页「③ 文件夹监控」重新开启。</p>
      )}
      {ov?.watch.enabled && ov.watch.running === false && ov.knowledge_dir && (
        <p className="notice">监控未在运行（可能刚关闭或目录未就绪）。</p>
      )}
      {ov?.needs_reindex && !ing?.running && (
        <p className="notice">向量模型已切换，旧向量不可用于检索。请到设置页点击「重建索引」。</p>
      )}
      {ov !== null && ov.missing_vectors > 0 && !ov.needs_reindex && (
        <p className="notice">检测到 {ov.missing_vectors} 个文件向量缺失（上次索引可能被中断），应用启动时已自动补齐，刷新可看到已向量化数增长；若长期不消失请到设置页重建索引。</p>
      )}
      {err && <p className="notice">{err}</p>}

      {ing?.running && (
        <section className="settings-section">
          <h2>正在索引</h2>
          <div className="stats-progress">
            <div className="stats-progress-bar"
              style={{ width: ing.total ? `${Math.round((ing.done / ing.total) * 100)}%` : "0%" }} />
          </div>
          {ing.paused ? (
            <p className="settings-hint">已暂停：向量服务不可用，恢复后自动从 {ing.done}/{ing.total} 处继续。</p>
          ) : (
            <p className="settings-hint">
              {ing.done}/{ing.total}　{ing.current}
              {ing.current_detail ? `　${ing.current_detail}` : ""}
            </p>
          )}
        </section>
      )}

      <section className="settings-section">
        <h2>文件概览{ov?.knowledge_dir ? <span className="settings-hint">　{ov.knowledge_dir}</span> : null}</h2>
        <div className="stats-grid">
          <div className="card stats-card">
            <div className="stats-num">{f?.total_in_dir ?? "—"}</div>
            <div className="card-meta">文件夹内可摄入文件</div>
          </div>
          <div className="card stats-card">
            <div className="stats-num">{f?.vectorized ?? "—"}{coverage !== null && <span className="stats-sub">（{coverage}%）</span>}</div>
            <div className="card-meta">已向量化</div>
          </div>
          <div className="card stats-card">
            <div className="stats-num">{f?.new_1d ?? "—"}</div>
            <div className="card-meta">1 天内新增</div>
          </div>
          <div className="card stats-card">
            <div className="stats-num">{f?.new_7d ?? "—"}</div>
            <div className="card-meta">7 天内新增</div>
          </div>
          <div className="card stats-card">
            <div className="stats-num">{f?.chunks ?? "—"}</div>
            <div className="card-meta">向量片段总数</div>
          </div>
        </div>
        {ov?.expiry && (
          <p className="settings-hint">
            过期清理：{ov.expiry.months > 0
              ? `保留 ${ov.expiry.label}（按修改日期，每次启动检查，移入回收站）`
              : "已关闭（永不过期）"}
            {ov.expiry.last_sweep && ov.expiry.last_sweep.deleted + ov.expiry.last_sweep.failed > 0 &&
              `；本次启动已清理 ${ov.expiry.last_sweep.deleted} 个` +
              (ov.expiry.last_sweep.failed > 0 ? `，失败 ${ov.expiry.last_sweep.failed} 个（见下方问题文件）` : "")}
          </p>
        )}
      </section>

      <section className="settings-section">
        <h2>向量接口{ov?.since ? <span className="settings-hint">　统计自 {fmtTs(ov.since)}（应用本次启动）</span> : null}</h2>
        {!ov?.emb ? (
          <p className="settings-hint">未配置向量 API。到设置页完成配置后此处展示延迟统计。</p>
        ) : (
          <table className="stats-table">
            <thead>
              <tr><th>调用类型</th><th>次数</th><th>条目数</th><th>平均延迟</th><th>最近延迟</th></tr>
            </thead>
            <tbody>
              <tr><td>文本摄入</td><td>{ov.emb.text.calls}</td><td>{ov.emb.text.items}</td>
                <td>{fmtMs(ov.emb.text.avg_ms)}</td><td>{fmtMs(ov.emb.text.last_ms)}</td></tr>
              <tr><td>图像摄入</td><td>{ov.emb.image.calls}</td><td>{ov.emb.image.items}</td>
                <td>{fmtMs(ov.emb.image.avg_ms)}</td><td>{fmtMs(ov.emb.image.last_ms)}</td></tr>
              <tr><td>查询编码</td><td>{ov.emb.query.calls}</td><td>{ov.emb.query.items}</td>
                <td>{fmtMs(ov.emb.query.avg_ms)}</td><td>{fmtMs(ov.emb.query.last_ms)}</td></tr>
              {ov.retrieve && (
                <tr><td>检索总耗时</td><td>{ov.retrieve.count}</td><td>—</td>
                  <td>{fmtMs(ov.retrieve.avg_ms)}</td><td>{fmtMs(ov.retrieve.last_ms)}</td></tr>
              )}
            </tbody>
          </table>
        )}
        {ov?.retrieve ? (
          <p className="settings-hint">
            检索总耗时为最近 {ov.retrieve.count} 次检索的端到端口径（编码+向量+关键词路，
            数据源检索日志{ov.retrieve.since ? `，统计自 ${fmtTs(ov.retrieve.since)}` : ""}）；
            「查询编码」仅是其中向量编码一步。
          </p>
        ) : null}
        {ov?.emb ? <p className="settings-hint">失败重试 {ov.emb_retries} 次（最终成功的调用不计入问题）</p> : null}
      </section>

      <section className="settings-section">
        <h2>问题文件 {errors && errors.length > 0 ? <span className="badge badge-required">{errors.length}</span> : null}</h2>
        {!errV.slice || errV.slice.length === 0 ? (
          <p className="settings-hint">暂无向量化问题。文件修复后重新摄入成功会自动从清单移除。</p>
        ) : (
          <>
            <table className="stats-table">
              <thead>
                <tr><th>文件</th><th>页码</th><th>阶段</th><th>问题</th><th>时间</th></tr>
              </thead>
              <tbody>
                {errV.slice.map((e) => (
                  <tr key={e.id}>
                    <td>{e.source}</td>
                    <td>{e.page ?? "整文件"}</td>
                    <td><span className={`badge badge-${e.stage}`}>{STAGE_LABEL[e.stage] || e.stage}</span></td>
                    <td className="stats-msg">{e.message}</td>
                    <td>{fmtTs(e.ts)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <Pager page={errV.page} pages={errV.pages} total={errors!.length} onChange={setErrPage} />
          </>
        )}
        {errors?.some((e) => e.stage === "expiry") && (
          <p className="settings-hint">
            「过期清理」失败的文件会在下次启动时自动重试；也可手动删除该文件，或移出知识文件夹后点「刷新」。
          </p>
        )}
        {errors?.some((e) => e.stage === "truncate") && (
          <p className="settings-hint">
            「截断」是策略行为不是故障：单文件图像编码限前 60 个（巨型扫描报告/图册防拖住索引队列），
            文本已全量入库，无需处理；确需完整图像检索可拆分文件后放入。
          </p>
        )}
      </section>

      {skipped && skipped.length > 0 && (
        <section className="settings-section">
          <h2>未摄入文件 <span className="badge">{skipped.length}</span></h2>
          <p className="settings-hint">
            以下文件按策略不摄入（不是问题、不会重试，也不计入覆盖率）；文件内容变化后会自动重新评估。
          </p>
          <table className="stats-table">
            <thead>
              <tr><th>文件</th><th>类别</th><th>说明</th><th>时间</th></tr>
            </thead>
            <tbody>
              {skipV.slice!.map((s) => (
                <tr key={s.path}>
                  <td>{s.source}</td>
                  <td><span className="badge">{SKIP_KIND[s.kind]?.label || s.kind}</span></td>
                  <td className="stats-msg">{s.detail}</td>
                  <td>{fmtTs(s.ts)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <Pager page={skipV.page} pages={skipV.pages} total={skipped.length} onChange={setSkipPage} />
          {[...new Set(skipped.map((s) => s.kind))].map((k) => SKIP_KIND[k] && (
            <p className="settings-hint" key={k}>· {SKIP_KIND[k].label}：{SKIP_KIND[k].hint}</p>
          ))}
        </section>
      )}
    </div>
  );
}

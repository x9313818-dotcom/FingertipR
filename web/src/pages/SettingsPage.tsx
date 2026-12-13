/** 设置页（桌面版专属）：知识文件夹 + 向量 API（必选，检索依赖）。
 * 首启未完成配置时以向导姿态展示（标题与按钮文案不同），之后是常设设置页。
 * api_key 回显为脱敏值（****xxxx），不改动则保存时后端保留原值。
 * 问答 2026-10-13 起正式下线（由本机智能体经 MCP 接入承担，见⑥区块）；
 * config.json 的 llm 段后端缺省保留旧值，不抹掉。
 */
import { useEffect, useRef, useState } from "react";
import {
  AgentInfo, AgentStatus, DesktopConfig, DirConfirm, EmbAdapterMeta, EmbConfig, ExpiryOption, ExpiryPreview, LogsInfo, Status,
  getAgentInfo, getAgentStatus, getConfig, getEmbAdapters, getExpiryPreview, getLogsInfo, getMeta, ingestStatus,
  pickFolder, putConfig, reindex, rescan, testAgent, testConnection, toggleAgent,
} from "../desktop";

const EMPTY_EMB: EmbConfig = { style: "embeddinggemma", base_url: "", api_key: "", model: "", dim: 0 };
const DEFAULT_WATCH = { enabled: true, debounce_s: 2.0 };
const DEFAULT_EXPIRY = { months: 0 };
// meta 接口不可用时的兜底选项（与后端 expiry.EXPIRY_ORDER 一致）
const FALLBACK_EXPIRY_OPTIONS: ExpiryOption[] = [
  { months: 3, label: "3个月" }, { months: 6, label: "6个月" }, { months: 12, label: "1年" },
  { months: 24, label: "2年" }, { months: 36, label: "3年" }, { months: 48, label: "4年" },
  { months: 60, label: "5年" }, { months: 0, label: "永不过期" },
];

export default function SettingsPage() {
  const [cfg, setCfg] = useState<DesktopConfig>({ knowledge_dir: "", emb: EMPTY_EMB, watch: DEFAULT_WATCH, log_dir: "", expiry: DEFAULT_EXPIRY });
  const [status, setStatus] = useState<Status | null>(null);
  const [logsInfo, setLogsInfo] = useState<LogsInfo | null>(null);
  const [expiryOptions, setExpiryOptions] = useState<ExpiryOption[]>(FALLBACK_EXPIRY_OPTIONS);
  const [expiryPreview, setExpiryPreview] = useState<ExpiryPreview | null>(null);
  const [toast, setToast] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [adapters, setAdapters] = useState<EmbAdapterMeta[]>([]);
  const [pendingSwitch, setPendingSwitch] = useState(false);
  const [dirConfirm, setDirConfirm] = useState<DirConfirm | null>(null);  // 换目录二次确认（防误选清库）
  // ⑥ 智能体接入
  const [agentInfo, setAgentInfo] = useState<AgentInfo | null>(null);
  const [agentStatus, setAgentStatus] = useState<AgentStatus | null>(null);
  const [agentBusy, setAgentBusy] = useState<"" | "toggle" | "test">("");
  const [cmdCopied, setCmdCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setInterval> | null>(null);
  const savedEmb = useRef<EmbConfig | null>(null);  // 已保存的向量配置（取消切换时回滚用）
  // 本轮保存中目录确认已通过：双确认场景（换目录+切模型）下确认模型时回传给后端，
  // 防 dir 决策树重跑再弹 dir_confirm（2026-10-16 审查 P1-②：flag 丢失致确认循环）
  const dirConfirmed = useRef(false);
  const wizard = status ? !status.emb_configured : false;

  useEffect(() => {
    getEmbAdapters().then(({ adapters }) => setAdapters(adapters)).catch(() => {});
    getLogsInfo().then(setLogsInfo).catch(() => {});
    getMeta().then((m) => setExpiryOptions(m.expiry_options)).catch(() => {});
    getConfig().then(({ config, status }) => {
      const emb = config.emb || EMPTY_EMB;
      savedEmb.current = emb;
      setCfg({
        knowledge_dir: config.knowledge_dir,
        emb,
        watch: config.watch || DEFAULT_WATCH,
        log_dir: config.log_dir || "",
        expiry: config.expiry || DEFAULT_EXPIRY,
      });
      setStatus(status);
    }).catch((e) => notify(String(e), "err"));
    refreshAgent();
  }, []);

  // ⑥ 智能体接入：信息与状态分开拉（info 基本不变，status 含最近调用）
  const refreshAgent = () => {
    getAgentInfo().then(setAgentInfo).catch(() => {});
    getAgentStatus().then(setAgentStatus).catch(() => {});
  };

  // 过期清理预览：保留周期变化时重新拉取（服务端只 scandir 不读文件，毫秒级）
  const expiryMonths = cfg.expiry?.months ?? 0;
  useEffect(() => {
    if (expiryMonths <= 0) { setExpiryPreview(null); return; }
    getExpiryPreview(expiryMonths).then(setExpiryPreview).catch(() => setExpiryPreview(null));
  }, [expiryMonths]);

  // 成功提示 5 秒自动消失；错误提示常驻，手动关闭
  useEffect(() => {
    if (toast?.kind !== "ok") return;
    const t = setTimeout(() => setToast(null), 5000);
    return () => clearTimeout(t);
  }, [toast]);

  const notify = (text: string, kind: "ok" | "err" = "ok") => setToast({ text, kind });

  // 索引进度轮询（运行中才轮询）
  useEffect(() => {
    if (!status?.ingest.running) return;
    timer.current = setInterval(async () => {
      const ing = await ingestStatus().catch(() => null);  // sidecar 重启期静默等下轮
      if (!ing) return;
      setStatus((s) => s && { ...s, ingest: ing });
    }, 2000);
    return () => { if (timer.current) clearInterval(timer.current); };
  }, [status?.ingest.running]);

  const setEmb = (k: keyof EmbConfig, v: string | number) =>
    setCfg((c) => ({ ...c, emb: { ...(c.emb || EMPTY_EMB), [k]: v } }));

  const adapterMeta = adapters.find((a) => a.style === cfg.emb?.style);
  const addrDefault = adapterMeta?.fields.find((f) => f.key === "base_url")?.default;
  const addrAutoFilled = !!addrDefault && cfg.emb?.base_url === addrDefault;

  // 切换模型：字段按新适配器 META 重置为默认值（密钥清空——不同厂商不通用）
  const onAdapterChange = (style: string) => {
    const meta = adapters.find((a) => a.style === style);
    const emb: EmbConfig = { style, base_url: "", api_key: "", model: "", dim: 0 };
    meta?.fields.forEach((f) => {
      if (f.default !== undefined) (emb as any)[f.key] = f.default;
    });
    setCfg((c) => ({ ...c, emb }));
  };

  const onPickFolder = async () => {
    const dir = await pickFolder();
    if (dir) setCfg((c) => ({ ...c, knowledge_dir: dir }));
  };

  const onPickLogFolder = async () => {
    const dir = await pickFolder();
    if (dir) setCfg((c) => ({ ...c, log_dir: dir }));
  };

  const onTest = async () => {
    setBusy(true); setTesting(true);
    try {
      const r = await testConnection({ emb: cfg.emb! });
      const res = r.emb;
      if (res.ok) {
        // 连上了但维度与索引不一致（服务端模型被换/未加载）→ 同样明说，不只报成功
        const dimNote = status?.emb_dim && res.text_dim !== status.emb_dim
          ? `；警告：与索引维度 ${status.emb_dim} 不一致，检索向量路不可用，如确认更换模型请保存后重建索引` : "";
        notify(`向量模型连接成功（维度 ${res.text_dim}，延迟 ${res.latency_s}s）${dimNote}`,
               dimNote ? "err" : undefined);
      } else {
        notify(`连接失败：${res.detail || "未知错误"}`, "err");
      }
    } catch (e) { notify(String(e), "err"); }
    setBusy(false); setTesting(false);
  };

  const onSave = async () => {
    if (!cfg.knowledge_dir) { notify("请先选择知识文件夹", "err"); return; }
    if (!cfg.emb?.base_url) { notify("请填写向量 API 地址（检索能力依赖它）", "err"); return; }
    // 是否切了模型由后端比对指纹判定（model_confirm 确认流），前端不重复算法
    await doSave(false);
  };

  const doSave = async (autoReindex: boolean, confirmDirSwitch = false, confirmModelSwitch = false) => {
    setBusy(true);
    try {
      const r = await putConfig({
        ...cfg,
        ...(confirmDirSwitch ? { confirm_dir_switch: true } : {}),
        ...(confirmModelSwitch ? { confirm_model_switch: true } : {}),
      });
      if (r.dir_confirm) {  // 新目录与现有索引几乎无重叠：不落盘，弹窗确认
        setDirConfirm(r.dir_confirm);
        setBusy(false);
        return;
      }
      if (r.model_confirm) {  // 模型指纹变更且库非空：不落盘，弹窗确认（向量不可跨模型复用）
        setPendingSwitch(true);
        setBusy(false);
        return;
      }
      setStatus(r.status);
      savedEmb.current = cfg.emb;
      dirConfirmed.current = false;  // 本轮确认集合已消费，下一轮重新累计
      getLogsInfo().then(setLogsInfo).catch(() => {});  // 日志目录可能已切换，刷新占用显示
      if (autoReindex) {
        await reindex();  // 确认切换后立即重建，进度由下方轮询展示
        const s = await getConfig();
        setStatus(s.status);
        notify("已切换模型，正在重建向量索引（内容未变的片段走缓存，切回原模型不再消耗 API）。");
        return;
      }
      const ds = r.dir_summary;
      notify(ds && (ds.remapped || ds.removed)
        // 换目录走了同库识别：remap 零重摄入，向用户说人话汇报
        ? `已保存。识别为原知识库${ds.switched ? "整体更换" : "搬迁/调整"}：`
          + `${ds.remapped} 个文件路径已更新（无需重新索引）`
          + `${ds.removed ? `，${ds.removed} 个已消失文件的索引被移除` : ""}`
          + `${ds.new ? `，${ds.new} 个新文件开始索引` : ""}。`
        : r.status.needs_reindex
          ? "已保存。向量模型已变更，请点「重建索引」。"
          : "已保存。配置即时生效。");
      if (!r.status.ingest.running && r.status.chunks === 0) {
        await rescan();  // 首次保存自动开始索引
        const s = await getConfig();  // 刷新 status 让进度轮询启动
        setStatus(s.status);
      }
    } catch (e) { notify(String(e), "err"); }
    setBusy(false);
  };

  const onCancelDirSwitch = () => {
    setDirConfirm(null);
    // 回滚到已保存的目录（dir_confirm 时后端未落盘，status.knowledge_dir 仍是旧值）
    if (status) setCfg((c) => ({ ...c, knowledge_dir: status.knowledge_dir }));
  };

  const onConfirmDirSwitch = async () => {
    setDirConfirm(null);
    dirConfirmed.current = true;  // 记住本轮目录已确认：后续同轮的模型确认重发须带上
    await doSave(false, true);
  };

  const onCancelSwitch = () => {
    setPendingSwitch(false);
    dirConfirmed.current = false;
    if (savedEmb.current) setCfg((c) => ({ ...c, emb: savedEmb.current }));  // 回滚到已保存模型
  };

  const onConfirmSwitch = async () => {
    setPendingSwitch(false);
    // 同轮目录确认已通过的回传 confirm_dir_switch——后端 dir 决策树重跑时不再弹窗
    await doSave(true, dirConfirmed.current, true);
    dirConfirmed.current = false;
  };

  const ingesting = !!status?.ingest.running;

  // ---------- ⑥ 智能体接入 ----------

  const onToggleAgent = async (enabled: boolean) => {
    setAgentBusy("toggle");
    try {
      await toggleAgent(enabled);  // 专用端点即时生效，不被本页未保存编辑牵连
      refreshAgent();
      notify(enabled
        ? "已开启智能体接入。把下方提示词发给你的智能体即可完成接入。"
        : "已关闭智能体接入。正在对话中的智能体将在下次调用时收到提示。");
    } catch (e) { notify(String(e), "err"); }
    setAgentBusy("");
  };

  const onTestAgent = async () => {
    setAgentBusy("test");
    try {
      const r = await testAgent();
      if (r.ok) {
        const size = r.files !== undefined ? `，索引 ${r.files} 个文件 / ${r.chunks} 个片段` : "";
        notify(`服务正常（响应 ${r.latency_s}s，${r.tools?.length ?? 0} 个工具可用${size}）。`);
      } else {
        notify(`服务自检失败：${r.detail || "未知错误"}`, "err");
      }
      refreshAgent();
    } catch (e) { notify(String(e), "err"); }
    setAgentBusy("");
  };

  const onCopyCmd = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCmdCopied(true);
      setTimeout(() => setCmdCopied(false), 2000);
    } catch { /* 剪贴板不可用时文本框可手选复制 */ }
  };

  /** 相对时间（状态行「最近调用：3 分钟前」） */
  const agoText = (ts: number) => {
    const s = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (s < 60) return "刚刚";
    if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
    if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
    return `${Math.floor(s / 86400)} 天前`;
  };

  // 重扫/重建后立即刷新 status：ingest.running 变 true 才会启动上方进度轮询
  const onRescan = async () => {
    setBusy(true);
    try {
      await rescan();
      const { status } = await getConfig();
      setStatus(status);
      notify("已开始全量扫描，进度见上方。「统计」页可查看完整进度与结果。");
    } catch (e) { notify(String(e), "err"); }
    setBusy(false);
  };

  const onReindex = async () => {
    setBusy(true);
    try {
      await reindex();
      const { status } = await getConfig();
      setStatus(status);
      notify("已开始重建索引（内容未变的片段走缓存，不会重复消耗向量 API）。");
    } catch (e) { notify(String(e), "err"); }
    setBusy(false);
  };

  return (
    <div className="settings-page">
      <h1>{wizard ? "欢迎使用 FingertipR — 首次配置" : "设置"}</h1>
      {wizard && <p className="settings-intro">完成两步即可开始检索：选择知识文件夹 + 配置向量 API。</p>}

      <section className="settings-section">
        <h2>① 知识文件夹 <span className="badge badge-required">必选</span></h2>
        <div className="settings-row">
          <input value={cfg.knowledge_dir} onChange={(e) => setCfg((c) => ({ ...c, knowledge_dir: e.target.value }))}
            placeholder="要向量化检索的文件夹路径" />
          <button onClick={onPickFolder}>选择文件夹…</button>
        </div>
        {status && status.files > 0 && (
          <p className="settings-hint">已索引 {status.files} 个文件 / {status.chunks} 个片段</p>
        )}
      </section>

      <section className="settings-section">
        <h2>② 向量模型 <span className="badge badge-required">必选（检索依赖）</span></h2>
        <div className="settings-row">
          <label>模型</label>
          <select value={cfg.emb?.style} onChange={(e) => onAdapterChange(e.target.value)}>
            {adapters.map((a) => <option key={a.style} value={a.style}>{a.label}</option>)}
            {/* 元数据未加载或配置含未知风格时的兜底选项 */}
            {cfg.emb && !adapterMeta && <option value={cfg.emb.style}>{cfg.emb.style}</option>}
          </select>
        </div>
        {adapterMeta?.fields.map((f) => (
          <div className="settings-row" key={f.key}>
            <label>{f.label}</label>
            {f.type === "select" ? (
              <select value={cfg.emb?.dim || 0} onChange={(e) => setEmb("dim", Number(e.target.value))}>
                {f.options?.map((o) => <option key={o} value={o}>{o}</option>)}
              </select>
            ) : (
              <input type={f.type} value={(cfg.emb?.[f.key] as string) || ""}
                placeholder={f.placeholder}
                onChange={(e) => setEmb(f.key, e.target.value)} />
            )}
          </div>
        ))}
        {addrAutoFilled && (
          <p className="settings-hint">地址已按该模型默认自动填写，一般无需修改；自建或代理部署时才需要改。</p>
        )}
        {adapterMeta?.notes && <p className="settings-hint">{adapterMeta.notes}</p>}
        <div className="settings-row">
          <button disabled={busy || !cfg.emb?.base_url} onClick={onTest}>
            {testing ? "测试中…" : "测试连接"}
          </button>
        </div>
      </section>

      <section className="settings-section">
        <h2>
          ③ 文件夹监控
          <label className="settings-toggle">
            <input type="checkbox" checked={cfg.watch?.enabled ?? true}
              onChange={(e) => setCfg((c) => ({ ...c, watch: { ...(c.watch || DEFAULT_WATCH), enabled: e.target.checked } }))} />
            启用监控
          </label>
        </h2>
        <p className="settings-hint">
          监控开启时，文件夹内的新增/修改/删除会自动同步到索引。当前监控目录：{status?.knowledge_dir || "未配置"}
          {status?.watch && (status.watch.running ? "（运行中）" : "（未运行——保存配置后生效）")}
        </p>
        <div className="settings-row">
          <label>写入等待</label>
          <select value={cfg.watch?.debounce_s ?? 2}
            onChange={(e) => setCfg((c) => ({ ...c, watch: { ...(c.watch || DEFAULT_WATCH), debounce_s: Number(e.target.value) } }))}>
            <option value={1}>1 秒（最灵敏）</option>
            <option value={2}>2 秒（默认）</option>
            <option value={5}>5 秒</option>
            <option value={10}>10 秒</option>
            <option value={30}>30 秒（大文件批量拷贝时推荐）</option>
          </select>
        </div>
        <p className="settings-hint">文件写入稳定后才摄入，避免半成品入库。扫描基于修改时间快速跳过未变更文件。</p>
        <div className="settings-row">
          <button disabled={busy || ingesting || !status?.emb_configured} onClick={onRescan}>
            立即全量扫描
          </button>
          <button className={status?.needs_reindex ? "primary" : ""}
            disabled={busy || ingesting || !status?.emb_configured || !status || status.chunks === 0}
            onClick={onReindex}
            title="清空向量后重新摄入（内容未变的片段走缓存）">
            {status?.needs_reindex ? "重建索引（向量模型已变更）" : "重新全量向量化"}
          </button>
        </div>
        {ingesting && (
          <p className="settings-hint">索引中 {status!.ingest.done}/{status!.ingest.total}：{status!.ingest.current}…</p>
        )}
      </section>

      <section className="settings-section">
        <h2>④ 过期清理</h2>
        <div className="settings-row">
          <label>保留周期</label>
          <select value={expiryMonths}
            onChange={(e) => setCfg((c) => ({ ...c, expiry: { months: Number(e.target.value) } }))}>
            {expiryOptions.map((o) => <option key={o.months} value={o.months}>{o.label}</option>)}
          </select>
        </div>
        <p className="settings-hint">
          按文件修改日期判定，每次启动时检查；过期文件移入回收站（可恢复），清理失败的文件会列在「统计」页并于下次启动自动重试。
        </p>
        {expiryMonths > 0 && expiryPreview && expiryPreview.count > 0 && (
          <p className="settings-hint">
            按当前设置，下次启动将清理 {expiryPreview.count} 个文件
            （如：{expiryPreview.samples.join("、")}{expiryPreview.count > expiryPreview.samples.length ? " 等" : ""}）。
          </p>
        )}
        {expiryMonths > 0 && expiryPreview && expiryPreview.count === 0 && (
          <p className="settings-hint">当前没有超过保留周期的文件。</p>
        )}
      </section>

      {!wizard && (
        <section className="settings-section">
          <h2>⑤ 日志</h2>
          <div className="settings-row">
            <input value={cfg.log_dir || ""}
              onChange={(e) => setCfg((c) => ({ ...c, log_dir: e.target.value }))}
              placeholder={logsInfo ? `默认：${logsInfo.dir}` : "默认：数据目录 logs/"} />
            <button onClick={onPickLogFolder}>选择文件夹…</button>
          </div>
          {logsInfo && (
            <p className="settings-hint">
              当前占用 {logsInfo.size_mb} MB。保留最近 {logsInfo.retain_hours} 小时的日志
              （启动时自动清理），单文件超过 10 MB 截断保留最新。
            </p>
          )}
        </section>
      )}

      {!wizard && (
        <section className="settings-section">
          <h2>
            ⑥ 智能体接入（MCP）
            <label className="settings-toggle">
              <input type="checkbox" checked={agentInfo?.enabled ?? false}
                disabled={agentBusy === "toggle" || agentInfo === null}
                onChange={(e) => onToggleAgent(e.target.checked)} />
              允许本机智能体接入
            </label>
          </h2>
          <p className="settings-hint">
            开启后，本机智能体可以检索你的知识库（只读——文件与索引仍只由本应用维护）。
          </p>
          {agentInfo?.enabled && (<>
            <div className="settings-row" style={{ alignItems: "flex-start" }}>
              <textarea readOnly rows={10} value={agentInfo.install_prompt}
                style={{ flex: 1, resize: "vertical", fontFamily: "inherit" }}
                onFocus={(e) => e.target.select()} />
              <button onClick={() => onCopyCmd(agentInfo.install_prompt)}>
                {cmdCopied ? "已复制" : "复制"}
              </button>
            </div>
            <p className="settings-hint">
              把这段提示词发给你的智能体（Claude Code 等），它会自己完成注册与验证。
            </p>
            <div className="settings-row">
              <button disabled={agentBusy !== ""} onClick={onTestAgent}>
                {agentBusy === "test" ? "自检中…" : "测试服务状态"}
              </button>
            </div>
            <p className="settings-hint">
              {agentStatus?.last_call_at
                ? `最近调用：${agoText(agentStatus.last_call_at)}${agentStatus.last_tool ? `（${agentStatus.last_tool}）` : ""} · 今日 ${agentStatus.calls_today} 次`
                : "暂无调用。"}
            </p>
            <p className="settings-hint">
              不再需要时：让智能体移除 jiansuo 的 MCP 注册，并关闭上方开关。
            </p>
          </>)}
        </section>
      )}

      <div className="settings-actions">
        <button className="primary" disabled={busy} onClick={onSave}>保存配置</button>
      </div>

      {toast && (
        <div className={`toast toast-${toast.kind}`}>
          {toast.text}
          <button className="toast-close" onClick={() => setToast(null)}>×</button>
        </div>
      )}

      {dirConfirm && (
        <div className="modal-mask">
          <div className="modal-card">
            <h3>{dirConfirm.exists ? "新文件夹与现有索引几乎无重叠" : "指定的文件夹不存在"}</h3>
            <p>
              {dirConfirm.exists
                ? <>按文件内容比对：现有 {dirConfirm.indexed} 个索引文件中仅 {dirConfirm.matched} 个
                  能在新文件夹中找到。继续将移除 {dirConfirm.missing} 个文件的索引
                  {dirConfirm.new > 0 && `，并把新文件夹中 ${dirConfirm.new} 个文件重新向量化（消耗向量 API）`}。
                  如果是误选文件夹，请取消。</>
                : <>继续将创建空文件夹「{cfg.knowledge_dir}」，现有 {dirConfirm.indexed} 个文件的索引
                  将全部移除。如果原文件夹只是被移动/改名，请取消后改选原文件夹——
                  内容相同的文件会自动识别，无需重新索引。</>}
            </p>
            <div className="modal-actions">
              <button onClick={onCancelDirSwitch}>取消</button>
              <button className="primary" disabled={busy} onClick={onConfirmDirSwitch}>确认切换</button>
            </div>
          </div>
        </div>
      )}

      {pendingSwitch && (
        <div className="modal-mask">
          <div className="modal-card">
            <h3>切换向量模型为「{adapterMeta?.label || cfg.emb?.style}」？</h3>
            <p>
              不同模型的向量空间互不兼容：现有 {status?.chunks} 个片段的向量将清空，
              全部内容需用新模型重新向量化一次。文件、缩略图、页图不受影响。
              之后切回原模型时内容缓存仍命中，不会重复消耗向量 API。
            </p>
            <div className="modal-actions">
              <button onClick={onCancelSwitch}>取消</button>
              <button className="primary" disabled={busy} onClick={onConfirmSwitch}>确认切换并重建</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

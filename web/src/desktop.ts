/** 桌面版（FingertipR Electron）检测与配置 API。浏览器版无 window.jiansuo，全部功能隐藏。 */

export const isDesktop = typeof (window as any).jiansuo !== "undefined";

export async function pickFolder(): Promise<string | null> {
  return (window as any).jiansuo?.pickFolder() ?? null;
}

export interface EmbConfig {
  style: string;  // 适配器注册表 key（wemm/qwen3vl/...），新增适配器前端零改动
  base_url: string;
  api_key: string;
  model: string;
  dim: number;
}

/** 设置页向量模型表单的渲染元数据（后端 GET /api/config/emb-adapters 下发）。 */
export interface EmbFieldMeta {
  key: "base_url" | "api_key" | "model" | "dim";
  label: string;
  type: "text" | "password" | "select";
  required?: boolean;
  default?: string | number;
  placeholder?: string;
  options?: number[];
}

export interface EmbAdapterMeta {
  style: string;
  label: string;
  fields: EmbFieldMeta[];
  notes?: string;
}

export interface WatchConfig {
  enabled: boolean;
  debounce_s: number;
}

export interface ExpiryConfig {
  months: number;  // 保留周期（月）；0 = 永不过期
}

export interface DesktopConfig {
  knowledge_dir: string;
  emb: EmbConfig | null;
  watch?: WatchConfig;
  log_dir?: string;  // 空串 = 默认 <数据目录>/logs
  expiry?: ExpiryConfig;
  agent?: AgentConfig;
  confirm_dir_switch?: boolean;  // 换目录确认弹窗通过后重发置 true（防误选清库）
}

/* ---------- 过期清理 ---------- */

export interface ExpiryOption {
  months: number;
  label: string;
}

export interface ExpirySweep {
  deleted: number;
  failed: number;
  at: string;
}

export interface ExpiryPreview {
  count: number;
  samples: string[];
  total_bytes: number;
}

export async function getMeta(): Promise<{ supported_exts: string[]; expiry_options: ExpiryOption[] }> {
  const r = await fetch("/api/meta");
  if (!r.ok) throw new Error("读取元数据失败");
  return r.json();
}

export async function getExpiryPreview(months: number): Promise<ExpiryPreview> {
  const r = await fetch(`/api/expiry/preview?months=${months}`);
  if (!r.ok) throw new Error("读取过期预览失败");
  return r.json();
}

export async function getExpiryLast(): Promise<{ last: ExpirySweep | null }> {
  const r = await fetch("/api/expiry/last");
  if (!r.ok) throw new Error("读取清理结果失败");
  return r.json();
}

export interface LogsInfo {
  dir: string;
  size_mb: number;
  retain_hours: number;
}

export async function getLogsInfo(): Promise<LogsInfo> {
  const r = await fetch("/api/logs/info");
  if (!r.ok) throw new Error("读取日志信息失败");
  return r.json();
}

export interface Status {
  emb_configured: boolean;
  knowledge_dir: string;
  files: number;
  chunks: number;
  emb_dim: number | null;
  emb_fingerprint: string;
  needs_reindex: boolean;
  root_missing?: boolean;  // 知识目录失效（被改名/移走/盘未挂载），索引保留只读
  emb_dim_mismatch?: { index_dim: number; server_dim: number } | null;  // 服务端维度≠索引维度（向量路不可用）
  emb_down?: { since: number } | null;  // 向量服务熔断打开：摄入暂停、后台探测恢复中
  ingest: {
    running: boolean; total: number; done: number; current: string;
    current_detail?: string;  // 文件内进度（如「文本编码 2/9」「渲染页图」）
    paused?: boolean;  // 熔断打开：扫描循环暂停等待服务恢复
  };
  watch?: { enabled: boolean; debounce_s: number; running: boolean };
}

// ---------- 向量化统计（统计页） ----------

export interface EmbBucket {
  calls: number;
  items: number;
  avg_ms: number;
  last_ms: number;
}

/** 检索端到端总耗时（retrieve-log 尾部聚合；emb.query 只是查询编码一步，口径不同） */
export interface RetrieveStats {
  count: number;
  avg_ms: number;
  last_ms: number;
  since: string | null;
}

export interface StatsOverview {
  since: string | null;
  emb: { text: EmbBucket; image: EmbBucket; query: EmbBucket } | null;
  emb_retries: number;
  retrieve: RetrieveStats | null;
  files: { total_in_dir: number; vectorized: number; skipped: number; new_1d: number; new_7d: number; chunks: number };
  watch: { enabled: boolean; debounce_s: number; running: boolean };
  knowledge_dir: string;
  ingest: Status["ingest"];
  needs_reindex: boolean;
  missing_vectors: number;
  expiry: { months: number; label: string; last_sweep: ExpirySweep | null };
}

export interface IngestError {
  id: number;
  file_hash: string | null;
  source: string;
  page: number | null;
  stage: "load" | "render" | "decode" | "embed" | "expiry" | "truncate";  // truncate=图像编码 60 个上限的策略截断（非故障）
  message: string;
  ts: string;
}

export async function getStatsOverview(): Promise<StatsOverview> {
  const r = await fetch("/api/stats/overview");
  if (!r.ok) throw new Error("读取统计失败");
  return r.json();
}

export async function getStatsErrors(limit = 200): Promise<{ errors: IngestError[] }> {
  const r = await fetch(`/api/stats/errors?limit=${limit}`);
  if (!r.ok) throw new Error("读取问题清单失败");
  return r.json();
}

/** 未摄入文件（按策略不处理，不是问题）：超大/格式不支持/损坏/编码被拒。 */
export interface SkippedItem {
  path: string;
  source: string;
  kind: "oversized" | "unsupported" | "corrupt" | "permanent";
  detail: string;
  size: number | null;
  ts: string;
}

export async function getStatsSkipped(): Promise<{ items: SkippedItem[] }> {
  const r = await fetch("/api/stats/skipped");
  if (!r.ok) throw new Error("读取未摄入清单失败");
  return r.json();
}


export async function getConfig(): Promise<{ config: DesktopConfig; status: Status }> {
  const r = await fetch("/api/config");
  if (!r.ok) throw new Error("读取配置失败");
  return r.json();
}

export async function getEmbAdapters(): Promise<{ adapters: EmbAdapterMeta[] }> {
  const r = await fetch("/api/config/emb-adapters");
  if (!r.ok) throw new Error("读取向量模型列表失败");
  return r.json();
}

/** 换目录需二次确认（新目录与现有索引几乎无重叠/不存在）：PUT 不落盘，确认后带
 *  confirm_dir_switch 重发。计数均按文件内容 hash 比对得出。 */
export interface DirConfirm {
  exists: boolean;  // 新目录是否存在（false = 确认后将建空目录并清空现有索引）
  indexed: number;
  matched: number;
  new: number;
  missing: number;
}

/** 换目录自动执行摘要（同库搬迁/增补场景）：remap 零重摄入改路径，removed 级联清索引 */
export interface DirSummary {
  remapped: number;
  removed: number;
  new: number;
  switched?: boolean;  // 确认放行的整体换库
}

/** 切向量模型需二次确认（指纹变更且库非空）：PUT 不落盘，确认后带 confirm_model_switch
 *  重发。指纹比对只在后端一份实现（含 dim 归一/FP_TAG），前端不重复算法防双端漂移。 */
export interface ModelConfirm {
  style: string;  // 新模型适配器 style（弹窗标题展示用）
}

export async function putConfig(
  cfg: DesktopConfig & { confirm_dir_switch?: boolean; confirm_model_switch?: boolean },
): Promise<{ status: Status; dir_confirm?: DirConfirm; model_confirm?: ModelConfirm; dir_summary?: DirSummary | null }> {
  const r = await fetch("/api/config", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(cfg),
  });
  if (!r.ok) throw new Error((await r.json()).detail || "保存失败");
  return r.json();
}

export async function testConnection(part: { emb?: EmbConfig }): Promise<Record<string, any>> {
  const r = await fetch("/api/config/test", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(part),
  });
  return r.json();
}

export async function rescan(): Promise<void> {
  const r = await fetch("/api/ingest/rescan", { method: "POST" });
  // 409（heal/重建持锁）/503（熔断）必须浮出，不能当成功报「已开始」（2026-10-16 审查 P2-②）
  if (!r.ok) throw new Error((await r.json()).detail || "扫描启动失败");
}

export async function reindex(): Promise<void> {
  const r = await fetch("/api/ingest/reindex", { method: "POST" });
  if (!r.ok) throw new Error((await r.json()).detail || "重建启动失败");
}

export async function ingestStatus(): Promise<Status["ingest"]> {
  const r = await fetch("/api/ingest/status");
  return r.json();
}

/* ---------- 智能体接入（MCP） ---------- */

export interface AgentConfig {
  enabled: boolean;  // 总开关：关 = 不落 runtime.json + MCP 工具调用返回引导文案
}

export interface AgentInfo {
  enabled: boolean;
  mode: "frozen" | "dev";
  install_prompt: string;  // 后端拼好的安装提示词（注册命令 + SKILL.md 全文 + 验证步骤），发给智能体即可
}

export interface AgentStatus {
  enabled: boolean;
  last_call_at: number | null;  // unix 时间戳（秒）
  last_tool: string;
  calls_today: number;
}

export async function getAgentInfo(): Promise<AgentInfo> {
  const r = await fetch("/api/agent/info");
  if (!r.ok) throw new Error("读取智能体接入信息失败");
  return r.json();
}

export async function getAgentStatus(): Promise<AgentStatus> {
  const r = await fetch("/api/agent/status");
  if (!r.ok) throw new Error("读取智能体接入状态失败");
  return r.json();
}

export async function testAgent(): Promise<{ ok: boolean; latency_s?: number; tools?: string[]; files?: number; chunks?: number; detail?: string }> {
  const r = await fetch("/api/agent/test", { method: "POST" });
  if (!r.ok) throw new Error((await r.json()).detail || "测试失败");
  return r.json();
}

/** ⑥区块开关：只动 agent 段即时生效（不走全量 PUT，不被未保存编辑牵连） */
export async function toggleAgent(enabled: boolean): Promise<{ ok: boolean; enabled: boolean }> {
  const r = await fetch("/api/agent/toggle", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
  if (!r.ok) throw new Error((await r.json()).detail || "开关切换失败");
  return r.json();
}

/** API 客户端：全部请求同源 /api/*，由 sidecar 托管（桌面态由 Electron 注入 X-JianSuo-Token 头） */
export interface Hit {
  chunk_id: string;
  page: number | null;
  score: number | null; // 关键词路命中无向量分数
  modality: "text" | "image" | null; // null = 关键词路命中缺 chunk_meta 的 chunk（归文本路，见后端注释）
  text: string;
  page_img_path: string | null;
  keyword?: boolean;
  matched_terms?: string[];
}

export interface Card {
  file_hash: string;
  source: string;
  thumb_path: string | null;
  best_score: number; // 全模态最佳分（「全部」tab 展示/排序用；文图尺度不同，分模态比较用下两个字段）
  text_score: number | null; // 文本路最佳分（无文本命中为 null；关键词命中无向量分不计入）
  image_score: number | null; // 图像路最佳分（无图像命中为 null）
  has_text_hit: boolean;
  keyword_hit: boolean; // 含关键词精确命中：向量路无强命中时置顶，否则仅小分倾斜（专名/型号兜底）
  weak: boolean; // 文本命中且 text_score < 阈值：弱相关，界面降权展示
  hits: Hit[];
}

export interface SearchResult {
  cards: Card[];
  no_exact_match: boolean; // 所有查询词在全库无子串命中：结果仅为语义相近
  vector_strong: boolean; // 有文本卡达到强命中阈值：关键词命中降级为加分项（文/图 tab 排序用）
  kw_bonus: number; // 后端 KW_BONUS 随响应下发：向量路可信时关键词命中的排序倾斜分
}

export async function search(
  query: string,
  imageB64: string | null,
): Promise<SearchResult> {
  const r = await fetch("/api/search", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      query: query || null,
      image_b64: imageB64,
      top_k: 12,
      image_k: 8, // 图像 tab 是一等浏览入口，4 条太薄
    }),
  });
  if (!r.ok) throw new Error(`检索失败: ${r.status}`);
  const d = await r.json();
  return {
    cards: d.cards,
    no_exact_match: d.no_exact_match,
    vector_strong: d.vector_strong,
    kw_bonus: d.kw_bonus ?? 0,
  };
}

/** reveal=true：打开所在目录并选中文件（浏览同目录关联文档）；false：打开文件本身 */
export async function openOriginal(fileHash: string, reveal = false): Promise<void> {
  const r = await fetch("/api/open", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ file_hash: fileHash, reveal }),
  });
  if (!r.ok) throw new Error((await r.json()).detail || "打开失败");
}

export const thumbUrl = (fh: string) => `/api/thumb/${fh}`;
export const pageUrl = (fh: string, page: number) => `/api/page/${fh}/${page}`;

export interface ChunkDetail {
  chunk_id: string;
  source: string;
  page: number | null;
  file_hash: string;
  text: string;
  parent_text: string | null;
}

export async function getChunk(chunkId: string): Promise<ChunkDetail> {
  const r = await fetch(`/api/chunk/${encodeURIComponent(chunkId)}`);
  if (!r.ok) throw new Error("chunk 不存在");
  return r.json();
}

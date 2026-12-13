import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Card, Hit, openOriginal, pageUrl, search, thumbUrl,
} from "../api";
import { getMeta, isDesktop } from "../desktop";

/** 把 File 读成纯 base64（去掉 data: 前缀） */
function fileToB64(f: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve((r.result as string).split(",")[1]);
    r.onerror = reject;
    r.readAsDataURL(f);
  });
}

/** 摘要中高亮 query 词（整句 + 空格分词 ≥2 字） */
function highlight(text: string, query: string) {
  const terms = [query, ...query.split(/\s+/)].filter((t) => t.length >= 2);
  if (!terms.length) return text;
  const re = new RegExp(
    `(${terms.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`,
    "gi",
  );
  return text.split(re).map((part, i) =>
    i % 2 === 1 ? <mark key={i}>{part}</mark> : part,
  );
}

function extIcon(source: string) {
  const ext = source.split(".").pop()?.toLowerCase() || "";
  const map: Record<string, string> = {
    md: "📝", pdf: "📕", docx: "📘", doc: "📘", xlsx: "📊", xls: "📊",
    pptx: "📙", ppt: "📙", png: "🖼️", jpg: "🖼️", jpeg: "🖼️", webp: "🖼️",
  };
  return map[ext] || "📄";
}

/** tab 按召回模态分：文本路（向量文本+关键词）与图像路（渲染页图/纯图片的
 *  图像向量）彻底分开——检索的目的是相关内容而非文件类型；文图分数尺度不同，分 tab 后各按各的
 *  尺度排序，文本分永远压图像分的问题天然消失。同一文件可同时出现在两个 tab。 */
type TabKey = "text" | "image" | "all";

const TABS: { key: TabKey; label: string }[] = [
  { key: "text", label: "文本" },
  { key: "image", label: "图像" },
  { key: "all", label: "全部" },
];

/** 命中归属模态的唯一口径（tab 计数、列表过滤、详情分组、封面选择都走它）：
 *  文本路收留 modality=null（只会是关键词路命中的缺 meta chunk，见后端注释） */
const hitInRoute = (h: Hit, route: "text" | "image") =>
  route === "image" ? h.modality === "image" : h.modality !== "image";

const hasImageHit = (c: Card) => c.hits.some((h) => hitInRoute(h, "image"));

/** 命中的关键词徽标或向量分数（卡片摘要与详情行共用，防止多处复制漂移） */
function KeywordOrScore({ h }: { h: Hit }) {
  return h.keyword ? (
    <span className="badge keyword">
      关键词{h.matched_terms?.length ? `：${h.matched_terms.join("、")}` : ""}
    </span>
  ) : (
    <span className="score">{h.score?.toFixed(3)}</span>
  );
}

/** tab 内排序：「全部」保持后端分层序；「文本」「图像」各按本模态分数降序，并沿用与后端一致的
 *  关键词规则（向量路无强命中时关键词命中硬置顶兜底，否则仅加 kwBonus 倾斜相近分数——
 *  关键词路可命中「[图片] 文件名」的图像 chunk，图像 tab 同样要兜罕见专名/型号）。 */
function visibleCards(cards: Card[], tab: TabKey, vectorStrong: boolean, kwBonus: number): Card[] {
  if (tab === "all") return cards;
  // 无分关键词卡按 0 计（与后端 rank_score 同口径），不按 -1 额外沉底
  const rank = (c: Card, score: number | null) =>
    (c.keyword_hit && !vectorStrong ? Infinity : (score ?? 0) + (c.keyword_hit ? kwBonus : 0));
  if (tab === "image") {
    return cards.filter(hasImageHit).sort((a, b) => rank(b, b.image_score) - rank(a, a.image_score));
  }
  return cards.filter((c) => c.has_text_hit).sort((a, b) => rank(b, b.text_score) - rank(a, a.text_score));
}

/** 卡片图：优先当前 tab 模态命中页的页图（仅摄入时已渲染的），其次任意已渲染命中页页图，
 *  再次文件缩略图，最后类型图标。页图缺失不触发懒渲染（12 卡并发 = 12 个 officecli 进程
 *  轰炸，2026-10-18 排查 P2-2）——懒渲染只由详情栏大图（用户主动点开）触发。 */
function CardImage({ card, big, prefer }: { card: Card; big?: boolean; prefer?: "text" | "image" }) {
  const hit =
    (prefer && card.hits.find((h) => hitInRoute(h, prefer) && h.page != null && h.page_img_path)) ||
    card.hits.find((h) => h.page != null && h.page_img_path);
  // 按 src 记失败而非布尔开关（换页图自动重试）；新一轮检索（hits 换新数组）重置，
  // 自愈/重摄入补出同页页图后再次检索即可恢复，不会被一次 404 永久压制
  const [failedSrc, setFailedSrc] = useState<string | null>(null);
  useEffect(() => setFailedSrc(null), [card.hits]);
  const src = hit
    ? pageUrl(card.file_hash, hit.page!)
    : card.thumb_path
      ? thumbUrl(card.file_hash)
      : null;
  if (!src || failedSrc === src) {
    return <div className={big ? "page-img icon" : "card-img icon"}>{extIcon(card.source)}</div>;
  }
  return (
    <img
      className={big ? "page-img" : "card-img"}
      src={src}
      alt={card.source}
      loading="lazy"
      onError={() => setFailedSrc(src)}
    />
  );
}

/** 详情栏主图：页图 404（渲染缺失/文件被清理）时降级为卡片封面逻辑，不留浏览器破图 */
function DetailImage({ card, page }: { card: Card; page: number }) {
  const src = pageUrl(card.file_hash, page);
  const [failedSrc, setFailedSrc] = useState<string | null>(null);
  useEffect(() => setFailedSrc(null), [src]);
  if (failedSrc === src) return <CardImage card={card} big />;
  return (
    <img className="page-img" src={src} alt={`第${page}页`} onError={() => setFailedSrc(src)} />
  );
}

export default function SearchPage() {
  const [query, setQuery] = useState("");
  const [image, setImage] = useState<{ b64: string; preview: string } | null>(null);
  const [cards, setCards] = useState<Card[] | null>(null);
  const [noExact, setNoExact] = useState(false);
  const [vectorStrong, setVectorStrong] = useState(false);
  const [kwBonus, setKwBonus] = useState(0);
  const [tab, setTab] = useState<TabKey>("all"); // 检索后默认「全部」（2026-09-11 定案：先看到完整结果，再按需按模态过滤）
  const [selected, setSelected] = useState<{ card: Card; hit: Hit | null } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [formats, setFormats] = useState("");
  const inputRef = useRef<HTMLInputElement>(null);
  const searchSeq = useRef(0); // 单调序号：并发检索（Enter 连发/拖图与手动并行）只落地最新响应

  // 可摄入格式白名单提示（仅桌面版；元数据由后端唯一定义，新增格式前端零改动）
  useEffect(() => {
    if (!isDesktop) return;
    getMeta().then((m) => setFormats(m.supported_exts.join(" "))).catch(() => {});
  }, []);

  const doSearch = useCallback(async (q: string, img: typeof image) => {
    if (!q.trim() && !img) return;
    const seq = ++searchSeq.current;
    setLoading(true);
    setError("");
    try {
      const result = await search(q.trim(), img?.b64 ?? null);
      if (seq !== searchSeq.current) return; // 已有更新的检索在飞，丢弃过期响应
      setCards(result.cards);
      setNoExact(result.no_exact_match && !img);
      setVectorStrong(result.vector_strong);
      setKwBonus(result.kw_bonus);
      setSelected(null);
    } catch (e) {
      if (seq !== searchSeq.current) return;
      setError(e instanceof Error ? e.message : "检索失败");
    } finally {
      if (seq === searchSeq.current) setLoading(false);
    }
  }, []);

  const acceptImage = useCallback(async (f: File | undefined) => {
    if (!f || !f.type.startsWith("image/")) return;
    const b64 = await fileToB64(f);
    const img = { b64, preview: URL.createObjectURL(f) };
    setImage(img);
    doSearch("", img); // 拖入即搜
  }, [doSearch]);

  useEffect(() => {
    const onPaste = (e: ClipboardEvent) => {
      // 页面常驻挂载（App keep-alive），在别的页签时粘贴不触发检索
      if (!window.location.pathname.startsWith("/search")) return;
      const f = [...(e.clipboardData?.files ?? [])][0];
      if (f) acceptImage(f);
    };
    window.addEventListener("paste", onPaste);
    return () => window.removeEventListener("paste", onPaste);
  }, [acceptImage]);

  // 详情栏命中列表跟随当前 tab 模态：文本/图像 tab 只看本路命中；「全部」混合展示时
  // 文图分组，避免两种尺度的分数上下挨着被误读为可比较
  const detailGroups: { key: string; label: string | null; hits: Hit[] }[] = (() => {
    if (!selected) return [];
    const textHits = selected.card.hits.filter((h) => hitInRoute(h, "text"));
    const imageHits = selected.card.hits.filter((h) => hitInRoute(h, "image"));
    if (tab === "text") return [{ key: "text", label: null, hits: textHits }];
    if (tab === "image") return [{ key: "image", label: null, hits: imageHits }];
    return textHits.length > 0 && imageHits.length > 0
      ? [{ key: "text", label: "文本命中", hits: textHits },
         { key: "image", label: "图像命中", hits: imageHits }]
      : [{ key: "all", label: null, hits: selected.card.hits }];
  })();

  // tab 计数与可见列表一次算出（每渲染只 filter/sort 一轮，且计数与列表口径天然一致）
  const counts = useMemo(
    () => (cards ? {
      text: cards.filter((c) => c.has_text_hit).length,
      image: cards.filter(hasImageHit).length,
      all: cards.length,
    } : null),
    [cards],
  );
  const visible = useMemo(
    () => (cards ? visibleCards(cards, tab, vectorStrong, kwBonus) : null),
    [cards, tab, vectorStrong, kwBonus],
  );

  return (
    <div
      className="search-page"
      onDragOver={(e) => e.preventDefault()}
      onDrop={(e) => {
        e.preventDefault();
        acceptImage(e.dataTransfer.files[0]);
      }}
    >
      <div className="search-bar">
        <input
          ref={inputRef}
          value={query}
          placeholder="输入问题或关键词检索，也可以直接粘贴 / 拖入图片…"
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && doSearch(query, image)}
        />
        {image && (
          <span className="query-img">
            <img src={image.preview} alt="查询图" />
            <button onClick={() => setImage(null)} title="移除图片">×</button>
          </span>
        )}
        <button className="primary" disabled={loading} onClick={() => doSearch(query, image)}>
          {loading ? "检索中…" : "检索"}
        </button>
      </div>

      {error && <div className="error">{error}</div>}
      {formats && (
        <div className="search-formats">支持格式：{formats}（其他格式的文件不会被摄入）</div>
      )}
      {noExact && (
        <div className="notice">
          知识库中没有文档精确包含这些关键词，以下仅为语义相近结果（可能不是你要找的）
        </div>
      )}
      {cards && cards.length === 0 && <div className="placeholder">没有命中的文档</div>}

      {counts && counts.all > 0 && (
        <div className="tabs">
          {TABS.map((t) => (
            <button
              key={t.key}
              className={`tab ${tab === t.key ? "active" : ""}`}
              onClick={() => {
                setTab(t.key);
                setSelected(null); // 切换分类后详情栏可能指向被过滤的卡片，直接关掉
              }}
            >
              {t.label} <span className="tab-count">{counts[t.key]}</span>
            </button>
          ))}
        </div>
      )}

      <div className={`content ${selected ? "with-detail" : ""}`}>
        <div className="card-list">
          {visible?.map((c) => {
              // 当前 tab 对应的命中模态：摘要、封面、默认选中命中都按它对齐
              const tabModality = tab === "all" ? null : tab;
              const tabHits = tabModality
                ? c.hits.filter((h) => hitInRoute(h, tabModality))
                : c.hits;
              const shownScore =
                tab === "text" ? c.text_score : tab === "image" ? c.image_score : c.best_score;
              return (
            <div
              key={c.file_hash}
              className={`card ${selected?.card.file_hash === c.file_hash ? "active" : ""} ${c.weak && tab !== "image" ? "weak" : ""}`}
              onClick={() => setSelected({ card: c, hit: tabHits[0] ?? c.hits[0] ?? null })}
            >
              <CardImage card={c} prefer={tabModality ?? undefined} />
              <div className="card-body">
                <div className="card-title" title={c.source}>{c.source}</div>
                <div className="card-meta">
                  {shownScore != null && <span className="score">{shownScore.toFixed(3)}</span>}
                  {c.keyword_hit && <span className="badge keyword">关键词命中</span>}
                  {!c.has_text_hit && <span className="badge image">图像命中</span>}
                  {c.weak && tab !== "image" && <span className="badge weak">弱相关</span>}
                </div>
                {tabHits.slice(0, 3).map((h) => (
                  <div key={h.chunk_id} className="snippet">
                    {h.page != null && <span className="page-chip">第{h.page}页</span>}
                    {h.modality === "image" && <span className="badge image">图</span>}
                    {tab === "image" ? (
                      // 图像命中的文本是「[图片] 文件名 第N页」，与页码徽标重复，只展示分数/关键词
                      <KeywordOrScore h={h} />
                    ) : (
                      <span>{highlight(h.text.slice(0, 120), query)}</span>
                    )}
                  </div>
                ))}
                {tabHits.length > 3 && <div className="more">还有 {tabHits.length - 3} 处命中…</div>}
              </div>
            </div>
              );
            })}
          {cards && cards.length > 0 && visible && visible.length === 0 && (
            <div className="tab-empty">
              本分类无命中，试试切换到「
              {TABS.find((t) => t.key !== tab && counts![t.key] > 0)?.label ?? "全部"}
              」
            </div>
          )}
        </div>

        {selected && (
          <aside className="detail">
            <div className="detail-head">
              <strong title={selected.card.source}>{selected.card.source}</strong>
              <div>
                <button
                  onClick={() =>
                    openOriginal(selected.card.file_hash).catch((e) => setError(String(e)))
                  }
                >
                  打开原文件
                </button>
                <button
                  title="在资源管理器中定位该文件，浏览同目录关联文档"
                  onClick={() =>
                    openOriginal(selected.card.file_hash, true).catch((e) => setError(String(e)))
                  }
                >
                  打开所在目录
                </button>
                <button onClick={() => setSelected(null)}>关闭</button>
              </div>
            </div>
            {selected.hit?.page != null ? (
              <DetailImage card={selected.card} page={selected.hit.page} />
            ) : (
              <CardImage card={selected.card} big />
            )}
            <div className="hit-list">
              {detailGroups.map((g) => (
                <div key={g.key} className="hit-group">
                  {g.label && <div className="hit-group-label">{g.label}</div>}
                  {g.hits.map((h) => (
                    <div
                      key={h.chunk_id}
                      className={`hit ${h.chunk_id === selected.hit?.chunk_id ? "active" : ""}`}
                      onClick={() => setSelected({ card: selected.card, hit: h })}
                    >
                      <div className="hit-meta">
                        {h.page != null && <span className="page-chip">第{h.page}页</span>}
                        <span className={`badge ${h.modality ?? "text"}`}>
                          {h.modality === "image" ? "图" : "文"}
                        </span>
                        <KeywordOrScore h={h} />
                      </div>
                      <p>{highlight(h.text, query)}</p>
                    </div>
                  ))}
                </div>
              ))}
            </div>
          </aside>
        )}
      </div>
    </div>
  );
}

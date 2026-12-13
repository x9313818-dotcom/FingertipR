import { useEffect, useState } from "react";
import { NavLink, useLocation, useNavigate } from "react-router-dom";
import SearchPage from "./pages/SearchPage";
import SettingsPage from "./pages/SettingsPage";
import StatsPage from "./pages/StatsPage";
import { ExpirySweep, getConfig, getExpiryLast, isDesktop } from "./desktop";

// 页面常驻挂载、按路由显隐（keep-alive）：切换标签不丢检索/设置状态。
// 代价是全局监听要按路由自行 gate（见 SearchPage 粘贴处理）。
// 桌面版（window.jiansuo 存在）：多统计/设置页；未完成向量配置时首启引导到设置页（检索必选）。
// 问答 2026-10-13 起正式下线：问答由本机智能体（Claude Code 等）经 MCP 接入承担，
// 接入引导在设置页「智能体接入」区块。
export default function App() {
  const { pathname } = useLocation();
  const navigate = useNavigate();
  const [checked, setChecked] = useState(!isDesktop);
  const [sweepNote, setSweepNote] = useState<ExpirySweep | null>(null);
  const [rootMissing, setRootMissing] = useState<string | null>(null);
  const [dimMismatch, setDimMismatch] = useState<{ index_dim: number; server_dim: number } | null>(null);
  const [embDown, setEmbDown] = useState(false);

  useEffect(() => {
    if (!isDesktop) return;
    getConfig().then(({ status }) => {
      if (!status.emb_configured && !pathname.startsWith("/settings")) navigate("/settings");
      setChecked(true);
    }).catch(() => setChecked(true));
    // 过期清理启动提示（后端在 sidecar 启动时已同步完成清理，此处结果确定）
    getExpiryLast().then(({ last }) => {
      if (last && last.deleted + last.failed > 0) setSweepNote(last);
    }).catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 知识目录失效 / 向量维度错配 / 向量服务熔断 banner：30s 轮询（与后端恢复探测同周期），恢复后自动消失
  useEffect(() => {
    if (!isDesktop) return;
    let alive = true;
    const check = () => getConfig()
      .then(({ status }) => {
        if (!alive) return;
        setRootMissing(status.root_missing ? status.knowledge_dir : null);
        setDimMismatch(status.emb_dim_mismatch ?? null);
        setEmbDown(!!status.emb_down);
      })
      .catch(() => {});
    check();
    const t = setInterval(check, 30000);
    return () => { alive = false; clearInterval(t); };
  }, []);

  // 清理提示 12 秒自动消失，也可手动关闭
  useEffect(() => {
    if (!sweepNote) return;
    const t = setTimeout(() => setSweepNote(null), 12000);
    return () => clearTimeout(t);
  }, [sweepNote]);

  const page = pathname.startsWith("/settings") ? "settings"
    : pathname.startsWith("/stats") ? "stats" : "search";

  // 未识别路径一律回检索页——否则检索 UI 可用但
  // SearchPage 的粘贴监听 gate /search 前缀，粘贴图片会静默无效
  useEffect(() => {
    if (pathname !== "/" && !["/search", "/stats", "/settings"].some((p) => pathname.startsWith(p))) {
      navigate("/search", { replace: true });
    }
  }, [pathname, navigate]);

  return (
    <div className="app">
      <header className="topbar">
        <span className="logo">{isDesktop ? "FingertipR" : "知识库"}</span>
        <nav>
          <NavLink to="/search">检索</NavLink>
          {isDesktop && <NavLink to="/stats">统计</NavLink>}
          {isDesktop && <NavLink to="/settings">设置</NavLink>}
        </nav>
      </header>
      {rootMissing && (
        <div className="banner-warn">
          知识文件夹「{rootMissing}」不见了（可能已被移动、改名或磁盘未连接）。
          索引已完整保留、不会自动清除，检索仍可用；若文件夹已移动/改名，请到
          「<NavLink to="/settings">设置</NavLink>」重新指定——内容相同的文件会自动识别，无需重新索引。
        </div>
      )}
      {dimMismatch && (
        <div className="banner-warn">
          向量检索不可用：向量服务返回 {dimMismatch.server_dim} 维，与索引的 {dimMismatch.index_dim} 维不匹配
          ——向量服务端的模型可能已更换或未加载。请到「<NavLink to="/settings">设置</NavLink>」点「测试连接」确认；
          若确实更换了模型，保存后需重建索引。当前检索只剩关键词路兜底。
        </div>
      )}
      {embDown && (
        <div className="banner-warn">
          向量服务不可用：摄入已自动暂停，服务恢复后会从中断处继续，已完成的索引不受影响。
          若持续几分钟不恢复，请到「<NavLink to="/settings">设置</NavLink>」点「测试连接」排查
          （本机服务请确认 Unsloth 已启动并加载模型；远程服务请确认地址与网络连通）。
        </div>
      )}
      {sweepNote && (
        <div className="toast toast-ok">
          本次启动已自动清理 {sweepNote.deleted} 个过期文件（已移入回收站，可恢复）
          {sweepNote.failed > 0 && `；${sweepNote.failed} 个清理失败，详见「统计」页`}
          <button className="toast-close" onClick={() => setSweepNote(null)}>×</button>
        </div>
      )}
      {checked && (<>
        <div className={page === "search" ? "" : "page-hidden"}><SearchPage /></div>
        {isDesktop && (
          <div className={page === "stats" ? "" : "page-hidden"}><StatsPage /></div>
        )}
        {isDesktop && (
          <div className={page === "settings" ? "" : "page-hidden"}><SettingsPage /></div>
        )}
      </>)}
    </div>
  );
}

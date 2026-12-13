# 架构与关键机制

> 面向贡献者：读完本文你能知道每个模块为什么这样写、哪些地方不能随手改。

## 1. 分层

```mermaid
flowchart LR
  subgraph Electron["Electron 主进程 desktop/electron"]
    M["main.ts<br/>sidecar 生命周期 / 窗口 / 令牌注入"]
    P["preload.ts<br/>最小原生能力桥"]
  end
  subgraph Sidecar["Python sidecar desktop/backend"]
    A["app.py<br/>FastAPI 单进程服务"]
    R["retrieve_desktop.py<br/>三路召回"]
    I["pipeline_desktop.py<br/>摄入管线"]
    W["watch_desktop.py<br/>文件夹监控"]
    V["store_vec.py<br/>sqlite-vec 向量与统计"]
    E["embedders/<br/>向量模型适配器"]
  end
  subgraph Shared["共享代码"]
    IN["ingest/<br/>loaders / chunker / render / store"]
    CF["config/settings.py"]
  end
  DB[("index.db<br/>sqlite-vec + FTS5")]
  WEB["web/<br/>React + Vite 前端"]
  AG["本机智能体<br/>（MCP stdio）"]

  M -->|"spawn + 握手行 {port, token}"| A
  M --> P
  P --> WEB
  WEB -->|"HTTP + X-JianSuo-Token"| A
  A --> R --> V --> DB
  A --> I --> IN --> V
  A --> W --> I
  I --> E
  A --> CF
  AG -->|"mcp_server.py（纯 HTTP 客户端）"| A
```

三个进程边界：

- **Electron 主进程**：拉起 sidecar（打包态是 PyInstaller 冻结的可执行文件，开发态是 venv 里的 Python），解析 stdout 的握手行拿到端口与 token，用 `session.webRequest` 给所有本机请求注入 `X-JianSuo-Token`。前端因此不需要知道 token。
- **Python sidecar**：单进程 FastAPI，同时承担 HTTP API、摄入、文件夹监控。用单进程是为了让 `sqlite-vec` 的连接与文件锁可控。
- **前端**：纯静态资源，打包态由 sidecar 托管（`resources/dist`），开发态由 Vite dev server 提供。

## 2. 数据流

### 摄入

```
文件 → is_ingestible 过滤 → hash（内容身份）
     → loaders（文本抽取）+ render_office（页图）
     → chunker（父块 1024 / 子块 450 token）
     → embedders（文本 + 图像，各自向量空间）
     → store（元数据）+ store_vec（vec_chunks 向量、FTS5、embed_cache）
```

关键点：

- **内容 hash 是文件身份，路径只是属性**。改名/移动走 `remap_path` 原地改路径，零重摄入。
- **embed_cache 以内容 hash 为键**，同一段内容不会重复烧 API。
- 页图按需生成：摄入时只渲染首页与需编码页，其余页图由服务层懒渲染（进程级互斥，避免 12 张卡片并发起 12 个 officecli 进程）。

### 检索

三路并行，分数尺度不同，**不能直接混排**：

| 路 | 实现 | 说明 |
|---|---|---|
| 向量文本 | vec0 KNN `MATCH ? AND k=? AND modality='text'` | cosine；k 按分区计 |
| 向量图像 | 同上，`modality='image'`，`image_k` 控制条数 | 命中进入「图像」tab |
| 关键词 | FTS5 trigram，≥3 字符走索引，<3 字符 LIKE 兜底 | 专名/型号兜底，top3 |

「全部」tab 按查询类型分层、层内按本层模态分（`rank_score`）排序，不回退跨尺度比较。关键词命中仅在向量路无强命中（无文本卡 `text_score ≥ 0.55`）时硬置顶，否则只加 `kw_bonus`（0.03）小分倾斜。

### 智能体接入

`__main__.py --mcp` 是同一个可执行文件的第二种模式（分支最前置，先于日志系统与重导入，保证 stdio 纯净）：

- 已有桌面实例 → 读 `<数据目录>/runtime.json`，三步探活后 attach；
- 没有实例 → spawn 一个只读 sidecar（`JIANSUO_READONLY=1` + `JIANSUO_NO_WATCH=1` + 动态端口），退出时回收。

只读门清单：过期清理 / 自愈 / 孤儿清理 / FTS rebuild / vec 迁移 / PUT config / agent toggle / rescan / reindex 全禁；页图懒渲染放行（只写 pages 缓存）。

## 3. 不能随手改的地方

### sqlite-vec / vec0

- 默认 `distance_metric=L2` 不是 cosine，建表必须显式声明 cosine。
- `ALTER TABLE RENAME` 不同步影子表（`_chunks/_rowids/_info/_vector_chunks00` 须手工同步改名）。
- TEXT PRIMARY KEY 不支持 `INSERT OR REPLACE`，调用方必须「先删后建」。
- KNN + partition key 约束时 `k` 按分区计。

迁移类一次性代码必须带「改名后 COUNT 新旧一致」自检拦在提交前。

### FTS5 关键词路

`children_fts` 是 trigram 外部内容表 + 三触发器：

- 漂移检测不能用行数对比（外部内容表 `COUNT(*)` 落到内容表），用 `fts_meta` 标记，rebuild 与标记同事务。
- 写路径必须「先删后插」同事务：SQLite 默认 `recursive_triggers=OFF`，`INSERT OR REPLACE` 的冲突删除不触发 `AFTER DELETE`。
- MATCH 语法异常回退 LIKE。

### 摄入过滤与跳过名单

`pipeline_desktop.is_ingestible` 是唯一口径（watcher 实时事件与全量扫描共用）：白名单后缀 + 任意一级 `.` 开头 + `~$` 锁文件 + `$RECYCLE.BIN`/`node_modules` + 0 字节空文件 + Windows 隐藏属性。

确定性不摄入的文件进 `skipped_files` 表（`oversized`/`unsupported`/`corrupt`/`permanent` 四类），不进问题清单、不自动重试；`SKIP_EPOCH` 变更分类口径时 +1 触发重评估。

### 修复纪元

`store_vec.INGEST_FIX_EPOCH`：摄入/渲染链路修复发版时必须 +1。启动时库中纪元落后即对有错误记录的文件强制重摄入一次（embed_cache 命中不烧 API），让已修复问题从统计页消失。

### 外部变更跟随

三个入口同一语义：watcher 实时（文件级 move / 目录级 move+scan+delete）、启动校对（hash-first）、换目录 diff 决策树。

- `root_missing`：知识目录不存在且索引非空时不 mkdir、不清理、不校对（防级联清库），banner 引导重新指定，30s 探测自动恢复。
- 换目录：按内容 hash 比对新旧目录，命中率 ≥50% 自动 remap；<50% 或选中子目录时返回 `dir_confirm` 由前端确认。

### 熔断与错误分类

`emb_breaker.py`：embed 失败走 `EmbError.permanent` 类型化分类（事实源在 `_post`/适配器，禁止从消息文本反解）；连续 3 次可恢复失败打开熔断，扫描循环暂停、watcher 静默跳过、检索端点 503 快速失败。

### 日志

`log_maintenance.py`：默认 `<数据目录>/logs`，48h 时间窗清理 + 单文件 10MB 截尾。JSONL 写入必须走 `append_jsonl`，不要裸 `open(..., "a")`。握手行（含 token）走 `emit_raw` 只写管道不落盘。

## 4. 平台差异（全部集中在这几处）

| 关注点 | Windows | macOS |
|---|---|---|
| 数据目录 | `%APPDATA%\JianSuo` | `~/Library/Application Support/JianSuo` |
| officecli 二进制 | `officecli.exe` | `officecli`（需 `chmod +x`） |
| 中文字体链 | 微软雅黑 → 宋体 | 苹方 → 冬青黑体 → 华文黑体 |
| 打开文件/定位 | `os.startfile` / `explorer /select,` | `open` / `open -R` |
| 窗口生命周期 | 关窗即退出 | 关窗驻留 Dock，`activate` 重建 |
| 打包 | NSIS（per-user，免管理员） | dmg（arm64，未签名） |
| 回收站 | 回收站 | 废纸篓（`send2trash`） |

`productName` 是 FingertipR，但 **`userData` 钉在 `JianSuo`**（`main.ts` 启动早期 `app.setPath`），与 `desk_settings.APP_NAME` 是同一契约的两端——改任一侧必须同步另一侧，否则单实例锁与数据目录会分裂。

## 5. 已知限制

- 20 万文件规模下 vec0 精确 KNN 约 40s/次，需要 ANN（usearch）才能突破；当前未实施。
- 同内容多副本只跟踪一个路径（内容 hash 是身份），删掉被跟踪那份后，副本要等下一轮校对才补回。
- 老格式 `.doc/.xls/.ppt` 不支持，需另存为新格式。
- macOS 版本未签名未公证，首次打开需手动放行。

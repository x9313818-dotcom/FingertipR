# FingertipR

本地优先的多模态个人知识库检索桌面应用。索引你指定的文件夹，用一句话或一张图检索 Word / Excel / PPT / PDF / 图片，**原文件和内容片段都不出本机**（默认向量通路）。

Electron 壳 + Python sidecar（FastAPI + sqlite-vec），检索能力同时通过 MCP 暴露给本机智能体。

> An offline-first multimodal desktop search app for your own documents. Electron shell + Python sidecar, local vector index (sqlite-vec), and MCP exposure for local agents. UI is Chinese.

![FingertipR · 指尖检索](docs/assets/slides/01-cover.png)

## 特性

- **三路召回**：向量文本路（页面文字）+ 向量图像路（渲染页图）+ FTS5 关键词路（专名/型号兜底）。文字与图片分数尺度不同，分 tab 展示、不混排。
- **页面级可视化**：Office 文档渲染成页图，检索结果直接看到原页面版式，命中位置逐条高亮。
- **以图搜图**：拖入或粘贴一张图片，在同一向量空间里找相似页面。
- **文件夹自动跟随**：新增/修改/改名/移动自动同步索引；内容 hash 是文件身份，改名移动零重摄入。
- **默认零出网**：默认向量通路是本机 EmbeddingGemma 2（OpenAI 兼容服务），可断网运行；也可接自建 WeMM 或云端 API。
- **智能体接入（MCP）**：把检索能力以 stdio MCP 暴露给本机智能体（Claude Code、Cursor 等），只读、默认关闭、调用可审计。
- **索引健壮性**：断点续摄、熔断暂停与自动恢复、跳过名单、修复纪元自愈、过期清理（默认关闭，只进回收站）。

## 产品概览

《FingertipR · 指尖检索》作品介绍全文（17 页，封面见上方），点击图片可查看大图。

| | |
|---|---|
| <img src="docs/assets/slides/02-intro.png" width="420"><br>**作品介绍** · 一句话定位 | <img src="docs/assets/slides/03-search-ui.png" width="420"><br>**界面展示** · 检索页 |
| <img src="docs/assets/slides/04-pain-points.png" width="420"><br>**背景与痛点** · 三个真实矛盾 | <img src="docs/assets/slides/05-pain-compliance.png" width="420"><br>**痛点 1/3** · 合规红线 vs 知识工具 |
| <img src="docs/assets/slides/06-pain-sleeping-knowledge.png" width="420"><br>**痛点 2/3** · 知识沉睡 vs 重复劳动 | <img src="docs/assets/slides/07-pain-llm-limits.png" width="420"><br>**痛点 3/3** · 大模型的能力边界 |
| <img src="docs/assets/slides/08-architecture.png" width="420"><br>**方案概述** · 三层解耦架构 | <img src="docs/assets/slides/09-local.png" width="420"><br>**亮点 1/7** · 纯本地、不出域 |
| <img src="docs/assets/slides/10-zero-maintenance.png" width="420"><br>**亮点 2/7** · 零门槛、零维护 | <img src="docs/assets/slides/11-visual-search.png" width="420"><br>**亮点 3/7** · 可视化检索 |
| <img src="docs/assets/slides/12-three-way-recall.png" width="420"><br>**亮点 4/7** · 三路召回 | <img src="docs/assets/slides/13-multi-model.png" width="420"><br>**亮点 5/7** · 多模型适配与解耦架构 |
| <img src="docs/assets/slides/14-lightweight.png" width="420"><br>**亮点 6/7** · 轻量但皮实 | <img src="docs/assets/slides/15-mcp.png" width="420"><br>**亮点 7/7** · 开放对接（MCP） |
| <img src="docs/assets/slides/16-faq-1.png" width="420"><br>**FAQ（上）** · 定位、安全、模型升级 | <img src="docs/assets/slides/17-faq-2.png" width="420"><br>**FAQ（下）** · 大规模性能、与 Obsidian 配合 |

> 说明：作品介绍制作于双平台合并与开源之前，其中提及的 licenseOS 授权激活、公司内部授权等表述不适用于本开源版本——本仓库为 MIT 许可，不含任何授权/付费逻辑。

## 快速开始

### 使用

1. 下载并安装：Windows `FingertipR Setup *.exe` / macOS `FingertipR-*.dmg`
2. 首次启动按向导选知识文件夹 + 配置向量模型（默认本机 EmbeddingGemma 2，见 [新用户使用指南](docs/新用户使用指南.md)）
3. 保存后自动建索引，之后随时检索

> macOS 未签名版本首次打开需右键「打开」或 `xattr -dr com.apple.quarantine /Applications/FingertipR.app`。

### 开发

环境：Node 22+ / Python 3.13+（Windows 11 与 macOS 14+ 实测）。

```bash
# 1. 前端
cd web && npm ci && npm run build

# 2. sidecar 依赖（venv 建在 desktop/backend/.venv）
python -m venv desktop/backend/.venv
desktop/backend/.venv/bin/pip install -r desktop/backend/requirements-desktop.txt   # Windows: .venv\Scripts\pip
# 冻结构建另需：pip install pyinstaller

# 3. officecli（Office 渲染后端，按平台下载到 desktop/resources/bin/）
#    Windows: officecli-win-x64.exe → officecli.exe    macOS: officecli-mac-arm64 → officecli

# 4. Electron 壳
cd desktop && npm ci && npm run dev        # 开发态：用 venv 里的 Python 起 sidecar
```

一键本机构建并覆盖安装：Windows `powershell -ExecutionPolicy Bypass -File desktop\reinstall-local.ps1`；
macOS `bash desktop/reinstall-local.sh`。

## 目录结构

```
.
├─ desktop/
│  ├─ backend/       # Python sidecar：FastAPI 服务、摄入管线、watcher、向量适配器、MCP server
│  ├─ electron/      # Electron 主进程 / preload（sidecar 生命周期、令牌注入、窗口）
│  ├─ resources/     # skill 模板（officecli 二进制与前端产物在构建时生成，不入库）
│  └─ electron-builder.yml   # 两平台打包目标（Windows NSIS / macOS dmg）
├─ web/              # React + TypeScript + Vite 前端（检索/统计/设置三页 keep-alive）
├─ ingest/           # 共享摄入代码：loaders / chunker / render / store
├─ config/           # 共享常量（运行时配置在用户目录 config.json）
├─ eval/             # 召回基线与对抗/健壮性测试
├─ docs/             # 架构与关键机制、用户指南、性能手册
└─ .github/workflows/desktop-release.yml   # 双平台 matrix 打包
```

## 架构

三句话版本：Electron 主进程拉起 Python sidecar 并注入令牌 → 前端是纯静态页由 sidecar 托管 → 所有数据落在单个 `index.db`（sqlite-vec + FTS5）。

细节（三路召回排序口径、vec0 四个坑、FTS5 写路径、remap/root_missing、熔断器、修复纪元）见 [docs/architecture.md](docs/architecture.md)。

## 平台支持

| | Windows | macOS |
|---|---|---|
| 架构 | x64 | Apple Silicon（arm64） |
| 安装包 | NSIS（per-user，免管理员） | dmg（未签名未公证） |
| Office 页图 | 系统浏览器（Edge 保底）+ PIL 自绘 | Chrome/Edge/Firefox 之一 + PIL 自绘 |
| 数据目录 | `%APPDATA%\JianSuo` | `~/Library/Application Support/JianSuo` |

## 构建与发布

打 tag（`v*`）或手动触发 `.github/workflows/desktop-release.yml`：matrix 并行出 Windows 安装包与 macOS dmg，各自下载对应平台的 officecli 并校验大小，冻结 sidecar 后跑一次 `--mcp` 冒烟，最后上传 Release。

officecli 版本按平台实测固定（Windows 1.0.146 / macOS 1.0.150），在 workflow 的 matrix 里改。

## 已知限制

- 20 万文件规模下 vec0 精确 KNN 约 40s/次，需要 ANN 才能突破（未实施）。
- 同内容多副本只跟踪一个路径。
- 老格式 `.doc/.xls/.ppt` 不支持。

## 数据与隐私

原文件始终留在你的机器上。默认本机向量通路下，连内容片段也不出网。可选云端向量服务（千问）时，内容片段会发送给该服务商计算向量——由你显式选择。

## License

MIT

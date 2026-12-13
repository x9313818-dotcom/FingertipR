# FingertipR · 项目规范

> 跨平台（Windows / macOS）单仓库的本地知识库检索桌面应用：Electron 壳 + Python sidecar，
> 检索能力经 MCP 暴露给本机智能体。架构与关键机制见 `docs/architecture.md`，
> 性能红线见 `docs/性能排查.md`。改代码前先读这两份。

## 目录结构约定

```
desktop/backend/   # FastAPI sidecar + 摄入管线 + watcher + embedders/ + mcp_server.py
desktop/electron/  # Electron 主进程 / preload（不含业务逻辑）
desktop/resources/ # skill/SKILL.md（officecli 与前端产物构建时生成，不入库）
web/               # React + TS + Vite 前端（检索/统计/设置三页 keep-alive）
ingest/            # 共享摄入代码（loaders / chunker / render / store）
config/            # 共享常量（运行时配置在用户目录 config.json）
eval/              # 召回基线与对抗/健壮性测试
docs/              # 架构、用户指南、性能手册
```

## 硬性规则

1. **依赖项目内自闭环**：venv 在 `desktop/backend/.venv/`，npm 包在各自 `node_modules/`；不引用项目外路径。
2. **Python 一律 venv**，依赖清单 `desktop/backend/requirements-desktop.txt`。
3. **密钥不进代码**：运行时配置走用户目录 `config.json`（设置页维护）；LLM/向量服务均开放式配置，禁止硬编码厂家。
4. **版本 pin 不漂移**：officecli 按平台固定（Windows 1.0.146 / macOS 1.0.150，写在 CI matrix）、
   mcp==2.3.0（2.x 与 1.x API 不兼容）、其余见 requirements。升级先改文档再改实践。
5. **精准修改**：只改必须改的，每处修改可追溯到需求；检索/摄入链路改动前后必须跑 `eval/` 基线对照。
6. **单仓库双平台**：平台差异只允许出现在 `desktop/electron/main.ts`、`desktop/backend/desk_settings.py`、
   `desktop/backend/app.py`（打开文件）、`desktop/backend/render_office.py`（字体链）、
   `electron-builder.yml`、CI workflow 六处。新增平台分支前先问「能不能写成平台无关」。
7. **`userData` 契约**：`main.ts` 把 userData 钉在 `JianSuo`，与 `desk_settings.APP_NAME` 成对；
   改任一侧必须同步，否则单实例锁与数据目录分裂。
8. **subprocess 文本管道显式编码**：一切 `text=True` 必须带 `encoding="utf-8", errors="replace"`——
   默认走系统 locale，中文 Windows（GBK）上 `_readerthread` 会崩、输出静默丢失。
9. **日志写入统一走 `append_jsonl`**：不要裸 `open(..., "a")`；握手行（含 token）必须走 `emit_raw`，不落盘。
10. **不含授权/付费逻辑**：本项目是开源版本，不要再引入 license 校验、机器码、激活遮罩一类的代码。
11. **改动后必须验证**：Python 改 `compileall` + 相关 `eval/test_*.py`；前端改 `npm run build`；
    Electron 改 `tsc -p electron/tsconfig.json`；影响已安装实例时跑 `reinstall-local.ps1` / `reinstall-local.sh`。

## 环境

Windows 11 / macOS 14+（Apple Silicon）/ Node 22+ / Python 3.13+。

## 关键机制索引（改动前必读对应章节）

- 三路召回与排序口径、vec0 四个坑、FTS5 写路径 → `docs/architecture.md` §2–§3
- remap / root_missing / 换目录决策树 → `docs/architecture.md` §3「外部变更跟随」
- 熔断器与 `EmbError` 类型化分类 → `desktop/backend/emb_breaker.py` 头注释
- 修复纪元（`INGEST_FIX_EPOCH` / `SKIP_EPOCH`）→ 摄入/渲染修复发版时必须 +1
- 性能基线与不要做什么 → `docs/性能排查.md`

## 提交

- 提交信息说明「为什么」而不是「改了什么」，一个批次一个提交。
- 提交身份：`git -c user.name="shixc" -c user.email="shixc@users.noreply.github.com"` 内联指定，
  不改全局配置——这是公开仓库，不要带公司邮箱。
- 不提交构建产物、`data/`、`materials/`、`officecli` 二进制（见 `.gitignore`）。

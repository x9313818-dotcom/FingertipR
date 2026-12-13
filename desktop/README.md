# desktop/ — 桌面壳与打包

Electron 主进程 + PyInstaller 冻结的 Python sidecar + 前端静态产物，三件套由 `electron-builder` 组装成安装包。

## 目录

- `electron/`：`main.ts`（sidecar 生命周期、令牌注入、窗口）、`preload.ts`（文件夹选择桥）
- `backend/`：Python sidecar 源码；`jiansuo.spec` 是 PyInstaller 配置（两平台共用）
- `resources/skill/SKILL.md`：智能体接入的 skill 模板（设置页「智能体接入」内联展示）
- `resources/bin/`、`resources/dist/`、`dist/`、`build/`、`release/`：构建产物，不入库

## 本机构建（完整链路）

```bash
# 仓库根目录
cd web && npm ci && npm run build && cd ..
mkdir -p desktop/resources/dist && cp -R web/dist/* desktop/resources/dist/

# sidecar 冻结（venv 需装 pyinstaller）
desktop/backend/.venv/bin/python -m PyInstaller desktop/backend/jiansuo.spec \
  --distpath desktop/dist --workpath desktop/build --noconfirm

# officecli 按平台放到 desktop/resources/bin/（officecli.exe / officecli，版本见 CI matrix）

# 打包（当前平台：Windows → nsis，macOS → dmg）
cd desktop && npm ci && npm run build:electron && npx electron-builder
```

产物在 `desktop/release/`。

一键脚本（含静默覆盖安装 + 启动冒烟）：

- Windows：`powershell -ExecutionPolicy Bypass -File desktop\reinstall-local.ps1`（加 `-NoLaunch` 跳过启动）
- macOS：`bash desktop/reinstall-local.sh`（加 `--no-launch`）

## 开发态

```bash
cd desktop && npm run dev
```

`main.ts` 在开发态用项目 venv 里的 Python 跑 `-m desktop.backend`（候选路径：仓库根 `.venv`、
`desktop/backend/.venv`），所以改 Python 代码不需要重新冻结。

## 注意

- `userData` 钉在 `JianSuo`（与 `desk_settings.APP_NAME` 同一契约），不要改成 productName。
- macOS 未签名：构建经 `CSC_IDENTITY_AUTO_DISCOVERY=false` 跳过证书发现，装完需清 quarantine 属性。
- 冻结产物必须先跑 `eval/_smoke_mcp_frozen.py` 冒烟（`--mcp` 模式只能由冻结产物验证）。

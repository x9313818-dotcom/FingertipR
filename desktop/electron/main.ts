/** FingertipR 主进程：sidecar 生命周期（拉起/握手/重启/退出清理）+ 窗口 + 令牌注入 + 原生对话框。
 *
 * sidecar 约定（desktop/backend/__main__.py）：
 * - 启动后 stdout 输出握手行 JSON：{"port": N, "token": "..."}（之前可能有 watcher 日志行）
 * - 除 /health 外所有请求须带 X-JianSuo-Token 头（经 session.webRequest 自动注入，前端无感）
 * - 退出清理：SIGTERM → 最多等 3s → SIGKILL，主进程等 sidecar 退净后才退出
 */
import { app, BrowserWindow, dialog, ipcMain, session, shell } from "electron";
import { spawn, ChildProcess } from "child_process";
import path from "path";
import fs from "fs";

// userData 钉在 "JianSuo"（内部标识）而不是 productName "FingertipR"：默认跟随 productName
// 会让数据目录改名，导致 ① 新旧实例单实例锁不同名可并跑、双 sidecar 抢同一数据目录；
// ② main-error.log 与 sidecar 日志分裂到两个目录。与 desk_settings.py APP_NAME 是同一
// 目录契约的两端，改任一侧必须同步另一侧。
app.setPath("userData", path.join(app.getPath("appData"), "JianSuo"));

// 开发态判定：显式 JIANSUO_DEV=1，或直接 electron . 跑源码（未打包）。
// 用 app.isPackaged 兜底是为了 Windows——npm scripts 在 cmd 下不支持 POSIX 环境变量前缀语法。
const DEV = !!process.env.JIANSUO_DEV || !app.isPackaged;
let sidecar: ChildProcess | null = null;
let conn: { port: number; token: string } | null = null;
let win: BrowserWindow | null = null;
let restartCount = 0;
let quitting = false;

function sidecarCommand(): { cmd: string; args: string[]; cwd: string } {
  if (DEV) {
    // 开发态：用项目 venv 跑源码（JIANSUO_PROJECT_ROOT 指向仓库根）
    // venv 候选：Windows 惯例 desktop/backend/.venv；Mac 开发在仓库根 .venv
    const root = process.env.JIANSUO_PROJECT_ROOT || path.resolve(__dirname, "..", "..");
    const candidates = process.platform === "win32"
      ? [path.join(root, "desktop", "backend", ".venv", "Scripts", "python.exe"),
         path.join(root, ".venv", "Scripts", "python.exe")]
      : [path.join(root, ".venv", "bin", "python"),
         path.join(root, "desktop", "backend", ".venv", "bin", "python")];
    const py = candidates.find((p) => fs.existsSync(p));
    if (!py) {
      showFatal(`未找到 Python venv（尝试过：\n${candidates.join("\n")}）\n请先按 README.md「开发起步」创建 venv 并安装 requirements-desktop.txt`);
      app.quit();
      throw new Error("venv not found");
    }
    return { cmd: py, args: ["-m", "desktop.backend"], cwd: root };
  }
  // 打包态：resources/backend/jiansuo-server（PyInstaller onedir）
  const exe = process.platform === "win32"
    ? path.join(process.resourcesPath, "backend", "jiansuo-server.exe")
    : path.join(process.resourcesPath, "backend", "jiansuo-server");
  return { cmd: exe, args: [], cwd: path.dirname(exe) };
}

function showFatal(message: string) {
  if (win) {
    win.webContents.executeJavaScript(
      `document.body.innerHTML=${JSON.stringify(`<div style="font-family:sans-serif;padding:40px">${message}</div>`)}`);
  } else {
    dialog.showErrorBox("FingertipR 启动失败", message);
  }
}

function startSidecar(onReady: (c: { port: number; token: string }) => void) {
  const { cmd, args, cwd } = sidecarCommand();
  // PYTHONIOENCODING=utf-8：Windows 管道默认 GBK，中文/非常用字符文件名 print 会崩 watcher 线程
  const child = spawn(cmd, args, {
    cwd,
    env: { ...process.env, PYTHONIOENCODING: "utf-8", PYTHONUTF8: "1" },
  });
  sidecar = child;

  const onFailure = (why: string) => {
    console.error(`[sidecar] ${why}`);
    conn = null;
    sidecar = null;
    if (!quitting && restartCount < 3) {
      restartCount++;
      setTimeout(() => startSidecar(onReady), 1000 * restartCount);  // 退避重启
    } else if (!quitting) {
      showFatal("后台服务多次启动失败，请重启应用。日志见数据目录 logs/。");
    }
  };

  child.on("error", (e) => onFailure(`spawn 失败: ${e.message}`));  // ENOENT/EACCES/签名拦截

  let buf = "";
  child.stdout!.on("data", (d) => {
    if (conn) return;  // 握手完成后不再累积（防日志撑内存）
    buf += d.toString();
    // 逐行解析直到拿到握手行（watcher 日志可能与握手行同帧到达）
    let nl: number;
    while ((nl = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, nl);
      buf = buf.slice(nl + 1);
      try {
        const parsed = JSON.parse(line);
        if (typeof parsed.port === "number" && parsed.token) {
          const c = { port: parsed.port as number, token: String(parsed.token) };
          conn = c;
          restartCount = 0;
          onReady(c);
          return;
        }
      } catch {
        /* 非握手行（日志），继续 */
      }
    }
  });
  child.stderr!.on("data", (d) => console.error("[sidecar]", d.toString().trim()));
  child.on("exit", (code) => { if (!quitting) onFailure(`退出 code=${code}`); });
}

function createWindow() {
  if (!conn) return;
  const { port, token } = conn;

  // 令牌注入：所有发向 sidecar 的请求自动带 X-JianSuo-Token
  session.defaultSession.webRequest.onBeforeSendHeaders(
    { urls: [`http://127.0.0.1:${port}/*`] },
    (details, cb) => {
      details.requestHeaders["X-JianSuo-Token"] = token;
      cb({ requestHeaders: details.requestHeaders });
    },
  );

  if (win) {  // 崩溃重启：复用窗口加载新端口，不开第二个窗口
    win.loadURL(`http://127.0.0.1:${port}/search`);
    return;
  }
  win = new BrowserWindow({
    width: 1280,
    height: 840,
    title: "FingertipR",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  win.on("closed", () => { win = null; });  // macOS 驻留：关窗置空，activate 时重建
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith("http")) shell.openExternal(url);
    return { action: "deny" };
  });
  win.loadURL(`http://127.0.0.1:${port}/search`);
}

// 原生文件夹选择对话框（设置页/向导用）
ipcMain.handle("pick-folder", async () => {
  const r = await dialog.showOpenDialog({ properties: ["openDirectory", "createDirectory"] });
  return r.canceled ? null : r.filePaths[0];
});

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (win) { if (win.isMinimized()) win.restore(); win.focus(); }
  });
  app.whenReady().then(() => startSidecar(createWindow));
}

// 窗口生命周期：Windows 关窗即退出；macOS 关窗驻留 Dock（sidecar 继续后台监控摄入），
// Cmd+Q 才走 before-quit 完全退出。点击 Dock 图标在无窗口时重建窗口。
if (process.platform === "darwin") {
  app.on("window-all-closed", () => { /* 驻留 Dock */ });
  app.on("activate", () => { if (!win && conn) createWindow(); });
} else {
  app.on("window-all-closed", () => app.quit());
}

// 信号路径（kill/终端关闭）默认不走 before-quit，转成正常退出流程让 sidecar 清理生效
process.on("SIGTERM", () => app.quit());
process.on("SIGINT", () => app.quit());

// 优雅退出：拦下 quit → SIGTERM sidecar → 退净或 3s 超时（SIGKILL 兜底）→ 真正退出
//（Windows 上 SIGTERM 即 TerminateProcess 强杀，等待逻辑保证句柄/文件锁释放后再退主进程）
let quitStarted = false;
app.on("before-quit", (e) => {
  if (quitStarted) return;  // 防重入
  quitting = true;
  if (!sidecar || sidecar.exitCode !== null || sidecar.signalCode) return;  // 已退
  e.preventDefault();
  quitStarted = true;
  const child = sidecar;
  const done = () => app.exit(0);
  child.once("exit", done);
  child.kill("SIGTERM");
  setTimeout(() => {
    try { child.kill("SIGKILL"); } catch { /* 已退 */ }
    done();
  }, 3000);
});

// 未捕获异常写日志（数据目录 logs/），便于排查问题
process.on("uncaughtException", (e) => {
  try {
    const dir = path.join(app.getPath("userData"), "logs");
    fs.mkdirSync(dir, { recursive: true });
    fs.appendFileSync(path.join(dir, "main-error.log"),
      `${new Date().toISOString()} ${e.stack}\n`);
  } catch { /* 忽略 */ }
});

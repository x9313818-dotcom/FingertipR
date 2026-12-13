# FingertipR local rebuild + reinstall (mirrors .github/workflows/desktop-release.yml)
# Usage: powershell -ExecutionPolicy Bypass -File desktop\reinstall-local.ps1
#        add -NoLaunch to skip launching the app after install
param(
    [switch]$NoLaunch
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot   # project root (parent of desktop/)

function Invoke-Step([string]$name, [scriptblock]$block) {
    Write-Host "==> $name"
    & $block
    if ($LASTEXITCODE -ne 0) { throw "step failed: $name (exit $LASTEXITCODE)" }
}

# 0. prerequisites
$venvPy = Join-Path $root 'desktop\backend\.venv\Scripts\python.exe'
foreach ($p in @(
    (Join-Path $root 'web\node_modules'),
    (Join-Path $root 'desktop\node_modules'),
    $venvPy,
    (Join-Path $root 'desktop\resources\bin\officecli.exe')
)) {
    if (-not (Test-Path $p)) { throw "missing prerequisite: $p" }
}

# 1. build web frontend -> desktop/resources/dist
Invoke-Step 'web build' {
    Push-Location (Join-Path $root 'web')
    try {
        npm run build
        if ($LASTEXITCODE -ne 0) { return }
        $resDist = Join-Path $root 'desktop\resources\dist'
        New-Item -ItemType Directory -Force $resDist | Out-Null
        Remove-Item -Recurse -Force "$resDist\*" -ErrorAction SilentlyContinue
        Copy-Item -Recurse 'dist\*' $resDist
    } finally { Pop-Location }
}

# 2. freeze python sidecar (PyInstaller)
Invoke-Step 'pyinstaller freeze' {
    Push-Location $root
    try {
        & $venvPy -m PyInstaller desktop\backend\jiansuo.spec `
            --distpath desktop\dist --workpath desktop\build --noconfirm | Select-Object -Last 3
    } finally { Pop-Location }
}

# 3. compile electron main + build NSIS installer
Invoke-Step 'electron-builder nsis' {
    Push-Location (Join-Path $root 'desktop')
    try {
        npm run build:electron
        if ($LASTEXITCODE -ne 0) { return }
        npx electron-builder --win nsis | Select-Object -Last 5
    } finally { Pop-Location }
}

# 4. stop running instances, then sync win-unpacked over the install dir
# Stop-Process 不等待退出，必须 Wait-Process——否则改名/覆盖撞上未释放的锁
#（2026-10-14 实踩：杀完立刻 Rename-Item 报访问被拒）。
# 进程名单含旧品牌 JianSuo——改名迁移期旧装实例可能仍在跑；两处杀进程共用此清单。
$procNames = @('FingertipR', 'JianSuo', 'jiansuo-server')
$procs = Get-Process -Name $procNames -ErrorAction SilentlyContinue
if ($procs) {
    Write-Host '==> stopping running FingertipR instances'
    $procs | Stop-Process -Force -PassThru | Wait-Process -Timeout 15 -ErrorAction SilentlyContinue
}

# 品牌改名（0.4.0 起 JianSuo → FingertipR）：旧安装目录只提示不自动删——
# 里面有旧版卸载器入口，删除属于额外破坏性操作，由用户自行决定。
# 数据目录 %APPDATA%\JianSuo 是 sidecar 索引所在，绝不在此列。
$legacyDst = "$env:LOCALAPPDATA\Programs\JianSuo"
if (Test-Path $legacyDst) {
    Write-Host '==> note: legacy install dir still present (JianSuo), remove manually if unwanted'
}

# 本机重装不走 NSIS 安装器：electron-builder NSIS 对同版本号重装静默不替换文件
# 且 exit 0（2026-10-14 三次实踩：两次 "installed OK" 假阳性 + 显式卸载后重装仍旧版；
# /S /D 全新目录实验直接挂起）。NSIS 只留给真实分发（用户首装/跨版本升级走标准路径），
# 开发循环要的是确定性。win-unpacked 就是安装器要落地的内容，/MIR 镜像覆盖；
# /XF 保留卸载器入口（Apps & Features 卸载字符串指向它，win-unpacked 不含此文件）。
# /R:1 /W:1：默认 /R:1000000 /W:30 遇文件锁会无限重试假死（MCP 客户端会从安装目录
# 反复 spawn 只读 sidecar 占用 exe 锁，实踩 robocopy 挂死）；快速失败后走改名兜底。
$src = Join-Path $root 'desktop\release\win-unpacked'
$dst = "$env:LOCALAPPDATA\Programs\FingertipR"
if (-not (Test-Path (Join-Path $src 'FingertipR.exe'))) { throw "win-unpacked not found: $src" }
Write-Host '==> syncing win-unpacked over installed dir'
robocopy $src $dst /MIR /XF 'Uninstall FingertipR.exe' /NFL /NDL /NJH /R:1 /W:1 | Out-Null
if ($LASTEXITCODE -ge 8) {
    # 兜底：MCP 客户端重 spawn 的 sidecar 仍占着旧文件。Windows 允许改名被占用的目录
    # （运行中进程句柄跟随改名后的路径），改名后原地全新拷入，与重生竞态彻底脱钩。
    Write-Host '==> install dir locked by respawned sidecar, renaming it aside'
    Get-Process -Name $procNames -ErrorAction SilentlyContinue |
        Stop-Process -Force -PassThru | Wait-Process -Timeout 15 -ErrorAction SilentlyContinue
    $aside = "$dst.old-$(Get-Date -Format 'yyyyMMddHHmmss')"
    Rename-Item $dst $aside
    robocopy $src $dst /E /NFL /NDL /NJH /R:1 /W:1 | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "robocopy failed even after rename-aside (exit $LASTEXITCODE)" }
}
# 顺手清既往改名残留（仍被运行中旧 sidecar 占用的删不掉，跳过等下次）
Get-Item "$dst.old-*" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

$installed = "$dst\FingertipR.exe"
if (-not (Test-Path $installed)) { throw "install check failed: $installed not found" }

# 覆盖校验：sidecar exe 哈希必须与本次 dist 构建一致——Test-Path 区分不了新旧
# 版本（旧版也在同一路径），假阳性的根因。
$distExe = Join-Path $root 'desktop\dist\backend\jiansuo-server.exe'
$instExe = "$dst\resources\backend\jiansuo-server.exe"
if ((Get-FileHash $distExe -Algorithm MD5).Hash -ne (Get-FileHash $instExe -Algorithm MD5).Hash) {
    throw "install check failed: installed sidecar exe != dist build (files not overwritten)"
}
Write-Host "==> installed OK ($installed, sidecar hash verified)"

# 5. launch + smoke check
if (-not $NoLaunch) {
    Write-Host '==> launching'
    # IDE 终端常带 ELECTRON_RUN_AS_NODE=1，子进程继承会让 Electron 以 node 模式秒退
    # 变量不存在时 Remove-Item Env: 会抛错（本机 safe-delete 钩子不受 -ErrorAction 抑制），先判存在
    if (Test-Path Env:ELECTRON_RUN_AS_NODE) { Remove-Item Env:ELECTRON_RUN_AS_NODE -Force }
    Start-Process $installed
    Start-Sleep -Seconds 12
    $running = Get-Process -Name 'FingertipR', 'jiansuo-server' -ErrorAction SilentlyContinue
    if ($running -and ($running.Name -contains 'jiansuo-server')) {
        Write-Host '==> smoke OK (app + sidecar running)'
    } else {
        throw 'smoke failed: jiansuo-server not running'
    }
}

Write-Host '==> done'

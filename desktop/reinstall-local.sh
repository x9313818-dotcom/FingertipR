#!/bin/bash
# FingertipR 本机重打包 + 重装（对齐 .github/workflows/desktop-release.yml）
# 用法: desktop/reinstall-local.sh          # 构建 + 安装 + 启动 + 冒烟
#       desktop/reinstall-local.sh --no-launch   # 只装不启
# 注意：应用包名跟随 productName（FingertipR）；数据目录与 sidecar 可执行文件仍是内部标识
#      （~/Library/Application Support/JianSuo、jiansuo-server），两者不随品牌改名。
set -euo pipefail

NO_LAUNCH=0
[ "${1:-}" = "--no-launch" ] && NO_LAUNCH=1

ROOT="$(cd "$(dirname "$0")/.." && pwd)"   # 项目根（desktop/ 的上级）
VENV_PY="$ROOT/desktop/backend/.venv/bin/python"
APP_SRC="$ROOT/desktop/release/mac-arm64/FingertipR.app"

step() { echo "==> $1"; }
fail() { echo "step failed: $1" >&2; exit 1; }

# 0. 前置检查
for p in \
    "$ROOT/web/node_modules" \
    "$ROOT/desktop/node_modules" \
    "$VENV_PY" \
    "$ROOT/desktop/resources/bin/officecli"; do
    [ -e "$p" ] || { echo "missing prerequisite: $p" >&2; exit 1; }
done
[ -x "$ROOT/desktop/resources/bin/officecli" ] || { echo "officecli not executable" >&2; exit 1; }

# 1. 构建前端 -> desktop/resources/dist
step 'web build'
(cd "$ROOT/web" && npm run build)
RES_DIST="$ROOT/desktop/resources/dist"
mkdir -p "$RES_DIST"
rm -rf "$RES_DIST"/* 2>/dev/null || true
cp -R "$ROOT/web/dist/"* "$RES_DIST"

# 2. PyInstaller 冻结 sidecar
step 'pyinstaller freeze'
(cd "$ROOT" && "$VENV_PY" -m PyInstaller desktop/backend/jiansuo.spec \
    --distpath desktop/dist --workpath desktop/build --noconfirm | tail -3)

# 3. 编译 electron 主进程 + 出 dmg（不签名）
step 'electron-builder dmg'
(cd "$ROOT/desktop" && npm run build:electron \
    && CSC_IDENTITY_AUTO_DISCOVERY=false npx electron-builder --mac dmg | tail -5)

[ -d "$APP_SRC" ] || fail "app bundle not found: $APP_SRC"

# 4. 停旧实例并安装
step 'stopping running FingertipR instances'
pkill -x FingertipR 2>/dev/null || true
pkill -x jiansuo-server 2>/dev/null || true
sleep 2

INSTALL_DIR="/Applications"
[ -w "$INSTALL_DIR" ] || INSTALL_DIR="$HOME/Applications"
mkdir -p "$INSTALL_DIR"
step "installing to $INSTALL_DIR/FingertipR.app"
rm -rf "$INSTALL_DIR/FingertipR.app"
cp -R "$APP_SRC" "$INSTALL_DIR/"

# 未签名自用：清隔离属性免 Gatekeeper 拦截（他人分发需签名公证，见 README）
xattr -dr com.apple.quarantine "$INSTALL_DIR/FingertipR.app" 2>/dev/null || true
echo "==> installed OK ($INSTALL_DIR/FingertipR.app)"

# 5. 启动 + 冒烟
if [ "$NO_LAUNCH" -eq 0 ]; then
    step 'launching'
    # open 会把调用方环境传给应用：VSCode 等 IDE 终端里 ELECTRON_RUN_AS_NODE=1 会让
    # Electron 以纯 Node 模式静默退出，必须剔除（与 README「开发起步」同一坑）
    env -u ELECTRON_RUN_AS_NODE open -a "$INSTALL_DIR/FingertipR.app"
    sleep 12
    if pgrep -x jiansuo-server >/dev/null; then
        echo '==> smoke OK (app + sidecar running)'
    else
        fail 'smoke: jiansuo-server not running（日志见 ~/Library/Application Support/JianSuo/logs/）'
    fi
fi

echo '==> done'

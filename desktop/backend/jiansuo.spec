# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec：FingertipR sidecar（onedir 模式，win/mac 共用；产物名 jiansuo-server 为内部标识）。

构建（必须在目标平台上执行，两平台产物互不通用；CI 按 matrix 各跑一份）：
  .venv/bin/python -m PyInstaller desktop/backend/jiansuo.spec --distpath desktop/dist --workpath desktop/build

注意：
- 只打 desktop/backend + 共享的 ingest/config；不带 torch/transformers；
- officecli 二进制不进 PyInstaller 产物（由 electron-builder 经 extraResources 放入 resources/bin/）；
- hiddenimports 覆盖 pymupdf 等动态导入；mcp 供 --mcp 智能体接入模式（SDK 内有动态导入）；
- SKILL.md 模板不经 PyInstaller datas（非 Python 资源），由 electron-builder 放 resources/skill/。
"""
from PyInstaller.utils.hooks import collect_submodules

block_cipher = None

import os
import glob
# PyInstaller 相对路径按 spec 文件所在目录解析：锚定仓库根
ROOT = os.path.abspath(os.path.join(SPECPATH, "..", ".."))

hidden = []
for pkg in ("pymupdf", "fitz", "docx", "pptx", "openpyxl", "sqlite_vec", "uvicorn", "mcp"):
    try:
        hidden += collect_submodules(pkg)
    except Exception:
        pass

# sqlite_vec 的原生扩展（vec0.dylib/dll/so）不会被打包器自动发现，手动收集
import sqlite_vec
_sv_dir = os.path.dirname(sqlite_vec.__file__)
vec_binaries = [(f, "sqlite_vec")
                for f in glob.glob(os.path.join(_sv_dir, "vec0.*"))
                if os.path.splitext(f)[1] in (".dylib", ".dll", ".so")]
assert vec_binaries, f"未找到 sqlite_vec 原生扩展（{_sv_dir}）"

a = Analysis(
    [os.path.join(SPECPATH, "__main__.py")],
    pathex=[ROOT],
    binaries=vec_binaries,
    datas=[],
    hiddenimports=hidden,
    hookspath=[],
    runtime_hooks=[],
    excludes=["torch", "transformers", "sentence_transformers", "qdrant_client", "websockets"],
    cipher=block_cipher,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="jiansuo-server",
    console=True,
)
coll = COLLECT(exe, a.binaries, a.zipfiles, a.datas, name="backend")

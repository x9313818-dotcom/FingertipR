"""项目共享配置：从 .env 读取，提供路径与服务地址常量。

桌面版正式运行时由 desktop/backend/desk_settings.apply() 在导入 ingest/* 之前补丁覆盖
（数据目录、知识目录、日志目录、officecli 路径等）；本文件的路径默认值只服务开发态与测试。
"""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

# 目录
DATA_DIR = ROOT / "data"
KNOWLEDGE_DIR = DATA_DIR / "knowledge"
THUMBS_DIR = DATA_DIR / "thumbs"
PAGES_DIR = DATA_DIR / "pages"
CHUNKS_DB = DATA_DIR / "chunks.db"
RETRIEVE_LOG = DATA_DIR / "retrieve-log.jsonl"
WEMM_MODEL_PATH = ROOT / "materials" / "we-mm-embedding-2b"

# 服务（开发态默认值；桌面版正式配置在用户目录 config.json，由 desk_settings.apply() 热补丁）
EMBEDDING_URL = os.environ.get("EMBEDDING_URL", "http://127.0.0.1:8010")

# embedding 统一 token 认证（远程调用场景）：
# 本机与远程同一策略，两端 .env 都配置；留空则服务侧不校验（向后兼容）。
# 服务侧支持逗号分隔多 token；客户端只发第一个（本机自用 token）。
EMBEDDING_TOKEN = os.environ.get("EMBEDDING_TOKEN", "").split(",")[0].strip()

# 分块（token）
PARENT_TOKENS = 1024   # 父块上限
CHILD_TOKENS = 450     # 子块上限
CHILD_OVERLAP = 60     # 硬切时的重叠（~13%）

# 召回
RECALL_MULTIPLIER = 5  # 召回 top_k × 5 候选

# 摄入（P3）
SOFFICE = os.environ.get(
    "SOFFICE_PATH", "/Applications/LibreOffice.app/Contents/MacOS/soffice"
)
# OfficeCLI（桌面版 Office 渲染后端；M0 起在本机评测中复用）
OFFICECLI_BIN = os.environ.get(
    "OFFICECLI_PATH", str(ROOT / "desktop" / "resources" / "bin" / "officecli")
)
SUPPORTED_EXTS = {
    ".md", ".pdf",
    ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt",
    ".jpg", ".jpeg", ".png", ".webp",
}
LEGACY_OFFICE = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx"}
PAGE_IMG_WIDTH = 1600   # 页图 JPEG 最大宽度（展示用）
PAGE_IMG_QUALITY = 80
ENC_IMG_WIDTH = int(os.environ.get("ENC_IMG_WIDTH", "512"))  # 送 WeMM 编码前的缩放宽度（Mac 实测 512px 召回与 896 持平，编码提速 3.3×）
THUMB_WIDTH = 320       # 卡片缩略图宽度
MAX_RENDER_PAGES = 200  # 超过则仅渲染首页，命中页由服务层懒渲染
WATCH_DEBOUNCE_S = 2.0  # watcher 写入稳定等待

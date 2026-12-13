"""页图与缩略图渲染：PDF(pymupdf) / 图片文档(PIL) → data/pages/<file_hash>/p<N>.jpg、data/thumbs/<file_hash>.jpg。

体积控制：页图 JPEG 质量 80、宽 ≤1600px；超过 MAX_RENDER_PAGES 页仅渲染首页（命中页懒渲染留给服务层）。
"""
import io
from pathlib import Path

from PIL import Image
from config.settings import (
    ENC_IMG_WIDTH, MAX_RENDER_PAGES, PAGE_IMG_QUALITY, PAGE_IMG_WIDTH,
    PAGES_DIR, THUMB_WIDTH, THUMBS_DIR,
)


def downscale_for_encode(blob: bytes) -> bytes:
    """编码输入预处理：完整解码验证（WMF/EMF 等 PIL 不支持的格式在此抛错由调用方跳过），
    统一输出 ≤ENC_IMG_WIDTH（默认 512px）JPEG——WeMM 编码耗时与像素数近似成正比，
    512px 实测 2.9s/张（Mac，约为 896px 的 1/3.3，召回持平；验证记录 enc512-validate.json 在 Mac 仓库）。"""
    with Image.open(io.BytesIO(blob)) as img:
        img.load()  # open 是惰性的，强制解码以暴露不支持的格式
        im = img if img.width <= ENC_IMG_WIDTH else img.resize(
            (ENC_IMG_WIDTH, round(img.height * ENC_IMG_WIDTH / img.width)), Image.LANCZOS)
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=85)
        return buf.getvalue()


def _save_jpg(img: Image.Image, out: Path, width: int):
    if img.width > width:
        img = img.resize((width, round(img.height * width / img.width)), Image.LANCZOS)
    img.convert("RGB").save(out, "JPEG", quality=PAGE_IMG_QUALITY)


def render_pdf_pages(pdf: Path, file_hash: str, extra_pages: list[int] | None = None) -> dict[int, str]:
    """渲染 PDF 页为页图，返回 {页号: 相对路径}。extra_pages 为超限文档仍需渲染的页（扫描页等）。"""
    import pymupdf

    out_dir = PAGES_DIR / file_hash
    out_dir.mkdir(parents=True, exist_ok=True)
    result = {}
    with pymupdf.open(str(pdf)) as doc:
        n = len(doc)
        pages = set(range(1, n + 1)) if n <= MAX_RENDER_PAGES else {1}
        pages |= {p for p in (extra_pages or []) if 1 <= p <= n}
        for pno in sorted(pages):
            page = doc[pno - 1]
            zoom = PAGE_IMG_WIDTH / page.rect.width
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            out = out_dir / f"p{pno}.jpg"
            _save_jpg(img, out, PAGE_IMG_WIDTH)
            result[pno] = str(out.relative_to(PAGES_DIR.parent))
    return result


def render_image_doc(src: Path, file_hash: str) -> dict[int, str]:
    """图片文档：原图缩放为 p1 页图。"""
    out_dir = PAGES_DIR / file_hash
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "p1.jpg"
    with Image.open(src) as img:
        _save_jpg(img, out, PAGE_IMG_WIDTH)
    return {1: str(out.relative_to(PAGES_DIR.parent))}


def make_thumb(page1: Path, file_hash: str) -> str | None:
    """首页页图 → 卡片缩略图（宽 ≤320px JPEG）。返回相对路径。"""
    out = THUMBS_DIR / f"{file_hash}.jpg"
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    with Image.open(page1) as img:
        _save_jpg(img, out, THUMB_WIDTH)
    return str(out.relative_to(THUMBS_DIR.parent))


def cleanup_assets(file_hash: str):
    """删除一个文件的缩略图与页图目录。"""
    import shutil

    (THUMBS_DIR / f"{file_hash}.jpg").unlink(missing_ok=True)
    shutil.rmtree(PAGES_DIR / file_hash, ignore_errors=True)

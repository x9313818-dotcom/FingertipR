"""文档加载器：md / pdf / Office 新老格式 / 图片。

统一返回 dict：
- text:        [{"text": str, "page": int | None}]   走 chunker 的文本块
- images:      [{"bytes": bytes, "page": int | None}] 嵌入图片，直接送图像编码
- render_pdf:  Path | None   用于页图/缩略图渲染的 PDF（原 pdf 或转换产物）
- render_temp: bool          render_pdf 是否为临时产物（管线用完删除）
- embed_pages: list[int]     render_pdf 中需整页渲染并编码的页（扫描页/含图页）
- image_doc:   bool          图片文档：原图即页图与缩略图来源

老格式 .doc/.xls/.ppt：LibreOffice 转新格式后递归走对应管线。
"""
import re
import subprocess
import tempfile
from pathlib import Path

import pypdf

from config.settings import LEGACY_OFFICE, SOFFICE

# 可插拔 Office 渲染后端：FingertipR 桌面版注入 officecli 实现（见 desktop/backend/render_office.py），
# 默认 None = 本机版 LibreOffice 路径（行为不变）。
# 注入后：Office 文件不再转 PDF——页图由 renderer 直出、docx 不做页码映射（引用到文件级）、
# 老格式 .doc/.xls/.ppt 不支持。
# renderer 接口：page_count(src, suffix) -> int（0=未知，懒渲染按需探测）；
#                render_page(src, suffix, page, out_dir) -> Path | None
_OFFICE_RENDERER = None


def set_office_renderer(renderer) -> None:
    global _OFFICE_RENDERER
    _OFFICE_RENDERER = renderer


def load_md(path: Path) -> dict:
    text = path.read_text(encoding="utf-8", errors="replace")
    # 按标题与空行切块，保留标题行作为块开头
    parts = re.split(r"(?m)(?=^#{1,6}\s)|\n\s*\n", text)
    return _result(text=[{"text": p.strip(), "page": None} for p in parts if p.strip()])


# ---------- PDF ----------

def _page_readable(text: str) -> bool:
    """中文 PDF 文本层可靠性：过短=扫描件；乱码率高=字体子集嵌入。"""
    t = text.strip()
    if len(t) < 20:
        return False
    # 乱码判定数的是 U+FFFD（replacement char）——字体子集嵌入的 PDF 抽出来全是它。
    # 2026-10-16 审查 P0：此处曾丢字符写成 count("")，Python 中 str.count("") 恒返回
    # len+1 → 乱码率恒 >0.01 → 任何 PDF 文本层恒判不可读，文本从未入库（生产库实证）。
    if t.count("\ufffd") / len(t) > 0.01:
        return False
    non_space = sum(1 for c in t if not c.isspace())
    return non_space / len(t) > 0.5


def load_pdf(path: Path) -> dict:
    """可读页抽文本；不可读页（扫描件）与含图页记入 embed_pages 走整页渲染编码。"""
    import pymupdf

    text_blocks, embed_pages = [], []
    with pypdf.PdfReader(str(path)) as reader:
        page_texts = [(p.extract_text() or "") for p in reader.pages]
    with pymupdf.open(str(path)) as doc:
        for i, text in enumerate(page_texts, start=1):
            if _page_readable(text):
                text_blocks.append({"text": text, "page": i})
                if doc[i - 1].get_images():  # 含图页补整页渲染图，保留图表上下文
                    embed_pages.append(i)
            else:
                embed_pages.append(i)
    return _result(text=text_blocks, render_pdf=path, embed_pages=embed_pages)


# ---------- Office 新格式 ----------

def load_docx(path: Path) -> dict:
    """段落+表格按文档顺序抽文本；嵌入图片直接抽取（page=None，由管线定位页码）。"""
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = docx.Document(str(path))
    blocks = []
    for child in doc.element.body.iterchildren():
        if child.tag.endswith("}p"):
            t = Paragraph(child, doc).text.strip()
            if t:
                blocks.append({"text": t, "page": None})
        elif child.tag.endswith("}tbl"):
            rows = [" | ".join(c.text.strip() for c in r.cells) for r in Table(child, doc).rows]
            if any(rows):
                blocks.append({"text": "\n".join(rows), "page": None})
    images, has_vector_art = [], False
    for p in doc.part.package.parts:
        # 只取正文媒体目录，排除 docProps/thumbnail.jpeg 等缩略图部件
        if not (p.content_type.startswith("image/") and "/word/media/" in p.partname):
            continue
        if _decodable(p.blob):
            images.append({"bytes": p.blob, "page": None})
        else:
            # WMF/EMF 等矢量图 PIL 解不了（投标文件里的 visio 拓扑图/公式常见）——
            # 不送编码也不计错误，由页图渲染兜底保证视觉内容不丢
            has_vector_art = True
    pdf = convert_with_soffice(path, "pdf")
    if pdf is None:  # 桌面版渲染后端：页图由 renderer 直出，docx 无页码概念（引用到文件级）
        return _result(text=blocks, images=images, render_office=True,
                       office_pages=_OFFICE_RENDERER.page_count(path, ".docx"),
                       # docx 无页码映射，含不可解码图时整文档页图编码兜底（同 pptx 视觉不丢口径）
                       embed_all_pages=has_vector_art)
    _map_pages(pdf, blocks)  # docx 无页码概念：在转换出的 PDF 中定位块首片段
    return _result(text=blocks, images=images, render_pdf=pdf, render_temp=True)


def _map_pages(pdf: Path, blocks: list[dict]):
    """尽力把文本块映射到 PDF 页码（搜索块首 15 个非空白字符），失败保持 None。"""
    import pymupdf

    with pymupdf.open(str(pdf)) as doc:
        for b in blocks:
            snippet = re.sub(r"\s+", "", b["text"])[:15]
            if len(snippet) < 4:
                continue
            for pno in range(len(doc)):
                if doc[pno].search_for(snippet):
                    b["page"] = pno + 1
                    break


def load_workbook_safe(path: Path, **kw):
    """openpyxl 加载的两个实机兜底（2026-09-15 某台机器真实样本）：
    - 假 .xlsx（老版 .xls OLE2 内容改了扩展名）：检出文件头，抛可操作的中文错误；
    - WPS 等生成的损坏样式表（"expected <class 'openpyxl.styles.fills.Fill'>"）：
      清洗 styles.xml 的 <fills> 后重试——文本抽取/维度计算不依赖填充样式。
    """
    import openpyxl
    import zipfile

    try:
        return openpyxl.load_workbook(str(path), **kw)
    except zipfile.BadZipFile:
        with open(path, "rb") as f:
            head = f.read(8)
        if head.startswith(b"\xd0\xcf\x11\xe0"):  # OLE2 复合文档魔数 = 老版 .xls
            raise UnsupportedFormatError(
                f"该文件实际是老版 .xls 格式（仅扩展名为 .xlsx），"
                f"请用 Excel/WPS 另存为 .xlsx: {path.name}") from None
        raise
    except Exception as e:
        if "openpyxl.styles" not in str(e):
            raise
    fixed_dir = Path(tempfile.mkdtemp(prefix="xlsx-fix-"))
    try:
        fixed = _neutralize_styles(path, fixed_dir)
        return openpyxl.load_workbook(str(fixed), **kw)
    finally:
        import shutil
        shutil.rmtree(fixed_dir, ignore_errors=True)


def _neutralize_styles(src: Path, out_dir: Path) -> Path:
    """复制 xlsx 并把 styles.xml 的 <fills> 换成等长的全 none fill。
    等长是为了 cellXfs 里的 fillId 索引不越界；其余条目原样保留。"""
    import zipfile

    out = out_dir / src.name
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/styles.xml":
                xml = data.decode("utf-8", errors="replace")
                m = re.search(r'<fills[^>]*\bcount="(\d+)"', xml)
                n = max(int(m.group(1)), 2) if m else 2
                fills = (f'<fills count="{n}">'
                         + '<fill><patternFill patternType="none"/></fill>' * n
                         + '</fills>')
                xml = re.sub(r"<fills\b.*?</fills>", fills, xml, flags=re.S)
                data = xml.encode("utf-8")
            zout.writestr(item, data)
    return out


MAX_XLSX_TEXT_ROWS = 20000  # 单 sheet 文本抽取行数上限（数据导出表截断兜底）


def load_xlsx(path: Path) -> dict:
    """按可见 sheet+行块抽文本；页图一律由 renderer 全量渲染并全页编码。
    - 隐藏 sheet 不抽文本：页图渲染（officecli html）天然不含隐藏 sheet，口径一致——
      backup/模板类隐藏 sheet 检索得到却在原文件不可见（2026-09-18 实机案例）。
    - 不设「复杂 sheet」门槛：表格的视觉版式本身就是检索特征（清单/规格表靠图像路召回、
      卡片靠页图识别），本地 html+PIL 渲染 ~3s 零外部依赖，门槛省的成本远小于丢图像路的
      损失（2026-09-19 实机案例：7 列 103 行的可见设备清单被「合并>5 或列>12」判为简单表，
      整文件丢图像路与缩略图）。
    - 单 sheet 文本超 MAX_XLSX_TEXT_ROWS 行截断（2026-09-28 审查：数据导出表无上限会
      内存/耗时爆炸）。"""
    wb = load_workbook_safe(path, read_only=True, data_only=True)  # read_only 流式：大表不整簿物化
    blocks = []
    truncated = False
    for ws in wb.worksheets:
        if ws.sheet_state != "visible":
            continue
        rows = []
        for row in ws.iter_rows(values_only=True, max_row=MAX_XLSX_TEXT_ROWS):
            rows.append(" | ".join("" if c is None else str(c) for c in row).rstrip(" |"))
        if ws.max_row and ws.max_row > MAX_XLSX_TEXT_ROWS:
            truncated = True  # 数据导出表级行数：截断防内存/耗时爆炸，页图侧另有页数上限
        rows = [r for r in rows if r.strip()]
        for i in range(0, len(rows), 40):  # 每 40 行一个语义块
            blocks.append({"text": f"[{ws.title}]\n" + "\n".join(rows[i : i + 40]), "page": None})
    wb.close()
    if truncated:
        print(f"  [load] {path.name} 文本抽取超 {MAX_XLSX_TEXT_ROWS} 行/sheet 上限，尾部截断",
              flush=True)
    return _result(text=blocks, render_office=True, office_pages=0, embed_all_pages=True)


def _decodable(blob: bytes) -> bool:
    """PIL 能否完整解码（WMF/EMF 等矢量格式不能）。"""
    import io
    from PIL import Image

    try:
        with Image.open(io.BytesIO(blob)) as img:
            img.load()
        return True
    except Exception:
        return False


def load_pptx(path: Path) -> dict:
    """按 slide 抽文本（page=slide 号）；可解码的嵌入图片直接抽取（与同页文字共享页码）；
    含**不可解码**图片（WMF/EMF 等）的 slide 记入 embed_pages 整页渲染编码——
    视觉内容经 LibreOffice 渲染兜底，不丢。
    文字过少（<15 字）的 slide 不单独成块，并入下一页——标题页/过渡页独立成块
    只会产生"算力的"式碎片 chunk，短文本向量靠近质心会虚高相似度、污染检索。"""
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    prs = Presentation(str(path))
    blocks, images, embed_pages = [], [], []
    carry = ""  # 上一页过短的文字，并入本页
    for idx, slide in enumerate(prs.slides, start=1):
        texts = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                t = shape.text_frame.text.strip()
                if t:
                    texts.append(t)
            elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                try:
                    blob = shape.image.blob
                except ValueError:
                    blob = None  # 链接图片（未嵌入）：取不到 blob，走整页渲染兜底
                if blob is not None and _decodable(blob):
                    images.append({"bytes": blob, "page": idx})
                else:
                    embed_pages.append(idx)
            if getattr(shape, "has_table", False) and shape.has_table:
                rows = [" | ".join(c.text.strip() for c in r.cells) for r in shape.table.rows]
                texts.append("\n".join(rows))
        text = "\n\n".join([t for t in [carry, *texts] if t])
        carry = ""
        if text and len(text) < 15 and idx < len(prs.slides):
            carry = text  # 过短：挂到下一页
        elif text:
            blocks.append({"text": text, "page": idx})
    if carry:  # 末页过短文字：并入前块，页码保持末页
        if blocks:
            blocks[-1]["text"] += "\n\n" + carry
        else:
            blocks.append({"text": carry, "page": len(prs.slides)})
    pdf = convert_with_soffice(path, "pdf")
    if pdf is None:  # 桌面版：页图由 renderer 直出，页序=slide 号（双方均含隐藏页，天然对齐）
        return _result(text=blocks, images=images, embed_pages=embed_pages,
                       render_office=True, office_pages=len(prs.slides))
    return _result(text=blocks, images=images, render_pdf=pdf, render_temp=True,
                   embed_pages=embed_pages)


# ---------- 图片 ----------

def load_image(path: Path) -> dict:
    return _result(images=[{"bytes": path.read_bytes(), "page": 1}], image_doc=True)


# ---------- 老格式与转换 ----------

def convert_with_soffice(src: Path, to_fmt: str) -> Path | None:
    """LibreOffice headless 转换，产物放临时目录。独立 profile 防并发锁。
    桌面版渲染后端注入后返回 None（Office 页图由 renderer 直出，无需 PDF 中间层）。"""
    if _OFFICE_RENDERER is not None:
        return None
    outdir = Path(tempfile.mkdtemp(prefix="ingest-"))
    subprocess.run(
        [SOFFICE, "--headless", "-env:UserInstallation=file:///tmp/lo-profile-ingest",
         "--convert-to", to_fmt, "--outdir", str(outdir), str(src)],
        check=True, timeout=180, capture_output=True,
    )
    out = outdir / f"{src.stem}.{to_fmt}"
    if not out.exists():
        raise RuntimeError(f"LibreOffice 转换失败: {src.name} → {to_fmt}")
    return out


def _load_legacy(path: Path) -> dict:
    if _OFFICE_RENDERER is not None:
        raise UnsupportedFormatError(
            f"桌面版暂不支持老格式（{path.suffix}），请先另存为新格式（.docx/.xlsx/.pptx）")
    new = convert_with_soffice(path, LEGACY_OFFICE[path.suffix.lower()].lstrip("."))
    try:
        return load(new)
    finally:
        if new.suffix.lower() != ".pdf":  # pdf 产物由管线清理
            new.unlink(missing_ok=True)


def _result(text=None, images=None, render_pdf=None, render_temp=False,
            embed_pages=None, image_doc=False,
            render_office=False, office_pages=0, embed_all_pages=False) -> dict:
    return {
        "text": text or [], "images": images or [],
        "render_pdf": render_pdf, "render_temp": render_temp,
        "embed_pages": embed_pages or [], "image_doc": image_doc,
        # 桌面版渲染后端（officecli）：页图由 renderer 直出 PNG；office_pages=0 表示未知（懒探测）；
        # embed_all_pages=True 时全部页图都送图像编码（xlsx 全量页图用，页码=渲染顺序号）
        "render_office": render_office, "office_pages": office_pages,
        "embed_all_pages": embed_all_pages,
    }


LOADERS = {
    ".md": load_md, ".pdf": load_pdf,
    ".docx": load_docx, ".xlsx": load_xlsx, ".pptx": load_pptx,
    ".doc": _load_legacy, ".xls": _load_legacy, ".ppt": _load_legacy,
    ".jpg": load_image, ".jpeg": load_image, ".png": load_image, ".webp": load_image,
}


class UnsupportedFormatError(ValueError):
    """文件内容不是扩展名所示的新格式（如 OLE2 老格式改了后缀）——确定性不摄入。"""


class CorruptFileError(ValueError):
    """文件内容损坏/容器不完整，无法读取——确定性不摄入。"""


# 第三方库（openpyxl/python-docx/pymupdf）已知确定性损坏形态的异常文案，在 load() 边界
# 统一转译为 CorruptFileError——「这是确定性失败」的知识收口在 loaders 一层，
# 上层（pipeline）只做 isinstance 判定，不反解第三方消息文本（2026-10-16 审查共识：
# 文案随依赖升级变化，隔层字符串匹配会在升级后静默退化为每次启动全价重试）
_CORRUPT_PATTERNS = (
    "File is not a zip file",      # openpyxl/OOXML 容器损坏
    "Package not found",           # python-docx 包损坏/保存半成品
    "Could not read Null object",  # pymupdf 结构损坏
)


def load(path: Path) -> dict:
    loader = LOADERS.get(path.suffix.lower())
    if loader is None:
        raise UnsupportedFormatError(f"暂不支持的格式: {path.suffix}")
    try:
        return loader(path)
    except (UnsupportedFormatError, CorruptFileError):
        raise
    except Exception as e:
        if any(p in str(e) for p in _CORRUPT_PATTERNS):
            raise CorruptFileError(str(e)) from e
        raise

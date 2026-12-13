"""Office 渲染适配层（officecli 后端）：Office 文件 → 页图 PNG，替代 LibreOffice 转换链路。

实测约束（2026-09-01 spike，当时 officecli v1.0.146；现行 pin 见 CI 的 OFFICECLI_VERSION，
Windows 与 macOS 各自按实测版本固定）：
- 逐页调用 `-o 文件.png`（`-o 目录` 批量模式误报 No headless browser）
- 每页 spawn 一次系统浏览器（~3-5s/页），用 max_workers 并发摊薄
- 冷启动可能渲出豆腐块/空白 → 出图后校验（尺寸 + 墨迹率），失败重试 1 次
- pptx 隐藏页参与页序编号（与页图自洽，引用页码以本后端为准）
- docx 超页请求返回空白图不报错 → 探测到连续空白页即视为结束
- docx 超页也可能反复重吐同一页图（含坏图文档实测，2026-09-16）→ 连续 2 页逐字节相同即终止
- xlsx 不走 screenshot 模式：逐区间调用都整簿重转换 + spawn 浏览器（多 sheet 工作簿单区间
  实测 ~100s），且有 4000px capture ceiling、非 A1 锚定区间 exit 0 假成功（产出数百字节
  损坏小图）、跨调用缓存串图等一串不可靠（2026-09-18 本机实测）。改走「html 模式整簿一次
  转换（纯 .NET、不依赖浏览器，~3s）→ 解析内联样式表格模型 → PIL 自绘页图」，
  零外部进程依赖（headless 浏览器路线还实测踩过 Edge 自动更新切换期静默哑掉的坑）
- subprocess 必须显式 encoding="utf-8" + errors="replace"：text=True 默认走系统 locale
  （中文 Windows=GBK），officecli 输出非 GBK 字节时 _readerthread 崩溃、渲染静默失败（某台机器实踩）

依赖：officecli 二进制（desktop/resources/bin/，CI 按平台下载，版本 pin）；
系统浏览器（Windows=Edge 保底，mac 需 Chrome/Edge/Firefox）。
"""
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path

from config.settings import OFFICECLI_BIN

MIN_PNG_BYTES = 5 * 1024   # 小于此视为渲染失败（空白/异常页）
MIN_INK_RATIO = 0.002      # 墨迹率阈值：低于此视为空白页
MAX_BLANK_TOLERANCE = 1    # docx 探测结束允许的连续空白页数


def _run(args: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    # 显式 UTF-8 + replace：text=True 默认走系统 locale（中文 Windows=GBK），
    # officecli 输出含非 GBK 字节时 _readerthread 直接 UnicodeDecodeError 崩掉，
    # 输出丢失、渲染静默失败（错误信息为空）——实机踩过（2026-09-15 中文 Windows 某台机器）
    return subprocess.run(args, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


_DOTNET_EXC_RE = re.compile(r"(?:Unhandled exception[.:]?\s*)?(System\.[\w.]*Exception[^\n]*)")


def _err_text(r: subprocess.CompletedProcess, limit: int = 200) -> str:
    """从 officecli 输出提取有诊断价值的错误摘要。
    .NET 未处理异常的有用信息在第一行（System.XxxException: 消息），尾部是调用栈底
    （System.CommandLine 管道样板）——截尾会让错误记录只剩 '...InvocationPipeline.Invoke'
    这类无法定位的片段（2026-09-28 实机：xlsx html 转换瞬时失败，记录毫无信息量）。
    含异常行取异常行（保留头部），否则取尾部（officecli 自有报错一般在末尾）。"""
    text = (r.stderr or r.stdout or "").strip()
    m = _DOTNET_EXC_RE.search(text)
    if m:
        return m.group(1).strip()[:limit]
    return text[-limit:]


def _ink_ratio(png: Path) -> float:
    """非近白像素占比（灰度 < 0.85）。空白页 ≈ 0。"""
    import numpy as np
    from PIL import Image
    a = np.asarray(Image.open(png).convert("L"), dtype=np.float32) / 255.0
    return float((a < 0.85).mean())


def _check(png: Path) -> str:
    """ok / blank（文件正常但内容空）/ failed（未产出或损坏）。
    解码异常归 failed：≥5KB 的损坏 PNG（officecli exit 0 假成功有过先例）若让 PIL 异常
    穿透，render_pptx 的 pool.map 首个异常会炸掉整文件全部页图（2026-09-28 审查）。"""
    if not png.exists() or png.stat().st_size < MIN_PNG_BYTES:
        return "failed"
    try:
        return "blank" if _ink_ratio(png) < MIN_INK_RATIO else "ok"
    except Exception:
        return "failed"


def _shot(src: Path, page_args: list[str], out: Path, accept_blank: bool = False,
          timeout: int = 300) -> tuple[str, str]:
    """单页截图 + 校验 + 1 次重试。返回 (ok/blank/failed, 错误信息)。"""
    status, err = "failed", ""
    for attempt in range(2):
        out.unlink(missing_ok=True)
        try:
            r = _run([OFFICECLI_BIN, "view", str(src), "screenshot", *page_args, "-o", str(out)],
                     timeout=timeout)
        except subprocess.TimeoutExpired:
            # 超时只判当前页失败，绝不抛出炸掉整文件渲染；超时多为确定性慢，不重试
            return "failed", f"截图超时（{timeout}s）"
        err = _err_text(r, 300)
        status = _check(out) if r.returncode == 0 else "failed"
        # officecli 渲染失败也可能 exit=0（如超截图上限），无产出文件即 failed
        if status == "ok" or (status == "blank" and accept_blank):
            break
        if "capture ceiling" in err:
            break  # 尺寸超限是确定性错误，重试无意义
        time.sleep(1)
    return status, err


# ---------- pptx ----------

def pptx_page_count(src: Path) -> int:
    """outline 首行 'File: ... | N slides'（含隐藏页）。"""
    r = _run([OFFICECLI_BIN, "view", str(src), "outline"])
    m = re.search(r"\|\s*(\d+)\s*slides", r.stdout)
    if not m:
        raise RuntimeError(f"无法解析页数: {src.name}: {r.stdout[:100]} {r.stderr[:100]}")
    return int(m.group(1))


def render_pptx(src: Path, out_dir: Path, max_workers: int = 3,
                failures: list[str] | None = None) -> dict[int, str]:
    """逐页截图，返回 {页号: 路径}。页号含隐藏页（officecli 页序）。
    failures 非 None 时收集重试后仍失败的页（pipeline 记 ingest_errors 浮出统计页——
    否则单页静默缺失，文件「摄入成功」永远 skipped_exists，图像路缺口无人知晓）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    n = pptx_page_count(src)
    t0 = time.time()

    def one(p: int):
        out = out_dir / f"p{p}.png"
        status, _ = _shot(src, ["--page", str(p)], out, accept_blank=True)  # 空白 slide 是合法内容
        return p, status

    result: dict[int, str] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for p, status in pool.map(one, range(1, n + 1)):
            if status != "failed":
                result[p] = str(out_dir / f"p{p}.png")
            else:
                print(f"  [render] {src.name} 第{p}页渲染失败（重试后仍失败）", flush=True)
                if failures is not None:
                    failures.append(f"第{p}页")
    print(f"[render] {src.name}: {len(result)}/{n} 页, {time.time()-t0:.0f}s", flush=True)
    return result


# ---------- docx ----------

def render_docx(src: Path, out_dir: Path, max_pages: int = 300,
                failures: list[str] | None = None) -> dict[int, str]:
    """逐页截图直到空白页（越界）或 max_pages。浏览器流式分页，无总页数 API，空白即终止。
    页码映射（文本→页）不在此层：桌面版由 Electron Chromium DOM 测量补齐（M2 spike）。
    越界时 officecli 也可能反复重吐同一页图而非空白（含坏图的文档实测如此）——
    连续 2 页与前页逐字节相同即视为文档结束（真实文档三连完全相同的页几乎不存在）。
    failures 非 None 时收集「连续失败截断」（embed_all_pages 的 docx 无页级差集检查，
    第 N 页起页图静默全缺曾无任何记录，2026-09-28 审查）。"""
    import hashlib

    out_dir.mkdir(parents=True, exist_ok=True)
    result: dict[int, str] = {}
    blanks = 0
    fails = 0
    repeats = 0
    last_hash = ""
    t0 = time.time()
    p = 1
    while (p <= max_pages and blanks <= MAX_BLANK_TOLERANCE and fails < 3
           and repeats < 2):
        out = out_dir / f"p{p}.png"
        status, _ = _shot(src, ["--page", str(p)], out)  # docx 空白页=越界信号，不接受
        if status == "ok":
            h = hashlib.md5(out.read_bytes()).hexdigest()
            if h == last_hash:
                repeats += 1
                out.unlink(missing_ok=True)  # 重吐页不入库（编码浪费 API 且制造重复 chunk）
            else:
                result[p] = str(out)
                repeats = 0
            last_hash = h
            blanks = 0
            fails = 0
        elif status == "blank":
            blanks += 1
            out.unlink(missing_ok=True)
        else:  # failed：可能是瞬时故障，不计入越界，但连续 3 次放弃
            fails += 1
            out.unlink(missing_ok=True)
        p += 1
    if fails >= 3:
        print(f"  [render] {src.name} 第{p - 3}页起连续 3 次渲染失败，终止（后续页缺失）", flush=True)
        if failures is not None:
            failures.append(f"第{p - 3}页起连续失败截断")
    print(f"[render] {src.name}: {len(result)} 页, {time.time()-t0:.0f}s", flush=True)
    return result


# ---------- xlsx ----------
# xlsx 页图 = officecli html 模式整簿一次转换（纯 .NET 转换、不依赖浏览器，~3s）
# → 解析表格模型（样式全内联：列宽/行高/合并/填充/边框/字号）→ PIL 自绘页图。
# 全程零外部进程依赖（浏览器 headless 路线实测踩过 Edge 自动更新切换期静默哑掉的坑：
# exit 0、零输出、零产出，2026-09-18 本机 v152→v153）。
# officecli html 结构（实测）：每个可见 sheet 一个 <table>（隐藏 sheet 不进 html，自然跳过，
# 文本抽取同口径也只抽可见 sheet）；列宽在 <colgroup><col style="width:Xpt">（首列是行号列，跳过）；
# 行 <tr data-row="sheetIdx-行号" style="height:Xpt">，表头行带 data-frozen="1"；
# 单元格 <td colspan rowspan style="...">，显式边框是内联 border-{side}:Npx solid #色。

_PT2PX = 96 / 72
_SHEET_W_PX = 3200       # 页图目标宽度上限（展示 1600 / 编码 512，富余）；超出整体缩放
_SEG_BUDGET_PX = 6000    # 单张页图高度预算，超出按行分段（冻结表头带进每段）
MAX_XLSX_PAGES = 60      # xlsx 区域图总页数上限（≈2.4 万行），超出截断并记 failures——
                         # 无上限时数据导出表可产出数百张页图，wemm 40s/批烧数十分钟 API（审查发现）

_HEIGHT_RE = re.compile(r'height:\s*([\d.]+)pt')
_WIDTH_RE = re.compile(r'width:\s*([\d.]+)pt')
_TAB_RE = re.compile(r'data-sheet="(\d+)" role="tab"[^>]*>([^<]+)')
_FONTSIZE_RE = re.compile(r'font-size:\s*([\d.]+)(pt|px)')
_BOLD_RE = re.compile(r'font-weight:\s*(bold|[6-9]00)')
_COLOR_RE = {
    "color": re.compile(r'(?:^|;)color:\s*(#[0-9a-fA-F]{3,6}|rgb\([^)]*\))'),
    "bg": re.compile(r'background:\s*(#[0-9a-fA-F]{3,6}|rgb\([^)]*\))'),
}
_ALIGN_RE = re.compile(r'text-align:\s*(left|center|right)')
_VALIGN_RE = re.compile(r'vertical-align:\s*(top|middle|bottom)')
_BORDER_RE = re.compile(
    r'border-(top|left|right|bottom):\s*(\d+)px\s+\w+\s+(#[0-9a-fA-F]{3,6}|rgb\([^)]*\))')


class _SheetHTMLParser(HTMLParser):
    """从 officecli html 提取每个 sheet 的表格模型。
    sheets: [{cols: [宽pt], rows: [{idx, h(pt), frozen, cells: [{text, colspan, rowspan, style}]}]}]
    只收数据格 <td>（<th> 是 officecli 加的列字母头，不绘）；行凭 data-row 前缀归 sheet。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.sheets: list[dict] = []
        self._table_idx = -1
        self._row: dict | None = None
        self._cell: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table":
            self._table_idx += 1
            self.sheets.append({"cols": [], "rows": []})
        elif tag == "col" and self._table_idx >= 0:
            if "row-header-col" in a.get("class", ""):
                return
            m = _WIDTH_RE.search(a.get("style", ""))
            self.sheets[-1]["cols"].append(float(m.group(1)) if m else 64.0)
        elif tag == "tr" and "data-row" in a:
            si, _ = a["data-row"].split("-", 1)
            m = _HEIGHT_RE.search(a.get("style", ""))
            self._row = {"sheet": int(si), "h": float(m.group(1)) if m else 15.0,
                         "frozen": "data-frozen" in a, "cells": []}
        elif tag == "td" and self._row is not None:
            try:  # 非法 colspan/rowspan（"0"/非数字）不炸解析，按 1 处理
                colspan, rowspan = max(1, int(a.get("colspan", "1"))), max(1, int(a.get("rowspan", "1")))
            except ValueError:
                colspan = rowspan = 1
            self._cell = {"text": [], "colspan": colspan,
                          "rowspan": rowspan, "style": a.get("style", "")}
        elif tag == "br" and self._cell is not None:
            self._cell["text"].append("\n")

    def handle_endtag(self, tag):
        if tag == "td" and self._cell is not None:
            self._cell["text"] = "".join(self._cell["text"])
            self._row["cells"].append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            si = self._row.pop("sheet")
            if 0 <= si < len(self.sheets):
                self.sheets[si]["rows"].append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell["text"].append(data)


def _parse_color(v: str | None):
    if not v:
        return None
    v = v.strip()
    if v.startswith("#"):
        h = v[1:]
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        try:
            return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
        except ValueError:
            return None
    m = re.match(r'rgb\((\d+),\s*(\d+),\s*(\d+)\)', v)
    return tuple(int(x) for x in m.groups()) if m else None


_FONT_CACHE: dict[tuple[int, bool], object] = {}


def _font(size_px: int, bold: bool):
    """中文字体链：Windows 保底微软雅黑（雅黑→宋体），macOS 保底苹方（苹方→冬青黑体→华文黑体）；
    全部失败回退 PIL 默认字体。字体是系统文件直读，非外部进程。
    macOS 的 bold 用华文黑体 Medium——苹方 ttc 各字重索引随系统版本漂移，不猜 index。"""
    from PIL import ImageFont
    key = (size_px, bold)
    if key not in _FONT_CACHE:
        if sys.platform == "darwin":
            fonts_dir = Path("/System/Library/Fonts")
            names = (["PingFang.ttc", "STHeiti Medium.ttc", "Hiragino Sans GB.ttc"] if bold
                     else ["PingFang.ttc", "Hiragino Sans GB.ttc", "STHeiti Light.ttc"])
        else:
            fonts_dir = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts"
            names = (["msyhbd.ttc", "msyh.ttc", "simsun.ttc"] if bold
                     else ["msyh.ttc", "simsun.ttc"])
        for name in names:
            if (fonts_dir / name).exists():
                _FONT_CACHE[key] = ImageFont.truetype(str(fonts_dir / name), size_px)
                break
        else:
            _FONT_CACHE[key] = ImageFont.load_default()
    return _FONT_CACHE[key]


def _wrap_text(draw, text: str, font, max_w: int) -> list[str]:
    """按像素宽逐字符断行（中文无空格也正确），保留显式换行。"""
    lines: list[str] = []
    for para in text.split("\n"):
        cur = ""
        for ch in para:
            if cur and draw.textlength(cur + ch, font=font) > max_w:
                lines.append(cur)
                cur = ch
            else:
                cur += ch
        lines.append(cur)
    return lines


def _split_rows(rows: list[dict], scale: float) -> list[list[dict]]:
    """按累计行高（缩放后 px）分段，冻结行（表头）进每一段。"""
    frozen = [r for r in rows if r["frozen"]]
    plain = [r for r in rows if not r["frozen"]]
    budget = _SEG_BUDGET_PX - sum(r["h"] for r in frozen) * scale
    segs: list[list[dict]] = []
    cur: list[dict] = []
    acc = 0.0
    for r in plain:
        h = r["h"] * scale
        if cur and acc + h > budget:
            segs.append(cur)
            cur, acc = [], 0.0
        cur.append(r)
        acc += h
    if cur:
        segs.append(cur)
    return [frozen + s for s in segs] or [frozen]


def _trim_cols(cols_pt: list[float], rows: list[dict]) -> tuple[list[float], int]:
    """裁掉两侧「无文字、无底色、无边框」的空列，返回 (裁剪后列宽, 左偏移除列数)。
    officecli html 的 colgroup 含所有带样式的列（可能远宽于实际内容区，实测 7 列内容
    配 10071pt 样式列），不裁会把有效内容压到角落里。sheet 级一次裁剪、分段共用，
    保证各段列对齐、缩放一致。全空返回 ([]，0)。"""
    occupied: set[tuple[int, int]] = set()
    lo, hi = len(cols_pt), -1
    for ri, row in enumerate(rows):
        ci = 0
        for cell in row["cells"]:
            while (ri, ci) in occupied:
                ci += 1
            style = cell["style"]
            m = _COLOR_RE["bg"].search(style)
            bg = _parse_color(m.group(1)) if m else None
            if cell["text"].strip() or (bg and bg != (255, 255, 255)) or _BORDER_RE.search(style):
                lo, hi = min(lo, ci), max(hi, ci + cell["colspan"] - 1)
            for dr in range(cell["rowspan"]):
                for dc in range(cell["colspan"]):
                    if dr or dc:
                        occupied.add((ri + dr, ci + dc))
            ci += cell["colspan"]
    return (cols_pt[lo:hi + 1], lo) if hi >= lo else ([], 0)


def _draw_segment(cols_pt: list[float], rows: list[dict], scale: float,
                  col_offset: int, out: Path):
    """一段行绘制为一张 PNG：背景 → 文字 → 边框。合并格（colspan/rowspan）占多格矩形。
    cols_pt 为 _trim_cols 裁剪后的列宽，cell 列位置按 col_offset 左移对齐。"""
    from PIL import Image, ImageDraw

    # 展开合并格占位：cell → (行i, 列j)；被 rowspan/colspan 占住的格子跳过
    occupied: set[tuple[int, int]] = set()
    placed: list[tuple[int, int, dict]] = []
    for ri, row in enumerate(rows):
        ci = 0
        for cell in row["cells"]:
            while (ri, ci) in occupied:
                ci += 1
            placed.append((ri, ci - col_offset, cell))
            for dr in range(cell["rowspan"]):
                for dc in range(cell["colspan"]):
                    if dr or dc:
                        occupied.add((ri + dr, ci + dc))
            ci += cell["colspan"]

    xs = [0.0]
    for w in cols_pt:
        xs.append(xs[-1] + w * scale)
    w_px = max(1, round(xs[-1]))
    h_px = max(1, round(sum(r["h"] for r in rows) * scale))
    img = Image.new("RGB", (w_px, h_px), (255, 255, 255))
    draw = ImageDraw.Draw(img)

    ys = [0.0]
    for r in rows:
        ys.append(ys[-1] + r["h"] * scale)

    def col_x(ci: int) -> float:
        if 0 <= ci < len(xs):
            return xs[ci]
        if ci < 0:  # 裁剪区左侧的非实格：外推负坐标，PIL 绘制自动裁剪
            return xs[0] + ci * 64.0 * scale
        return xs[-1] + (ci - len(cols_pt)) * 64.0 * scale

    for ri, ci, cell in placed:
        r2 = min(ri + cell["rowspan"], len(rows))
        c2 = ci + cell["colspan"]
        x0, y0 = col_x(ci), ys[ri]
        x1, y1 = col_x(c2), ys[min(r2, len(ys) - 1)]
        style = cell["style"]
        m = _COLOR_RE["bg"].search(style)
        bg = _parse_color(m.group(1)) if m else None
        if bg:
            draw.rectangle([x0, y0, x1, y1], fill=bg)
        # 字号：pt 按 scale（px/pt）缩放；px 单位先按 96dpi 折 pt 再缩放
        fs = _FONTSIZE_RE.search(style)
        if fs:
            css_px = float(fs.group(1)) * (_PT2PX if fs.group(2) == "pt" else 1.0)
        else:
            css_px = 13.3  # officecli 表格默认 10pt
        font_px = max(6, round(css_px * scale / _PT2PX))
        font = _font(font_px, bool(_BOLD_RE.search(style)))
        text = cell["text"].strip("\n")
        if text:
            m = _COLOR_RE["color"].search(style)
            fg = _parse_color(m.group(1)) if m else None
            fg = fg or (51, 51, 51)
            pad = max(2, round(4 * scale))
            lines = _wrap_text(draw, text, font, max(8, int(x1 - x0 - 2 * pad)))
            line_h = font_px + max(1, round(font_px * 0.25))
            max_lines = max(1, int((y1 - y0 - 2 * pad) // line_h))
            lines = lines[:max_lines]
            ma = _ALIGN_RE.search(style)
            mv = _VALIGN_RE.search(style)
            block_h = len(lines) * line_h
            ty = {"middle": y0 + (y1 - y0 - block_h) / 2,
                  "bottom": y1 - block_h - pad}.get(mv.group(1) if mv else "middle", y0 + pad)
            for ln in lines:
                lw = draw.textlength(ln, font=font)
                tx = {"center": x0 + (x1 - x0 - lw) / 2,
                      "right": x1 - lw - pad}.get(ma.group(1) if ma else "left", x0 + pad)
                draw.text((tx, ty), ln, font=font, fill=fg)
                ty += line_h
        # 默认浅灰网格 + 显式边框覆盖
        draw.rectangle([x0, y0, x1 - 1, y1 - 1], outline=(220, 220, 220))
        for side, bw, bc in _BORDER_RE.findall(style):
            color = _parse_color(bc) or (0, 0, 0)
            wln = max(1, round(int(bw) * scale))
            for o in range(wln):
                if side == "top":
                    draw.line([x0, y0 + o, x1, y0 + o], fill=color)
                elif side == "left":
                    draw.line([x0 + o, y0, x0 + o, y1], fill=color)
                elif side == "right":
                    draw.line([x1 - 1 - o, y0, x1 - 1 - o, y1], fill=color)
                else:
                    draw.line([x0, y1 - 1 - o, x1, y1 - 1 - o], fill=color)
    img.save(out)


def render_xlsx(src: Path, out_dir: Path, failures: list[str] | None = None) -> dict[int, str]:
    """officecli html 整簿一次转换 + PIL 自绘页图（按 sheet 顺序编号，超高按行分段）。
    failures 非 None 时收集最终失败的 sheet/段描述（供调用方记 ingest_errors 浮出统计页）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    result: dict[int, str] = {}
    html = out_dir / "_sheets.html"
    r = None
    for attempt in range(2):
        # 瞬时故障（文件被 Excel/WPS 占用、保存中间态）重试 1 次：watcher debounce 2s 后
        # 触发摄入时文件可能仍被锁定，officecli 读文件抛 .NET 异常是非确定性错误
        # （2026-09-28 实机：15:26 失败、稍后手动跑成功）。超时为确定性慢，不重试。
        html.unlink(missing_ok=True)  # 上次失败的残留（可能 exit 0 假成功）不混进本次判断
        try:
            r = _run([OFFICECLI_BIN, "view", str(src), "html", "-o", str(html)], timeout=300)
        except subprocess.TimeoutExpired:
            r = None
            break
        if r.returncode == 0 and html.exists():
            break
        if attempt == 0:
            time.sleep(2)
    if r is None or r.returncode != 0 or not html.exists():
        err = "html 转换失败: " + ("超时（300s）" if r is None else _err_text(r))
        print(f"  [render] {src.name} {err}", flush=True)
        if failures is not None:
            failures.append(err[:120])  # 保留头部：异常类型+消息在前，截尾会丢掉诊断关键
        return result

    parser = _SheetHTMLParser()
    text = html.read_text(encoding="utf-8", errors="replace")
    parser.feed(text)
    html.unlink(missing_ok=True)
    names = {int(i): n.strip() for i, n in _TAB_RE.findall(text)}

    page = 0
    truncated = False
    for si, sheet in enumerate(parser.sheets):
        rows, cols = sheet["rows"], sheet["cols"]
        if not rows or not cols:
            continue  # 空 sheet
        name = names.get(si, f"sheet{si}")
        cols, lo = _trim_cols(cols, rows)
        if not cols:
            continue  # 全空 sheet（无文字/底色/边框）
        scale = min(_PT2PX, _SHEET_W_PX / max(1.0, sum(cols)))
        segs = _split_rows(rows, scale)
        for k, seg in enumerate(segs):
            if page >= MAX_XLSX_PAGES:
                truncated = True
                break
            page += 1
            out = out_dir / f"p{page}.png"
            label = name if len(segs) == 1 else f"{name} 第{k + 1}/{len(segs)}段"
            try:
                _draw_segment(cols, seg, scale, lo, out)
            except Exception as e:
                print(f"  [render] {src.name} sheet[{label}] 绘制失败: {e}", flush=True)
                if failures is not None:
                    failures.append(f"sheet[{label}]")
                out.unlink(missing_ok=True)
                continue
            if _ink_ratio(out) < MIN_INK_RATIO:
                out.unlink(missing_ok=True)
                continue  # 近空段（如纯占位区）跳过
            result[page] = str(out)
        if truncated:
            break
    if truncated:
        print(f"  [render] {src.name} 超 {MAX_XLSX_PAGES} 页上限，尾部区域图截断", flush=True)
        if failures is not None:
            failures.append(f"区域图超 {MAX_XLSX_PAGES} 页上限，尾部未渲染")
    print(f"[render] {src.name}: {len(result)} 区域图（{len(parser.sheets)} sheet）, {time.time()-t0:.0f}s", flush=True)
    return result


# ---------- loaders 接缝适配器 ----------

class OfficeCliRenderer:
    """ingest.loaders 可插拔渲染后端的 officecli 实现。

    接口约定（见 loaders.set_office_renderer）：
    - page_count(src, suffix)：pptx 用 outline 解析（含隐藏页）；docx/xlsx 返回 0（未知，懒探测）
    - render_page(src, suffix, page, out_dir)：单页截图 → PNG 路径（失败 None）；xlsx 不支持单页
    - render_all(src, suffix, out_dir)：全量渲染（xlsx 复杂表用，区域图顺序编号）
    """

    def page_count(self, src: Path, suffix: str) -> int:
        if suffix == ".pptx":
            return pptx_page_count(src)
        return 0

    def render_page(self, src: Path, suffix: str, page: int, out_dir: Path) -> Path | None:
        if suffix == ".xlsx":
            return None  # xlsx 无单页概念，走 render_all 区域图
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"p{page}.png"
        # 调用方只点确定存在的页（首页/含图页/懒渲染按块元数据页）：空白页是合法内容
        # （模板封面真空页、仅几个字的稀疏页），接受空白、如实出图，不当失败
        status, _ = _shot(src, ["--page", str(page)], out, accept_blank=True)
        if status == "failed":
            out.unlink(missing_ok=True)
            return None
        return out

    def render_all(self, src: Path, suffix: str, out_dir: Path) -> dict[int, Path]:
        self.last_failures: list[str] = []  # xlsx 区域图最终失败清单（pipeline 记 ingest_errors）
        if suffix == ".xlsx":
            return render_xlsx(src, out_dir, self.last_failures)
        if suffix == ".pptx":
            return render_pptx(src, out_dir)
        return render_docx(src, out_dir)

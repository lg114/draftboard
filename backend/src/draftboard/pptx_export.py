"""Deterministic PPTX exporter: geometry, measurement gate, themes, charts, diagrams."""

from __future__ import annotations

import io
import pathlib
import re
import threading
from typing import Optional

from PIL import Image, ImageOps
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_DATA_LABEL_POSITION, XL_LEGEND_POSITION
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Pt

from draftboard.measure import FontPair, load_fonts, measure_box
from draftboard.models import Artifact, CanvasElement, Slide, SlideLayout, validate_ir
from draftboard.themes import ThemeSpec, get_theme

CANVAS_W_PT, CANVAS_H_PT = 960, 540
FONT_LATIN, FONT_EA, TEXT_COLOR = "Calibri", "Microsoft YaHei", RGBColor(0x26, 0x26, 0x26)

BOX_TITLE, BOX_BODY = (48, 28, 864, 72), (48, 122, 864, 364)
BOX_COLUMN_LEFT, BOX_COLUMN_RIGHT = (48, 126, 412, 358), (500, 126, 412, 358)
BOX_TEXT_IMAGE_LEFT, BOX_TEXT_IMAGE_RIGHT = (48, 124, 388, 360), (456, 120, 456, 372)
BOX_COVER_TITLE, BOX_COVER_SUBTITLE = (48, 172, 864, 114), (48, 298, 820, 96)
BOX_CLOSING_TITLE, BOX_CONCLUSION = (48, 168, 864, 72), (48, 250, 864, 176)
BOX_PAGE_NUMBER = (840, 504, 72, 22)

STYLE_TITLE, STYLE_COVER_TITLE, STYLE_BODY, STYLE_BULLET = (24, 29, 0), (40, 46, 0), (18, 22, 8), (18, 22, 6)
STUDIO_TITLE, STUDIO_COVER_TITLE, STUDIO_COVER_SUBTITLE = (28, 36, 0), (44, 52, 0), (20, 30, 8)
STUDIO_CLOSING_TITLE, STUDIO_BODY, STUDIO_BULLET = (34, 42, 0), (20, 28, 10), (20, 28, 8)

AUTO_FIT_COVER_TITLE, AUTO_FIT_TITLE = [(40, 46, 0), (34, 40, 0), (28, 34, 0)], [(24, 29, 0)]
AUTO_FIT_BODY = [(18, 22, 8), (16, 20, 6), (14, 18, 5)]
AUTO_FIT_BULLET = [(18, 22, 6), (16, 20, 5), (14, 18, 4)]
STUDIO_AUTO_FIT_COVER_TITLE = [(44, 52, 0), (38, 45, 0), (32, 38, 0), (28, 34, 0)]
STUDIO_AUTO_FIT_COVER_SUBTITLE = [(20, 30, 8), (18, 26, 6), (16, 22, 5)]
STUDIO_AUTO_FIT_CLOSING_TITLE = [(34, 42, 0), (28, 35, 0), (24, 30, 0)]
STUDIO_AUTO_FIT_TITLE = [(28, 36, 0), (24, 30, 0)]
STUDIO_AUTO_FIT_BODY = [(20, 28, 10), (18, 25, 8), (16, 22, 6), (14, 18, 5)]
STUDIO_AUTO_FIT_BULLET = [(20, 28, 8), (18, 24, 6), (16, 21, 5), (14, 18, 4)]

PAD_X_PT, PAD_Y_PT, BULLET_INDENT_PT = 8, 4, 14
CUSTOM_PAD_X_PT, CUSTOM_PAD_Y_PT, TABLE_PAD_X_PT, TABLE_PAD_Y_PT = 4, 2, 8, 4
FOOTER_SIZE_PT, FOOTER_LINE_PT, FOOTER_WIDTH_PT, FOOTER_HEIGHT_PT = 9, 12, 520, 20
FOOTER_Y_PT, FOOTER_X_PT, FOOTER_X_BESIDE_LOGO_PT = 505, 48, 128

_IMAGE_STUB_RE = re.compile(r"^\[image:\s*(.+?)\s*\]$", re.IGNORECASE)
_HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_NUMERIC_CELL_RE = re.compile(r"[+\-¥$€£]?\d[\d,.]*\s*[%倍×xX亿万kKmMbBms]*")
_IMAGE_EXTS = (".png", ".jpg", ".jpeg")

_BOX_BY_ROLE = {"subtitle": BOX_COVER_SUBTITLE, "conclusion": BOX_CONCLUSION, "column_left": BOX_COLUMN_LEFT, "column_right": BOX_COLUMN_RIGHT}
_CHROME_LINES = {
    SlideLayout.COVER: ((48, 146, 108, 146, "accent_rgb", 3.5),),
    SlideLayout.CLOSING: ((452, 140, 508, 140, "accent_rgb", 3.0), (220, 444, 740, 444, "divider_rgb", 1.0)),
    SlideLayout.TWO_COLUMN: (
        (48, 104, 912, 104, "divider_rgb", 1.0), (48, 104, 108, 104, "accent_rgb", 2.5),
        (480, 126, 480, 476, "divider_rgb", 1.0), (48, 120, 460, 120, "divider_rgb", 1.0), (500, 120, 912, 120, "divider_rgb", 1.0),
    ),
}
_CONTENT_CHROME = ((48, 104, 912, 104, "divider_rgb", 1.0), (48, 104, 108, 104, "accent_rgb", 2.5))
_THEME_HEX_ATTRS = {f"theme:{k}": f"{k}_hex" for k in ("bg", "cover_bg", "surface", "title", "cover_title", "body", "cover_body", "accent", "muted", "divider")}
_ALIGN_MAP = {"center": PP_ALIGN.CENTER, "right": PP_ALIGN.RIGHT, "left": PP_ALIGN.LEFT}
_CHART_TYPE_MAP = {
    "bar": XL_CHART_TYPE.COLUMN_CLUSTERED, "stacked_bar": XL_CHART_TYPE.COLUMN_STACKED,
    "hbar": XL_CHART_TYPE.BAR_CLUSTERED, "line": XL_CHART_TYPE.LINE_MARKERS, "donut": XL_CHART_TYPE.DOUGHNUT,
}

_IMAGE_LOCK = threading.Lock()
_IMAGE_SIZE_CACHE: dict[tuple[str, int, int], tuple[int, int]] = {}
_COVER_BYTES_CACHE: dict[tuple[str, int, int, int, int], bytes] = {}


_STYLES_MAP = {
    (True, "title", SlideLayout.COVER): STUDIO_COVER_TITLE, (True, "title", SlideLayout.CLOSING): STUDIO_CLOSING_TITLE,
    (True, "subtitle", None): STUDIO_COVER_SUBTITLE, (True, "bullet", None): STUDIO_BULLET, (True, "body", None): STUDIO_BODY,
    (False, "title", SlideLayout.COVER): STYLE_COVER_TITLE, (False, "title", None): STYLE_TITLE,
    (False, "bullet", None): STYLE_BULLET, (False, "body", None): STYLE_BODY,
}
_LADDERS_MAP = {
    (True, "title", SlideLayout.COVER): STUDIO_AUTO_FIT_COVER_TITLE, (True, "title", SlideLayout.CLOSING): STUDIO_AUTO_FIT_CLOSING_TITLE,
    (True, "title", None): STUDIO_AUTO_FIT_TITLE, (True, "subtitle", None): STUDIO_AUTO_FIT_COVER_SUBTITLE,
    (True, "bullet", None): STUDIO_AUTO_FIT_BULLET, (True, "body", None): STUDIO_AUTO_FIT_BODY,
    (False, "title", SlideLayout.COVER): AUTO_FIT_COVER_TITLE, (False, "title", None): AUTO_FIT_TITLE,
    (False, "bullet", None): AUTO_FIT_BULLET, (False, "body", None): AUTO_FIT_BODY,
}


def _box_for(layout: SlideLayout, role: str, *, decorative: bool = False) -> tuple[int, int, int, int]:
    if role == "title":
        return BOX_COVER_TITLE if layout == SlideLayout.COVER else (BOX_CLOSING_TITLE if (layout == SlideLayout.CLOSING and decorative) else BOX_TITLE)
    if role in _BOX_BY_ROLE:
        return _BOX_BY_ROLE[role]
    return (BOX_TEXT_IMAGE_RIGHT if role == "image" else BOX_TEXT_IMAGE_LEFT) if layout == SlideLayout.TEXT_IMAGE else BOX_BODY


def _style_candidates(layout: SlideLayout, role: str, auto_fit: bool, *, decorative: bool = False) -> list[tuple[int, int, int]]:
    table = _LADDERS_MAP if auto_fit else _STYLES_MAP
    val = table.get((decorative, role, layout)) or table.get((decorative, role, None)) or table[(decorative, "body", None)]
    return val if auto_fit else [val]


def _style_for(layout: SlideLayout, role: str, *, decorative: bool = False) -> tuple[int, int, int]:
    return _style_candidates(layout, role, False, decorative=decorative)[0]


def _resolve_image_path(ref: str, assets_dir: pathlib.Path | None) -> pathlib.Path | None:
    """Resolve an image reference (filename, asset stem, or [image: name] stub)."""
    cleaned = ref.strip()
    m = _IMAGE_STUB_RE.match(cleaned)
    cleaned = m.group(1).strip() if m else cleaned
    if not cleaned:
        return None
    direct = pathlib.Path(cleaned)
    if direct.is_absolute() and direct.is_file():
        return direct
    if assets_dir is None or not assets_dir.is_dir():
        return None
    safe_name = pathlib.Path(cleaned).name
    if not safe_name or safe_name != cleaned:
        return None
    exact = assets_dir / safe_name
    if exact.is_file() and exact.suffix.lower() in _IMAGE_EXTS:
        return exact
    return next((assets_dir / f"{safe_name}{ext}" for ext in _IMAGE_EXTS if (assets_dir / f"{safe_name}{ext}").is_file()), None)


def _hex_to_rgb(hex_str: str) -> RGBColor:
    h = hex_str.lstrip("#")
    return RGBColor(int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def resolve_canvas_hex(spec: Optional[str], theme: ThemeSpec, fallback_hex: str) -> Optional[str]:
    """Resolve a 'theme:*' semantic color token or '#RRGGBB' hex to '#RRGGBB' (or None)."""
    raw = (spec or "").strip()
    if not raw:
        return fallback_hex
    low = raw.lower()
    if low in ("transparent", "none"):
        return None
    if low in _THEME_HEX_ATTRS:
        return getattr(theme, _THEME_HEX_ATTRS[low])
    m = _HEX_COLOR_RE.fullmatch(raw)
    return f"#{m.group(1).upper()}" if m else fallback_hex


def _clear_shadow(shape) -> None:
    shape.shadow.inherit = False
    style_el = shape._element.find(qn("p:style"))
    eff = style_el.find(qn("a:effectRef")) if style_el is not None else None
    if eff is not None:
        eff.set("idx", "0")


def _fill_paragraph(paragraph, text: str, size_pt: int, line_pt: int, color_rgb: RGBColor, bold: bool = False) -> None:
    paragraph.line_spacing = Pt(line_pt)
    for i, line in enumerate(text.split("\n")):
        if i > 0:
            paragraph.add_line_break()
        run = paragraph.add_run()
        run.text, run.font.size, run.font.name, run.font.color.rgb = line, Pt(size_pt), FONT_LATIN, color_rgb
        if bold:
            run.font.bold = True
        rPr = run._r.get_or_add_rPr()
        ea = rPr.find(qn("a:ea")) or rPr.makeelement(qn("a:ea"), {})
        if ea.getparent() is None:
            rPr.append(ea)
        ea.set("typeface", FONT_EA)


def _configure_textbox(pptx_slide, x: float, y: float, w: float, h: float, *, pad_x: float = 0, pad_y: float = 0, word_wrap: bool = True, anchor: MSO_ANCHOR = MSO_ANCHOR.TOP):
    tf = pptx_slide.shapes.add_textbox(Pt(x), Pt(y), Pt(w), Pt(h)).text_frame
    tf.word_wrap, tf.auto_size, tf.vertical_anchor = word_wrap, MSO_AUTO_SIZE.NONE, anchor
    tf.margin_left, tf.margin_right, tf.margin_top, tf.margin_bottom = Pt(pad_x), Pt(pad_x), Pt(pad_y), Pt(pad_y)
    return tf


def _write_box(pptx_slide, x: float, y: float, w: float, h: float, text: str, sz: int, ln: int, col_rgb: RGBColor, *, align=PP_ALIGN.LEFT, bold: bool = False, pad_x: float = 0, pad_y: float = 0, word_wrap: bool = True):
    tf = _configure_textbox(pptx_slide, x, y, w, h, pad_x=pad_x, pad_y=pad_y, word_wrap=word_wrap)
    tf.paragraphs[0].alignment = align
    _fill_paragraph(tf.paragraphs[0], text, sz, ln, col_rgb, bold=bold)
    return tf


def _add_line(pptx_slide, x1_pt: float, y1_pt: float, x2_pt: float, y2_pt: float, color_rgb: RGBColor, width_pt: float = 1.5) -> None:
    line = pptx_slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Pt(x1_pt), Pt(y1_pt), Pt(x2_pt), Pt(y2_pt))
    line.line.color.rgb, line.line.width = color_rgb, Pt(width_pt)
    _clear_shadow(line)


def _add_clean_autoshape(pptx_slide, shape_type, x: float, y: float, w: float, h: float, *, fill_hex: Optional[str] = None, border_hex: Optional[str] = None, border_w: float = 0.0, radius_pt: Optional[float] = None):
    shape = pptx_slide.shapes.add_shape(shape_type, Pt(x), Pt(y), Pt(w), Pt(h))
    _clear_shadow(shape)
    if radius_pt is not None and shape_type == MSO_SHAPE.ROUNDED_RECTANGLE and min(w, h) > 0 and len(shape.adjustments):
        shape.adjustments[0] = min(0.5, max(0.0, radius_pt / min(w, h)))
    shape.fill.solid() if fill_hex else shape.fill.background()
    if fill_hex:
        shape.fill.fore_color.rgb = _hex_to_rgb(fill_hex)
    if border_hex and border_w > 0:
        shape.line.color.rgb, shape.line.width = _hex_to_rgb(border_hex), Pt(border_w)
    else:
        shape.line.fill.background()
    return shape


def _image_stat_key(img_path: pathlib.Path) -> tuple[str, int, int]:
    r = img_path.resolve()
    st = r.stat()
    return (str(r), st.st_mtime_ns, st.st_size)


def _image_dimensions(img_path: pathlib.Path) -> tuple[int, int]:
    key = _image_stat_key(img_path)
    with _IMAGE_LOCK:
        dims = _IMAGE_SIZE_CACHE.get(key)
    if dims is not None:
        return dims
    with Image.open(img_path) as im:
        exif = im.getexif()
        orient = exif.get(274, 1) if exif else 1
        dims = (im.height, im.width) if orient in (5, 6, 7, 8) else im.size
    with _IMAGE_LOCK:
        if len(_IMAGE_SIZE_CACHE) >= 256:
            _IMAGE_SIZE_CACHE.clear()
        _IMAGE_SIZE_CACHE[key] = dims
    return dims


def _add_picture_contain(pptx_slide, img_path: pathlib.Path, box_pt: tuple[float, float, float, float]) -> None:
    bx, by, bw, bh = box_pt
    img_w, img_h = _image_dimensions(img_path)
    if img_w <= 0 or img_h <= 0:
        raise ValueError(f"Image '{img_path.name}' has invalid dimensions.")
    scale = min(bw / img_w, bh / img_h)
    dw, dh = round(img_w * scale, 6), round(img_h * scale, 6)
    pptx_slide.shapes.add_picture(str(img_path), Pt(bx + (bw - dw) / 2.0), Pt(by + (bh - dh) / 2.0), width=Pt(dw), height=Pt(dh))


def _cover_image_bytes(img_path: pathlib.Path, w_pt: float, h_pt: float) -> bytes:
    tw, th = max(2, int(round(w_pt * 2))), max(2, int(round(h_pt * 2)))
    cache_key = (*_image_stat_key(img_path), tw, th)
    with _IMAGE_LOCK:
        cached = _COVER_BYTES_CACHE.get(cache_key)
    if cached is not None:
        return cached
    with Image.open(img_path) as im:
        im = ImageOps.exif_transpose(im)
        rgb = im.convert("RGBA") if im.mode in ("RGBA", "P") else im.convert("RGB")
        buf = io.BytesIO()
        ImageOps.fit(rgb, (tw, th), method=Image.Resampling.LANCZOS).save(buf, format="PNG", compress_level=1)
        data = buf.getvalue()
    with _IMAGE_LOCK:
        if len(_COVER_BYTES_CACHE) >= 64:
            _COVER_BYTES_CACHE.clear()
        _COVER_BYTES_CACHE[cache_key] = data
    return data


def _group_boxes(slide: Slide) -> list[tuple[str, list[tuple[str, str]]]]:
    groups: dict[str, list[tuple[str, str]]] = {}
    for el in slide.elements:
        groups.setdefault(el.type, []).append((el.element_id, el.content))
    return list(groups.items())


def _custom_text_style(el: CanvasElement) -> tuple[int, int, int]:
    base, lh = int(el.font_size or 18), el.line_height
    comp = (base * 1.35) if (lh is None or lh <= 0) else (base * lh if lh <= 4.0 else lh)
    return base, max(int(round(base * 1.15)), int(round(comp))), 0


def _table_grid(el: CanvasElement) -> tuple[list[tuple[bool, list[str]]], int]:
    headers, body = list(el.headers or []), [list(r) for r in (el.rows or [])]
    cols = len(headers) if headers else max((len(r) for r in body), default=0)
    if cols < 1:
        return [], 0
    rows = ([(True, [str(v or "").strip() for v in (headers + [""] * cols)[:cols]])] if headers else [])
    rows.extend((False, [str(v or "").strip() for v in (r + [""] * cols)[:cols]]) for r in body)
    return rows, cols


def _fit_and_collect(
    texts: list[str], *, fonts: FontPair, w: float, h: float, candidates: list[tuple[int, int, int]],
    pad_x_pt: float, pad_y_pt: float, errors: list[str], prefix: str, overflow_msg: str,
    indent_pt: float = 0, wrap: bool = True, per_para_prefixes: list[str] | None = None,
) -> tuple[int, int, int] | None:
    last_m = None
    for cand in candidates:
        last_m = measure_box(texts, fonts=fonts, width_pt=w, height_pt=h, size_pt=cand[0], line_pt=cand[1], space_after_pt=cand[2], pad_x_pt=pad_x_pt, pad_y_pt=pad_y_pt, indent_pt=indent_pt, wrap=wrap)
        if last_m.fits and not last_m.issues:
            return cand
    assert last_m is not None
    for p_pfx, para in zip(per_para_prefixes or [prefix] * len(last_m.paragraphs), last_m.paragraphs):
        errors.extend(f"{p_pfx}: [{iss.code}] {iss.message}" for iss in para.issues)
    if not last_m.fits:
        errors.append(overflow_msg.format(req=last_m.required_height_pt))
    return None


def _measure_custom_slide(slide: Slide, fonts: FontPair, auto_fit: bool, resolved: dict[tuple[str, str], tuple[int, int, int]], errors: list[str]) -> None:
    """Validate bounds, text overflow, and content overlap on a freeform custom slide."""
    boxes: list[tuple[str, float, float, float, float]] = []
    for el in slide.custom_elements or []:
        pfx = f"Slide '{slide.slide_id}', element '{el.id}'"
        if el.kind == "line":
            x2, y2 = el.x + el.w, el.y + el.h
            if min(el.x, el.y, x2, y2) < -2 or max(el.x, x2) > CANVAS_W_PT + 2 or max(el.y, y2) > CANVAS_H_PT + 2:
                errors.append(f"{pfx}: [OUT_OF_BOUNDS] Line endpoints ({el.x:.0f},{el.y:.0f})-({x2:.0f},{y2:.0f}) exceed 960x540 canvas.")
            continue
        if el.w <= 0 or el.h <= 0:
            errors.append(f"{pfx}: [OUT_OF_BOUNDS] Width and height must be positive (got {el.w}x{el.h}).")
            continue
        if el.x < -2 or el.y < -2 or el.x + el.w > CANVAS_W_PT + 2 or el.y + el.h > CANVAS_H_PT + 2:
            errors.append(f"{pfx}: [OUT_OF_BOUNDS] Box ({el.x:.0f},{el.y:.0f},{el.w:.0f}x{el.h:.0f}) exceeds 960x540 canvas.")
            continue

        if el.kind == "text":
            boxes.append((el.id, el.x, el.y, el.x + el.w, el.y + el.h))
            base_sz, base_ln, _ = _custom_text_style(el)
            content = (el.text or "").strip()
            if not content:
                resolved[(slide.slide_id, f"custom:{el.id}")] = (base_sz, base_ln, 0)
                continue
            ratio = base_ln / max(1, base_sz)
            cands = list(dict.fromkeys((max(12, base_sz - st), max(max(12, base_sz - st) + 3, int(round(max(12, base_sz - st) * ratio))), 0) for st in ((0, 2, 4) if auto_fit else (0,))))
            chosen = _fit_and_collect([content], fonts=fonts, w=el.w, h=el.h, candidates=cands, pad_x_pt=CUSTOM_PAD_X_PT, pad_y_pt=CUSTOM_PAD_Y_PT, errors=errors, prefix=pfx, overflow_msg=f"{pfx}: [OVERFLOW] needs {{req:.1f}}pt (+8% margin) but box height is {el.h:.0f}pt.")
            if chosen is not None:
                resolved[(slide.slide_id, f"custom:{el.id}")] = chosen
        elif el.kind == "table":
            rows, cols = _table_grid(el)
            err = (
                f"{pfx}: [INVALID_TABLE] Table requires non-empty headers or rows." if not (el.headers or []) and not (el.rows or []) else
                f"{pfx}: [INVALID_TABLE] Column count must be 1..8 (got {cols})." if not (1 <= cols <= 8) else
                f"{pfx}: [OVERFLOW] Table has {len(rows)} rows (max 13 including header)." if len(rows) > 13 else
                f"{pfx}: [OVERFLOW] Table box {el.w:.0f}x{el.h:.0f}pt is too small (min 160x60pt)." if el.w < 160 or el.h < 60 else
                f"{pfx}: [OVERFLOW] Table row height {el.h / len(rows):.1f}pt is too cramped for {len(rows)} rows (need >=20pt/row; increase height h or reduce rows)." if el.h / len(rows) < 20 else None
            )
            if err:
                errors.append(err)
                continue
            col_w, row_h, fz = el.w / cols, el.h / len(rows), int(el.table_font_size or 14)
            cand = [(fz, max(fz + 3, int(round(fz * 1.25))), 0)]
            for r_idx, (_, cells) in enumerate(rows):
                for c_idx, text in enumerate(cells):
                    cp = f"{pfx}, cell r{r_idx + 1}c{c_idx + 1}"
                    _fit_and_collect([text], fonts=fonts, w=col_w, h=row_h, candidates=cand, pad_x_pt=TABLE_PAD_X_PT, pad_y_pt=TABLE_PAD_Y_PT, errors=errors, prefix=cp, overflow_msg=f"{cp}: [OVERFLOW] needs {{req:.1f}}pt (+8% margin) but row height is {row_h:.1f}pt.")
            boxes.append((el.id, el.x, el.y, el.x + el.w, el.y + el.h))
        elif el.kind in ("chart", "diagram"):
            if el.kind == "chart":
                cats, series = el.chart_categories or [], el.chart_series or []
                bad = (
                    f"{pfx}: [INVALID_CHART] chart_type must be one of bar/stacked_bar/hbar/line/donut (got {el.chart_type!r})." if el.chart_type not in _CHART_TYPE_MAP else
                    f"{pfx}: [INVALID_CHART] chart_categories must have 1..12 items (got {len(cats)})." if not (1 <= len(cats) <= 12) else
                    f"{pfx}: [INVALID_CHART] chart_series must have 1..5 series (got {len(series)})." if not (1 <= len(series) <= 5) else
                    next((f"{pfx}: [INVALID_CHART] Series '{s.name}' has {len(s.values)} values, expected {len(cats)} to match chart_categories." for s in series if len(s.values) != len(cats)), None) or
                    (f"{pfx}: [OVERFLOW] Chart box {el.w:.0f}x{el.h:.0f}pt is too small (min 180x120pt)." if el.w < 180 or el.h < 120 else None)
                )
            else:
                dtype, steps = el.diagram_type or "timeline", el.diagram_steps or []
                min_w, empty_t = (480 if len(steps) >= 5 else 320), [i + 1 for i, st in enumerate(steps) if not (st.title or "").strip()]
                bad = (
                    f"{pfx}: [INVALID_DIAGRAM] diagram_type must be timeline or process (got {el.diagram_type!r})." if dtype not in ("timeline", "process") else
                    f"{pfx}: [INVALID_DIAGRAM] diagram_steps must have 2..6 items (got {len(steps)})." if not (2 <= len(steps) <= 6) else
                    f"{pfx}: [INVALID_DIAGRAM] Step(s) {empty_t} must have a non-empty title." if empty_t else
                    f"{pfx}: [OVERFLOW] Diagram box {el.w:.0f}x{el.h:.0f}pt is too small for {len(steps)} steps (min {min_w}x120pt)." if el.w < min_w or el.h < 120 else None
                )
            if bad:
                errors.append(bad)
            else:
                boxes.append((el.id, el.x, el.y, el.x + el.w, el.y + el.h))

    for i, (id_a, ax1, ay1, ax2, ay2) in enumerate(boxes):
        for id_b, bx1, by1, bx2, by2 in boxes[i + 1:]:
            if (ax1 + 2 < bx2 - 2) and (ax2 - 2 > bx1 + 2) and (ay1 + 2 < by2 - 2) and (ay2 - 2 > by1 + 2):
                errors.append(f"Slide '{slide.slide_id}': [OVERLAP] Content elements '{id_a}' and '{id_b}' overlap.")


def _measure_and_resolve(artifact: Artifact, fonts: FontPair, auto_fit: bool, *, decorative: bool = False, brand: dict | None = None) -> tuple[dict[tuple[str, str], tuple[int, int, int]], list[str]]:
    resolved: dict[tuple[str, str], tuple[int, int, int]] = {}
    errors: list[str] = []
    footer_text = (brand.get("footer_text") or "").strip() if isinstance(brand, dict) else ""
    for slide in artifact.slides:
        if slide.custom_elements:
            _measure_custom_slide(slide, fonts, auto_fit, resolved, errors)
        else:
            for role, items in _group_boxes(slide):
                if role == "image":
                    continue
                _, _, w, h = _box_for(slide.layout, role, decorative=decorative)
                cands = _style_candidates(slide.layout, role, auto_fit, decorative=decorative)
                sfx = f" (even at min {cands[-1][0]}pt)" if auto_fit and len(cands) > 1 else ""
                ids = ", ".join(eid for eid, _ in items)
                if (chosen := _fit_and_collect([c for _, c in items], fonts=fonts, w=w, h=h, candidates=cands, pad_x_pt=PAD_X_PT, pad_y_pt=PAD_Y_PT, errors=errors, prefix=f"Slide '{slide.slide_id}'", overflow_msg=f"Slide '{slide.slide_id}', role '{role}' (elements: {ids}): [OVERFLOW] needs {{req:.1f}}pt (+8% margin) but box height is {h}pt{sfx}.", indent_pt=BULLET_INDENT_PT if role == "bullet" else 0, per_para_prefixes=[f"Slide '{slide.slide_id}', element '{eid}'" for eid, _ in items])) is not None:
                    resolved[(slide.slide_id, role)] = chosen
        if footer_text and not (slide.layout == SlideLayout.COVER and not slide.custom_elements):
            fpfx = f"Slide '{slide.slide_id}', element 'brand-footer'"
            _fit_and_collect([footer_text], fonts=fonts, w=FOOTER_WIDTH_PT, h=FOOTER_HEIGHT_PT, candidates=[(FOOTER_SIZE_PT, FOOTER_LINE_PT, 0)], pad_x_pt=0, pad_y_pt=0, wrap=False, errors=errors, prefix=fpfx, overflow_msg=f"{fpfx}: [OVERFLOW] needs {{req:.1f}}pt (+8% margin) but box height is {FOOTER_HEIGHT_PT}pt.")
    return resolved, errors


def _export_custom_table(pptx_slide, el: CanvasElement, theme: ThemeSpec, slide_bg_hex: str) -> None:
    rows, col_count = _table_grid(el)
    if col_count < 1 or not rows:
        return
    tbl = pptx_slide.shapes.add_table(len(rows), col_count, Pt(el.x), Pt(el.y), Pt(el.w), Pt(el.h)).table
    if tbl._tbl.tblPr is not None:
        tbl._tbl.tblPr.set("firstRow", "0")
        tbl._tbl.tblPr.set("bandRow", "0")
    for col in tbl.columns:
        col.width = Pt(el.w / col_count)
    for row in tbl.rows:
        row.height = Pt(el.h / len(rows))

    fz, line_pt = int(el.table_font_size or 14), max(int(el.table_font_size or 14) + 3, int(round(int(el.table_font_size or 14) * 1.25)))
    hdr_fill = resolve_canvas_hex(el.header_fill, theme, theme.surface_hex) or theme.surface_hex
    hdr_col = resolve_canvas_hex(el.header_color, theme, theme.title_hex) or theme.title_hex
    cell_col = resolve_canvas_hex(el.cell_color, theme, theme.body_hex) or theme.body_hex
    stripe_hex = resolve_canvas_hex(el.stripe_fill, theme, theme.surface_hex)
    div_hex, has_hdr = theme.divider_hex.lstrip("#").upper(), bool(el.headers)

    for r_idx, (is_hdr, cells_text) in enumerate(rows):
        data_idx = r_idx - (1 if has_hdr else 0)
        for c_idx, val_str in enumerate(cells_text):
            cell = tbl.cell(r_idx, c_idx)
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            cell.margin_left, cell.margin_right, cell.margin_top, cell.margin_bottom = Pt(TABLE_PAD_X_PT), Pt(TABLE_PAD_X_PT), Pt(TABLE_PAD_Y_PT), Pt(TABLE_PAD_Y_PT)
            cell.fill.solid()
            cell.fill.fore_color.rgb = _hex_to_rgb(hdr_fill if is_hdr else (stripe_hex if (data_idx % 2 == 1 and stripe_hex) else slide_bg_hex))
            tcPr = cell._tc.get_or_add_tcPr()
            for tag, w_pt in (("a:lnL", 0.0), ("a:lnR", 0.0), ("a:lnT", 0.75 if is_hdr else 0.0), ("a:lnB", 1.25 if is_hdr else 0.75)):
                if (old := tcPr.find(qn(tag))) is not None:
                    tcPr.remove(old)
                ln = OxmlElement(tag)
                if w_pt <= 0:
                    ln.append(OxmlElement("a:noFill"))
                else:
                    ln.set("w", str(int(Pt(w_pt)))); ln.set("cap", "flat")
                    ln.append(OxmlElement("a:solidFill")); ln[-1].append(OxmlElement("a:srgbClr")); ln[-1][-1].set("val", div_hex)
                tcPr.append(ln)
            tf = cell.text_frame
            tf.word_wrap = True
            p = tf.paragraphs[0]
            p.alignment = PP_ALIGN.RIGHT if (not is_hdr and c_idx > 0 and _NUMERIC_CELL_RE.fullmatch(val_str)) else PP_ALIGN.LEFT
            _fill_paragraph(p, val_str, fz, line_pt, _hex_to_rgb(hdr_col if is_hdr else cell_col), bold=(is_hdr or (c_idx == 0 and col_count >= 2)))


def _style_font(font, size_pt: int, color_rgb: RGBColor) -> None:
    font.size, font.name, font.color.rgb = Pt(size_pt), FONT_LATIN, color_rgb


def _export_custom_chart(pptx_slide, el: CanvasElement, theme: ThemeSpec) -> None:
    cats, series_list = list(el.chart_categories or []), list(el.chart_series or [])
    if not cats or not series_list:
        return
    ctype = el.chart_type or "bar"
    chart_data = CategoryChartData()
    chart_data.categories = cats
    eff_series = series_list[:1] if ctype == "donut" else series_list
    for s in eff_series:
        chart_data.add_series(s.name, [float(v) for v in s.values])

    chart = pptx_slide.shapes.add_chart(_CHART_TYPE_MAP.get(ctype, XL_CHART_TYPE.COLUMN_CLUSTERED), Pt(el.x), Pt(el.y), Pt(el.w), Pt(el.h), chart_data).chart
    palette = theme.chart_palette
    chart.has_title = bool(el.chart_title and el.chart_title.strip())
    if chart.has_title:
        tf = chart.chart_title.text_frame
        tf.clear()
        _fill_paragraph(tf.paragraphs[0], el.chart_title.strip(), 14, 18, theme.title_rgb, bold=True)

    chart.has_legend = len(eff_series) > 1 or ctype == "donut"
    if chart.has_legend:
        chart.legend.position, chart.legend.include_in_layout = XL_LEGEND_POSITION.BOTTOM, False
        _style_font(chart.legend.font, 10, theme.muted_rgb)

    plot = chart.plots[0]
    for s_idx, (s_model, pptx_series) in enumerate(zip(eff_series, plot.series)):
        fb = palette[s_idx % len(palette)]
        s_rgb = _hex_to_rgb(resolve_canvas_hex(s_model.color, theme, fb) or fb)
        if ctype == "donut":
            for pt_idx in range(len(cats)):
                pt = pptx_series.points[pt_idx]
                pt.format.fill.solid()
                pt.format.fill.fore_color.rgb = _hex_to_rgb(palette[pt_idx % len(palette)])
        elif ctype == "line":
            pptx_series.format.line.color.rgb, pptx_series.format.line.width, pptx_series.smooth = s_rgb, Pt(2.5), False
        else:
            pptx_series.format.fill.solid()
            pptx_series.format.fill.fore_color.rgb = s_rgb

    plot.has_data_labels = True if el.show_values is None else bool(el.show_values)
    if plot.has_data_labels:
        dl = plot.data_labels
        _style_font(dl.font, 10, RGBColor(0xFF, 0xFF, 0xFF) if ctype == "stacked_bar" else theme.body_rgb)
        suffix = (el.value_suffix or "").strip().replace('"', "")
        if suffix:
            dl.number_format = f'0.##"{suffix}"'
        pos = {"bar": XL_DATA_LABEL_POSITION.OUTSIDE_END, "hbar": XL_DATA_LABEL_POSITION.OUTSIDE_END, "stacked_bar": XL_DATA_LABEL_POSITION.CENTER}.get(ctype)
        if pos is not None:
            try:
                dl.position = pos
            except Exception:
                pass

    if ctype != "donut":
        for get_ax, sz, is_val in ((lambda: chart.category_axis, 10, False), (lambda: chart.value_axis, 9, True)):
            try:
                ax = get_ax()
                _style_font(ax.tick_labels.font, sz, theme.muted_rgb)
                if is_val:
                    ax.has_major_gridlines = True
                    ax.major_gridlines.format.line.color.rgb = theme.divider_rgb
                    ax.format.line.fill.background()
                else:
                    ax.format.line.color.rgb = theme.divider_rgb
            except Exception:
                pass


def _export_custom_diagram(pptx_slide, el: CanvasElement, theme: ThemeSpec, slide_bg_hex: str) -> None:
    steps = list(el.diagram_steps or [])
    n = len(steps)
    if n < 2:
        return
    bx, by, bw, bh = float(el.x), float(el.y), float(el.w), float(el.h)
    is_proc = (el.diagram_type or "timeline") == "process"
    gap = (22.0 if n <= 4 else 16.0) if is_proc else (14.0 if n <= 4 else 10.0)
    col_w = (bw - gap * (n - 1)) / n
    title_pt, desc_pt = (14 if col_w >= 145 else 13), (12 if col_w >= 155 else 11)
    pad_x, pad_y = (12.0 if col_w >= 135 else 9.0), (12.0 if is_proc else 11.0)
    clean_acc = (theme.accent_hex or "").strip().lstrip("#")
    lum = (0.2126 * int(clean_acc[0:2], 16) + 0.7152 * int(clean_acc[2:4], 16) + 0.0722 * int(clean_acc[4:6], 16)) / 255.0 if len(clean_acc) == 6 else 0.0
    accent_fg, title_rgb, body_rgb = _hex_to_rgb("#FFFFFF" if lum < 0.62 else "#141416"), _hex_to_rgb(theme.title_hex), _hex_to_rgb(theme.body_hex)

    if not is_proc:
        track_y, node_d, card_y = by + 34.0, 16.0, by + 52.0
        card_h = max(56.0, by + bh - card_y)
        _add_line(pptx_slide, bx + col_w / 2.0, track_y, bx + bw - col_w / 2.0, track_y, _hex_to_rgb(theme.divider_hex), width_pt=2.0)

    for idx, step in enumerate(steps):
        cx = bx + idx * (col_w + gap)
        lbl = (step.label or "").strip() or (f"{idx + 1:02d}" if is_proc else f"0{idx + 1}")
        if is_proc:
            _add_clean_autoshape(pptx_slide, MSO_SHAPE.ROUNDED_RECTANGLE, cx, by, col_w, bh, fill_hex=theme.surface_hex, border_hex=theme.divider_hex, border_w=0.75, radius_pt=12.0)
            bw_b = min(max(34.0, sum(11.0 if ord(c) > 127 else 7.2 for c in lbl) + 16.0), max(34.0, col_w - pad_x * 2))
            ptf = _add_clean_autoshape(pptx_slide, MSO_SHAPE.ROUNDED_RECTANGLE, cx + pad_x, by + pad_y, bw_b, 22.0, fill_hex=theme.accent_hex, radius_pt=11.0).text_frame
            ptf.word_wrap, ptf.auto_size, ptf.vertical_anchor = False, MSO_AUTO_SIZE.NONE, MSO_ANCHOR.MIDDLE
            ptf.margin_left, ptf.margin_right, ptf.margin_top, ptf.margin_bottom = Pt(4), Pt(4), Pt(4), Pt(2)
            ptf.paragraphs[0].alignment = PP_ALIGN.CENTER
            _fill_paragraph(ptf.paragraphs[0], lbl, 10, 12, accent_fg, bold=True)
            ty, th = by + pad_y + 32.0, max(32.0, bh - pad_y * 2 - 32.0)
            if idx < n - 1:
                aw = max(8.0, gap - 8.0)
                _add_clean_autoshape(pptx_slide, MSO_SHAPE.RIGHT_ARROW, cx + col_w + (gap - aw) / 2.0, by + (bh - 13.0) / 2.0, aw, 13.0, fill_hex=theme.accent_hex)
        else:
            ltf = _write_box(pptx_slide, cx, by, col_w, 22.0, lbl, 11, 14, _hex_to_rgb(theme.accent_hex), align=PP_ALIGN.CENTER, bold=True, pad_x=2, pad_y=1, word_wrap=False)
            ltf.margin_bottom = Pt(0)
            _add_clean_autoshape(pptx_slide, MSO_SHAPE.OVAL, cx + col_w / 2.0 - node_d / 2.0, track_y - node_d / 2.0, node_d, node_d, fill_hex=theme.accent_hex, border_hex=slide_bg_hex, border_w=2.0)
            _add_clean_autoshape(pptx_slide, MSO_SHAPE.ROUNDED_RECTANGLE, cx, card_y, col_w, card_h, fill_hex=theme.surface_hex, border_hex=theme.divider_hex, border_w=0.75, radius_pt=10.0)
            ty, th = card_y + pad_y, max(32.0, card_h - pad_y * 2)

        t_str, d_str = (step.title or "").strip(), (step.desc or "").strip()
        tf = _write_box(pptx_slide, cx + pad_x, ty, max(36.0, col_w - pad_x * 2), th, t_str, title_pt, int(round(title_pt * 1.28)), title_rgb, bold=True)
        tf.paragraphs[0].space_after = Pt(6) if d_str else Pt(0)
        if d_str:
            _fill_paragraph(tf.add_paragraph(), d_str, desc_pt, int(round(desc_pt * 1.38)), body_rgb)


def _export_custom_slide(pptx_slide, slide: Slide, theme: ThemeSpec, resolved_styles: dict[tuple[str, str], tuple[int, int, int]], resolved_images: dict[tuple[str, str], pathlib.Path]) -> None:
    bg_hex = resolve_canvas_hex(slide.custom_bg, theme, theme.bg_hex) or theme.bg_hex
    pptx_slide.background.fill.solid()
    pptx_slide.background.fill.fore_color.rgb = _hex_to_rgb(bg_hex)

    for el in slide.custom_elements or []:
        if el.kind == "card":
            rad = float(el.radius if el.radius is not None else 12.0)
            b_hex = resolve_canvas_hex(el.border_color, theme, theme.divider_hex) if el.border_color else None
            _add_clean_autoshape(
                pptx_slide, MSO_SHAPE.ROUNDED_RECTANGLE if rad > 0 else MSO_SHAPE.RECTANGLE, el.x, el.y, el.w, el.h,
                fill_hex=resolve_canvas_hex(el.fill, theme, theme.surface_hex), border_hex=b_hex,
                border_w=float(el.border_width if el.border_width is not None else (1.0 if b_hex else 0.0)), radius_pt=rad if rad > 0 else None,
            )
        elif el.kind == "line":
            col = resolve_canvas_hex(el.color, theme, theme.divider_hex) or theme.divider_hex
            _add_line(pptx_slide, el.x, el.y, el.x + el.w, el.y + el.h, _hex_to_rgb(col), width_pt=float(el.line_width if el.line_width is not None else 1.5))
        elif el.kind == "image":
            img_path = resolved_images.get((slide.slide_id, f"custom:{el.id}"))
            if img_path and el.fit == "cover":
                pptx_slide.shapes.add_picture(io.BytesIO(_cover_image_bytes(img_path, el.w, el.h)), Pt(el.x), Pt(el.y), width=Pt(el.w), height=Pt(el.h))
            elif img_path:
                _add_picture_contain(pptx_slide, img_path, (el.x, el.y, el.w, el.h))
        elif el.kind == "text":
            sz, ln, _ = resolved_styles.get((slide.slide_id, f"custom:{el.id}"), _custom_text_style(el))
            col = resolve_canvas_hex(el.color, theme, theme.body_hex) or theme.body_hex
            _write_box(pptx_slide, el.x, el.y, el.w, el.h, el.text or "", sz, ln, _hex_to_rgb(col), align=_ALIGN_MAP.get(el.align or "left", PP_ALIGN.LEFT), bold=bool(el.bold), pad_x=CUSTOM_PAD_X_PT, pad_y=CUSTOM_PAD_Y_PT)
        elif el.kind == "table":
            _export_custom_table(pptx_slide, el, theme, bg_hex)
        elif el.kind == "chart":
            _export_custom_chart(pptx_slide, el, theme)
        elif el.kind == "diagram":
            _export_custom_diagram(pptx_slide, el, theme, bg_hex)


def _apply_brand_overlay(pptx_slide, slide: Slide, theme: ThemeSpec, brand: dict | None, assets_dir: pathlib.Path | None) -> None:
    if not isinstance(brand, dict) or (slide.layout == SlideLayout.COVER and not slide.custom_elements):
        return
    footer_text, logo_id, logo_pos = (brand.get("footer_text") or "").strip(), (brand.get("logo_asset_id") or "").strip(), brand.get("logo_position") or "top_right"
    logo_path = _resolve_image_path(logo_id, assets_dir) if logo_id else None
    if logo_path is not None:
        _add_picture_contain(pptx_slide, logo_path, (48, 502, 72, 24) if logo_pos == "bottom_left" else (840, 14, 72, 24))
    if footer_text:
        fx = FOOTER_X_BESIDE_LOGO_PT if (logo_path is not None and logo_pos == "bottom_left") else FOOTER_X_PT
        _write_box(pptx_slide, fx, FOOTER_Y_PT, FOOTER_WIDTH_PT, FOOTER_HEIGHT_PT, footer_text, FOOTER_SIZE_PT, FOOTER_LINE_PT, theme.muted_rgb, word_wrap=False)


def _export_fixed_slide(ps, slide: Slide, theme: ThemeSpec, idx: int, total_slides: int, resolved_styles: dict, resolved_images: dict) -> None:
    is_hero = slide.layout in (SlideLayout.COVER, SlideLayout.CLOSING)
    if theme.id != "default":
        ps.background.fill.solid()
        ps.background.fill.fore_color.rgb = theme.cover_bg_rgb if is_hero else theme.bg_rgb
    if theme.decorative:
        for x1, y1, x2, y2, cattr, lw in _CHROME_LINES.get(slide.layout, _CONTENT_CHROME):
            _add_line(ps, x1, y1, x2, y2, getattr(theme, cattr), width_pt=lw)
    if theme.show_page_number and slide.layout != SlideLayout.COVER:
        _write_box(ps, *BOX_PAGE_NUMBER, f"{idx + 1:02d} / {total_slides:02d}", 10, 12, theme.muted_rgb, align=PP_ALIGN.RIGHT, word_wrap=False)

    for role, items in _group_boxes(slide):
        if role == "image":
            _add_picture_contain(ps, resolved_images[(slide.slide_id, items[0][0])], _box_for(slide.layout, "image"))
            continue
        bx, by, bw, bh = _box_for(slide.layout, role, decorative=theme.decorative)
        sz, ln, sa = resolved_styles[(slide.slide_id, role)]
        centered = (not theme.left_aligned_cover) if slide.layout == SlideLayout.COVER else (slide.layout == SlideLayout.CLOSING)
        col_rgb = (theme.cover_title_rgb if is_hero else theme.title_rgb) if role == "title" else (theme.cover_body_rgb if is_hero else theme.body_rgb)
        tf = _configure_textbox(ps, bx, by, bw, bh, pad_x=PAD_X_PT, pad_y=PAD_Y_PT)
        for i, (_, txt) in enumerate(items):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.alignment, p.space_after = PP_ALIGN.CENTER if centered else PP_ALIGN.LEFT, Pt(sa)
            _fill_paragraph(p, txt, sz, ln, col_rgb, bold=(role == "title" and theme.bold_title))
            if role == "bullet":
                pPr = p._p.get_or_add_pPr()
                pPr.set("marL", str(int(Pt(BULLET_INDENT_PT))))
                pPr.set("indent", str(-int(Pt(BULLET_INDENT_PT))))
                if theme.decorative:
                    bc = pPr.makeelement(qn("a:buClr"), {})
                    bc.append(pPr.makeelement(qn("a:srgbClr"), {"val": theme.accent_hex.lstrip("#").upper()}))
                    pPr.append(bc)
                pPr.append(pPr.makeelement(qn("a:buChar"), {"char": "•"}))


def export_pptx(artifact: Artifact, output_path: pathlib.Path, fonts: FontPair | None = None, assets_dir: pathlib.Path | None = None, auto_fit: bool | None = None, brand: dict | None = None) -> None:
    """Validate the IR, measure every block, resolve images, and write PPTX."""
    errors = validate_ir(artifact)
    if errors:
        raise ValueError("Invalid IR:\n" + "\n".join(errors))

    resolved_images: dict[tuple[str, str], pathlib.Path] = {}
    for slide in artifact.slides:
        if slide.custom_elements:
            for cel in slide.custom_elements:
                if cel.kind == "image":
                    ref = (cel.image_asset_id or "").strip()
                    p = _resolve_image_path(ref, assets_dir) if ref else None
                    if p is None:
                        raise ValueError(f"Slide '{slide.slide_id}', element '{cel.id}': [MISSING_IMAGE] Image asset '{ref}' not found.")
                    resolved_images[(slide.slide_id, f"custom:{cel.id}")] = p
            continue
        for el in slide.elements:
            if el.type == "shape":
                raise ValueError(f"Element type 'shape' is not supported by the exporter yet (element '{el.element_id}', slide '{slide.slide_id}').")
            if el.type == "image":
                p = _resolve_image_path(el.content, assets_dir)
                if p is None:
                    raise ValueError(
                        f"Element type 'image' is not supported without assets_dir (element '{el.element_id}', slide '{slide.slide_id}')."
                        if assets_dir is None else f"Slide '{slide.slide_id}', element '{el.element_id}': [MISSING_IMAGE] Image asset '{el.content}' not found."
                    )
                resolved_images[(slide.slide_id, el.element_id)] = p

    if fonts is None:
        fonts = load_fonts()
    from draftboard.user_library import apply_brand_to_theme

    theme = apply_brand_to_theme(get_theme(artifact.template_id), brand)
    resolved_styles, measure_errors = _measure_and_resolve(
        artifact, fonts, auto_fit=artifact.auto_fit if auto_fit is None else auto_fit, decorative=theme.decorative, brand=brand
    )
    if measure_errors:
        raise ValueError("Layout check failed:\n" + "\n".join(measure_errors))

    prs = Presentation()
    prs.slide_width, prs.slide_height = Pt(CANVAS_W_PT), Pt(CANVAS_H_PT)
    prs.core_properties.author = "Draftboard"
    prs.core_properties.title = next((" ".join(el.content.split()) for s in artifact.slides for el in s.elements if el.type == "title" and el.content.strip()), artifact.artifact_id)
    blank_layout, total_slides = prs.slide_layouts[6], len(artifact.slides)

    for idx, slide in enumerate(artifact.slides):
        ps = prs.slides.add_slide(blank_layout)
        if slide.custom_elements:
            _export_custom_slide(ps, slide, theme, resolved_styles, resolved_images)
            _apply_brand_overlay(ps, slide, theme, brand, assets_dir)
        else:
            _apply_brand_overlay(ps, slide, theme, brand, assets_dir)
            _export_fixed_slide(ps, slide, theme, idx, total_slides, resolved_styles, resolved_images)
        if slide.speaker_notes and slide.speaker_notes.strip():
            ps.notes_slide.notes_text_frame.text = slide.speaker_notes.strip()

    output_path = pathlib.Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(output_path))

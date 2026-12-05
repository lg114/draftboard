"""Pure-Python vector PDF & per-page PNG preview renderer (ReportLab + pypdfium2)."""

from __future__ import annotations

import hashlib
import io
import math
import os
import pathlib
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Optional

import pypdfium2 as pdfium
from pptx import Presentation
from pptx.enum.chart import XL_CHART_TYPE
from pptx.enum.shapes import MSO_SHAPE, MSO_SHAPE_TYPE
from pptx.enum.text import PP_ALIGN
from pptx.oxml.ns import qn
from reportlab.lib.colors import Color
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas

from draftboard.measure import _default_ea_candidates, _default_latin_candidates, _is_ea, default_bold_candidates, wrap_line_linear

_CID_CJK_FALLBACK = "STSong-Light"
_PALETTE = (Color(0.0, 0.443, 0.890), Color(0.114, 0.114, 0.122), Color(0.204, 0.659, 0.325), Color(0.902, 0.494, 0.133), Color(0.557, 0.557, 0.576))


@dataclass(frozen=True)
class _RenderFonts:
    latin: str
    latin_bold: str
    ea: str
    ea_bold: str


_FONT_CACHE: dict[tuple[str, str, str, str], _RenderFonts] = {}
_FONT_REG_LOCK = threading.Lock()
_RL_CHAR_WIDTHS: dict[tuple[str, str, float], dict[str, float]] = {}


def _font_reg_name(prefix: str, path: pathlib.Path) -> str:
    return f"{prefix}_{hashlib.sha1(str(path.resolve()).encode('utf-8')).hexdigest()[:10]}"


def _try_register_ttf(prefix: str, path: pathlib.Path, subfont_index: int = 0) -> Optional[str]:
    if not path.is_file():
        return None
    name = _font_reg_name(prefix, path)
    with _FONT_REG_LOCK:
        if name in pdfmetrics.getRegisteredFontNames():
            return name
        try:
            pdfmetrics.registerFont(TTFont(name, str(path), **({"subfontIndex": subfont_index} if path.suffix.lower() == ".ttc" else {})))
            return name
        except Exception:
            return None


def _ensure_cid_fallback() -> str:
    with _FONT_REG_LOCK:
        if _CID_CJK_FALLBACK not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(UnicodeCIDFont(_CID_CJK_FALLBACK))
    return _CID_CJK_FALLBACK


def _infer_bold_sibling(regular_path: pathlib.Path) -> Optional[pathlib.Path]:
    p, stem, ext = regular_path.parent, regular_path.stem, regular_path.suffix
    cands = [p / f"{re.sub(pat, 'Bold', stem, flags=re.I)}{ext}" for pat in (r"(?<=-)Regular$", r"Regular$")] + [
        p / f"{stem}-Bold{ext}", p / f"{stem} Bold{ext}", p / f"{stem}bd{ext}", p / f"{stem}b{ext}",
    ]
    return next((c for c in cands if c != regular_path and c.is_file()), None)


def _pick_font(prefix: str, cands: list[pathlib.Path], fallback: str, subfont_index: int = 0) -> tuple[str, Optional[pathlib.Path]]:
    for cand in cands:
        if cand.is_file() and (reg := _try_register_ttf(prefix, cand, subfont_index=subfont_index)):
            return reg, cand
    return fallback, None


def _resolve_render_fonts() -> _RenderFonts:
    k = tuple(os.environ.get(v, "").strip() for v in ("DRAFTBOARD_LATIN_FONT", "DRAFTBOARD_LATIN_BOLD_FONT", "DRAFTBOARD_EA_FONT", "DRAFTBOARD_EA_BOLD_FONT"))
    if k in _FONT_CACHE:
        return _FONT_CACHE[k]
    env_l, env_lb, env_e, env_eb = k
    lb_def, eb_def = default_bold_candidates()
    l_name, l_path = _pick_font("DBLatin", ([pathlib.Path(env_l)] if env_l else []) + _default_latin_candidates(), "Helvetica")
    lb_name, _ = _pick_font("DBLatinBold", ([pathlib.Path(env_lb)] if env_lb else []) + ([s] if l_path and (s := _infer_bold_sibling(l_path)) else []) + ([] if env_l else lb_def), "Helvetica-Bold" if l_name == "Helvetica" else l_name)
    e_name, e_path = _pick_font("DBEA", ([pathlib.Path(env_e)] if env_e else []) + _default_ea_candidates(), _ensure_cid_fallback())
    eb_name, _ = _pick_font("DBEABold", ([pathlib.Path(env_eb)] if env_eb else []) + ([s] if e_path and (s := _infer_bold_sibling(e_path)) else []) + ([] if env_e else eb_def), e_name)
    resolved = _RenderFonts(latin=l_name, latin_bold=lb_name, ea=e_name, ea_bold=eb_name)
    _FONT_CACHE[k] = resolved
    return resolved


def _rgb_to_color(rgb_obj, default: Color = Color(0.15, 0.15, 0.15)) -> Color:
    if rgb_obj is None:
        return default
    try:
        h = str(rgb_obj).lstrip("#")
        if len(h) == 6:
            return Color(int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)
    except (ValueError, TypeError):
        pass
    return default


def _solid_fill_color(fill_obj, default: Optional[Color] = None) -> Optional[Color]:
    try:
        if fill_obj.type == 1 and fill_obj.fore_color and fill_obj.fore_color.rgb:
            return _rgb_to_color(fill_obj.fore_color.rgb, default or Color(0.15, 0.15, 0.15))
    except (AttributeError, TypeError, ValueError):
        pass
    return default


def _line_color_width(line_obj, default_col: Optional[Color] = None) -> tuple[Optional[Color], float]:
    try:
        if line_obj.fill.type not in (None, 1):
            return None, 0.0
    except (AttributeError, TypeError, ValueError):
        pass
    try:
        if line_obj.color and line_obj.color.rgb:
            return _rgb_to_color(line_obj.color.rgb, default_col or Color(0.15, 0.15, 0.15)), (float(line_obj.width.pt) if line_obj.width else 1.0)
    except (AttributeError, TypeError, ValueError):
        pass
    return None, 0.0


def _split_script_runs(text: str, fonts: _RenderFonts, bold: bool) -> list[tuple[str, str]]:
    if not text:
        return []
    lf, ef = (fonts.latin_bold, fonts.ea_bold) if bold else (fonts.latin, fonts.ea)
    runs, cur_f, start = [], (ef if _is_ea(text[0]) else lf), 0
    for idx, ch in enumerate(text[1:], start=1):
        f = ef if _is_ea(ch) else lf
        if f != cur_f:
            runs.append((cur_f, text[start:idx]))
            cur_f, start = f, idx
    runs.append((cur_f, text[start:]))
    return runs


def _char_width_lookup(fonts: _RenderFonts, size_pt: float, bold: bool):
    lf, ef = (fonts.latin_bold, fonts.ea_bold) if bold else (fonts.latin, fonts.ea)
    sz = float(size_pt)
    if len(_RL_CHAR_WIDTHS) > 256:
        _RL_CHAR_WIDTHS.clear()
    tab = _RL_CHAR_WIDTHS.setdefault((lf, ef, sz), {})
    return lambda ch: tab[ch] if ch in tab else tab.setdefault(ch, pdfmetrics.stringWidth(ch, ef if ord(ch) >= 0x2E80 else lf, sz))


def _measure_dual_width(text: str, size_pt: float, fonts: _RenderFonts, bold: bool) -> float:
    return sum(pdfmetrics.stringWidth(chunk, fn, size_pt) for fn, chunk in _split_script_runs(text, fonts, bold))


def _wrap_line(text: str, max_w: float, size_pt: float, fonts: _RenderFonts, bold: bool) -> list[str]:
    if not text or max_w <= 0:
        return [text or ""]
    return wrap_line_linear(text, max_w, _char_width_lookup(fonts, size_pt, bold), trim=True, record_overlong=False)[0] or [""]


def _draw_dual_text(c: rl_canvas.Canvas, x: float, y_base: float, text: str, size_pt: float, fonts: _RenderFonts, bold: bool, color: Color) -> None:
    if not text:
        return
    c.setFillColor(color)
    cur_x = x
    for fn, chunk in _split_script_runs(text, fonts, bold):
        c.setFont(fn, size_pt)
        c.drawString(cur_x, y_base, chunk)
        cur_x += pdfmetrics.stringWidth(chunk, fn, size_pt)


def _para_run_style(para, default_sz: float = 18.0, default_bold: bool = False, default_col: Color = Color(0.15, 0.15, 0.15)) -> tuple[float, bool, Color]:
    runs = list(para.runs)
    t = next((r for r in runs if r.text), runs[0] if runs else None)
    if t is None:
        return default_sz, default_bold, default_col
    sz = float(t.font.size.pt) if t.font.size else default_sz
    bold = bool(t.font.bold) if t.font.bold is not None else default_bold
    col = default_col
    try:
        if t.font.color and t.font.color.type == 1 and t.font.color.rgb:
            col = _rgb_to_color(t.font.color.rgb, default_col)
    except (AttributeError, TypeError, ValueError):
        pass
    return sz, bold, col


def _fmt_chart_num(val: float, suffix: str = "") -> str:
    s = str(int(round(val))) if abs(val - round(val)) < 1e-6 else (f"{val:.1f}" if abs(val) >= 100 else f"{val:.2f}").rstrip("0").rstrip(".")
    return f"{s}{suffix}"


def _fill_rect(c: rl_canvas.Canvas, x: float, y_bot: float, w: float, h: float, col: Color, r: float = 0.0) -> None:
    c.saveState()
    c.setFillColor(col)
    c.roundRect(x, y_bot, w, h, r, stroke=0, fill=1) if r > 0 else c.rect(x, y_bot, w, h, stroke=0, fill=1)
    c.restoreState()


def _stroke_line(c: rl_canvas.Canvas, x1: float, y1: float, x2: float, y2: float, col: Color, width: float, cap: int = 0) -> None:
    c.saveState()
    c.setStrokeColor(col)
    c.setLineWidth(width)
    if cap:
        c.setLineCap(cap)
    c.line(x1, y1, x2, y2)
    c.restoreState()


def _render_pptx_table(c: rl_canvas.Canvas, shape, slide_h: float, fonts: _RenderFonts) -> None:
    tbl = shape.table
    if not tbl.rows or not tbl.columns:
        return
    bx, by, bw, bh = float(shape.left.pt), float(shape.top.pt), float(shape.width.pt), float(shape.height.pt)
    cw_raw, rh_raw = [float(col.width.pt) for col in tbl.columns], [float(row.height.pt) for row in tbl.rows]
    col_widths, row_heights = [w * (bw / (sum(cw_raw) or bw)) for w in cw_raw], [h * (bh / (sum(rh_raw) or bh)) for h in rh_raw]

    cur_y = by
    for r_idx, rh in enumerate(row_heights):
        cur_x = bx
        for c_idx, cw in enumerate(col_widths):
            cell = tbl.cell(r_idx, c_idx)
            if (fill_col := _solid_fill_color(cell.fill)) is not None:
                _fill_rect(c, cur_x, slide_h - cur_y - rh, cw, rh, fill_col)
            tcPr = cell._tc.find(qn("a:tcPr"))
            for tag, yp in (("a:lnT", slide_h - cur_y), ("a:lnB", slide_h - cur_y - rh)):
                ln = tcPr.find(qn(tag)) if tcPr is not None else None
                srgb = ln.find("a:solidFill/a:srgbClr", namespaces={"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}) if (ln is not None and ln.find(qn("a:noFill")) is None) else None
                if srgb is not None and srgb.get("val"):
                    _stroke_line(c, cur_x, yp, cur_x + cw, yp, _rgb_to_color(srgb.get("val")), max(0.25, int(ln.get("w") or "9525") / 12700.0))

            tf = cell.text_frame
            raw_txt = (tf.text or "").replace("\x0b", "\n").strip()
            if raw_txt:
                pl, pr = (float(cell.margin_left.pt) if cell.margin_left else 8.0), (float(cell.margin_right.pt) if cell.margin_right else 8.0)
                p0 = tf.paragraphs[0]
                sz, bold, col = _para_run_style(p0, 13.0, False, Color(0.2, 0.2, 0.22))
                wrapped = [wl for part in raw_txt.split("\n") for wl in _wrap_line(part, max(8.0, cw - pl - pr), sz, fonts, bold)]
                line_h = sz * 1.2
                vis = wrapped[:max(1, int((rh - 4) // line_h))]
                sy = cur_y + max(2.0, (rh - len(vis) * line_h) / 2.0)
                for li, ln_txt in enumerate(vis):
                    lw = _measure_dual_width(ln_txt, sz, fonts, bold)
                    tx = (cur_x + cw - pr - lw) if p0.alignment == PP_ALIGN.RIGHT else ((cur_x + (cw - lw) / 2.0) if p0.alignment == PP_ALIGN.CENTER else cur_x + pl)
                    _draw_dual_text(c, tx, slide_h - (sy + li * line_h + sz * 0.82), ln_txt, sz, fonts, bold, col)
            cur_x += cw
        cur_y += rh


def _render_pptx_chart(c: rl_canvas.Canvas, shape, slide_h: float, fonts: _RenderFonts) -> None:
    chart = shape.chart
    if not chart.plots or not chart.plots[0].series:
        return
    plot = chart.plots[0]
    cats = [str(cat) for cat in plot.categories]
    if not cats:
        return

    title_col, muted_col, grid_col, body_col = Color(0.12, 0.12, 0.14), Color(0.45, 0.45, 0.48), Color(0.86, 0.86, 0.89), Color(0.25, 0.25, 0.28)
    chart_title = ""
    try:
        if chart.has_title and chart.chart_title and chart.chart_title.has_text_frame:
            chart_title = (chart.chart_title.text_frame.text or "").strip()
            _, _, title_col = _para_run_style(chart.chart_title.text_frame.paragraphs[0], 13.5, True, title_col)
    except (AttributeError, IndexError):
        pass
    is_radial = chart.chart_type in (XL_CHART_TYPE.DOUGHNUT, XL_CHART_TYPE.PIE)
    if not is_radial:
        try:
            if chart.category_axis.tick_labels.font.color.rgb:
                muted_col = _rgb_to_color(chart.category_axis.tick_labels.font.color.rgb, muted_col)
            if chart.value_axis.major_gridlines.format.line.color.rgb:
                grid_col = _rgb_to_color(chart.value_axis.major_gridlines.format.line.color.rgb, grid_col)
        except (AttributeError, TypeError, ValueError):
            pass

    show_vals, suffix = True, ""
    try:
        show_vals = bool(plot.has_data_labels)
        if show_vals and plot.data_labels:
            if plot.data_labels.font.color.rgb:
                body_col = _rgb_to_color(plot.data_labels.font.color.rgb, body_col)
            m = re.search(r'"([^"]+)"', plot.data_labels.number_format or "")
            suffix = m.group(1) if m else ""
    except (AttributeError, TypeError, ValueError):
        pass

    is_line = chart.chart_type in (XL_CHART_TYPE.LINE, XL_CHART_TYPE.LINE_MARKERS)
    series_data = [
        (
            str(s.name or f"Series {si + 1}"),
            [float(v) if v is not None else 0.0 for v in s.values],
            (_line_color_width(s.format.line, _PALETTE[si % 5])[0] if is_line else _solid_fill_color(s.format.fill, _PALETTE[si % 5])) or _PALETTE[si % 5],
            [_solid_fill_color(s.points[pi].format.fill, _PALETTE[pi % 5]) for pi in (range(len(cats)) if is_radial else ())],
        )
        for si, s in enumerate(plot.series)
    ]

    bx, by, bw, bh = float(shape.left.pt), float(shape.top.pt), float(shape.width.pt), float(shape.height.pt)
    top_pad, show_leg = (26.0 if chart_title else 10.0), (len(series_data) > 1 or is_radial)
    leg_h = 22.0 if show_leg else 4.0
    if chart_title:
        _draw_dual_text(c, bx + 4, slide_h - (by + 16), chart_title, 13.5, fonts, True, title_col)

    def draw_lbl(cxp: float, y_base: float, val: float, col: Color, sz: float = 9.0, center: bool = True, right_of_x: bool = False) -> None:
        lbl = _fmt_chart_num(val, suffix)
        lw = _measure_dual_width(lbl, sz, fonts, True)
        x = (cxp - lw / 2.0) if center else (cxp if right_of_x else cxp - lw)
        _draw_dual_text(c, x, y_base, lbl, sz, fonts, True, col)

    if is_radial:
        _, vals, _, pt_cols = series_data[0]
        total_v, area_h = (sum(max(0.0, v) for v in vals) or 1.0), max(40.0, bh - top_pad - leg_h - 8.0)
        outer_r = max(12.0, min(bw * 0.36, area_h * 0.46) - (12.0 if show_vals else 0.0))
        inner_r = outer_r * (0.56 if chart.chart_type == XL_CHART_TYPE.DOUGHNUT else 0.0)
        cx, cy_pdf, ang_deg = bx + bw * 0.5, slide_h - (by + top_pad + area_h * 0.5), 90.0
        for iv, val in enumerate(vals):
            v, sweep = max(0.0, val), (max(0.0, val) / total_v) * 360.0
            if sweep <= 0.1:
                continue
            steps, p = max(8, int(math.ceil(sweep / 6.0))), c.beginPath()
            p.moveTo(cx + outer_r * math.cos(math.radians(ang_deg)), cy_pdf + outer_r * math.sin(math.radians(ang_deg)))
            for st in range(1, steps + 1):
                a = math.radians(ang_deg - sweep * (st / steps))
                p.lineTo(cx + outer_r * math.cos(a), cy_pdf + outer_r * math.sin(a))
            if inner_r > 1.0:
                for st in range(steps, -1, -1):
                    a = math.radians(ang_deg - sweep * (st / steps))
                    p.lineTo(cx + inner_r * math.cos(a), cy_pdf + inner_r * math.sin(a))
            else:
                p.lineTo(cx, cy_pdf)
            p.close()
            c.saveState()
            c.setFillColor(pt_cols[iv] or _PALETTE[iv % 5])
            c.drawPath(p, stroke=0, fill=1)
            c.restoreState()
            if show_vals and sweep >= 18.0:
                mid, lr, lbl = math.radians(ang_deg - sweep / 2.0), outer_r + 12.0, _fmt_chart_num(v, suffix)
                lw = _measure_dual_width(lbl, 9.5, fonts, True)
                lx = min(bx + bw - lw - 2.0, max(bx + 2.0, cx + lr * math.cos(mid) - lw / 2.0))
                ly = min(slide_h - (by + top_pad + 8.0), max(slide_h - (by + bh - leg_h - 4.0), cy_pdf + lr * math.sin(mid) - 3.5))
                _draw_dual_text(c, lx, ly, lbl, 9.5, fonts, True, body_col)
            ang_deg -= sweep
        leg_items = [(cats[i], pt_cols[i] or _PALETTE[i % 5]) for i in range(len(cats))]
    elif chart.chart_type == XL_CHART_TYPE.BAR_CLUSTERED:
        all_v = [v for _, vals, _, _ in series_data for v in vals]
        min_v, max_v = min(0.0, min(all_v, default=0.0)), max(0.0, max(all_v, default=1.0))
        span = max(max_v - min_v, 1e-6)
        label_w = min(bw * 0.34, max(54.0, max(_measure_dual_width(cat, 10.0, fonts, False) for cat in cats) + 12.0))
        neg_pad = (max((_measure_dual_width(_fmt_chart_num(v, suffix), 9.5, fonts, True) for v in all_v if v < 0.0), default=0.0) + 10.0) if show_vals and min_v < 0.0 else 0.0
        cat_end = bx + label_w
        px, pw, py, ph = cat_end + neg_pad, max(40.0, bw - label_w - neg_pad - (38.0 if show_vals else 12.0)), by + top_pad, max(40.0, bh - top_pad - leg_h - 8.0)
        slot_h = ph / max(1, len(cats))
        group_h, bar_h, zero_x = slot_h * 0.68, max(4.0, (slot_h * 0.68) / len(series_data) - (2.0 if len(series_data) > 1 else 0.0)), px + ((0.0 - min_v) / span) * pw
        _stroke_line(c, zero_x, slide_h - py, zero_x, slide_h - (py + ph), grid_col, 0.75)
        w_of = _char_width_lookup(fonts, 10.0, False)
        ell_w = w_of("…")
        for ci, cat in enumerate(cats):
            s_top, fcat = py + ci * slot_h, cat
            if _measure_dual_width(cat, 10.0, fonts, False) > label_w - 10.0:
                acc = 0.0
                for k_i, ch in enumerate(cat):
                    if acc + w_of(ch) + ell_w > label_w - 10.0:
                        fcat = (cat[:k_i].rstrip() or cat[:1]) + "…"
                        break
                    acc += w_of(ch)
            _draw_dual_text(c, cat_end - 8.0 - _measure_dual_width(fcat, 10.0, fonts, False), slide_h - (s_top + slot_h / 2.0 + 3.5), fcat, 10.0, fonts, False, muted_col)
            g_top = s_top + (slot_h - group_h) / 2.0
            for si, (_, vals, scol, _) in enumerate(series_data):
                v = vals[ci] if ci < len(vals) else 0.0
                vx = px + ((v - min_v) / span) * pw
                xl, bw_bar, yb = min(zero_x, vx), max(1.5, abs(vx - zero_x)), g_top + si * (bar_h + 2.0)
                _fill_rect(c, xl, slide_h - yb - bar_h, bw_bar, bar_h, scol, r=min(3.0, bar_h / 2.5))
                if show_vals:
                    draw_lbl((xl + bw_bar + 5.0) if v >= 0 else (xl - 4.0), slide_h - (yb + bar_h / 2.0 + 3.2), v, body_col, 9.5, center=False, right_of_x=(v >= 0))
        leg_items = [(n, col) for n, _, col, _ in series_data]
    else:
        is_stacked, n_cat, n_ser = chart.chart_type == XL_CHART_TYPE.COLUMN_STACKED, len(cats), len(series_data)
        if is_stacked:
            raw_max = max((sum(max(0.0, vals[ci]) for _, vals, _, _ in series_data if ci < len(vals)) for ci in range(n_cat)), default=1.0)
            min_v = min(0.0, min((sum(min(0.0, vals[ci]) for _, vals, _, _ in series_data if ci < len(vals)) for ci in range(n_cat)), default=0.0))
        else:
            all_v = [v for _, vals, _, _ in series_data for v in vals]
            raw_max, min_v = max(all_v, default=1.0), min(0.0, min(all_v, default=0.0))
        span = max(max(raw_max * 1.12, 1e-6) - min_v, 1e-6)
        t_lbls = [_fmt_chart_num(min_v + span * (ti / 4)) for ti in range(5)]
        y_axis_w = min(max(34.0, max(_measure_dual_width(tl, 8.5, fonts, False) for tl in t_lbls) + 10.0), max(34.0, bw * 0.24))
        px, pw, py, ph = bx + y_axis_w, max(40.0, bw - y_axis_w - 10.0), by + top_pad + 8.0, max(40.0, bh - top_pad - 28.0 - leg_h)

        for ti, tl in enumerate(t_lbls):
            gy = py + ph * (1.0 - ti / 4)
            _stroke_line(c, px, slide_h - gy, px + pw, slide_h - gy, grid_col, 0.75 if ti == 0 else 0.5)
            _draw_dual_text(c, px - 6.0 - _measure_dual_width(tl, 8.5, fonts, False), slide_h - (gy + 3.0), tl, 8.5, fonts, False, muted_col)

        slot_w = pw / max(1, n_cat)
        for ci, cat in enumerate(cats):
            _draw_dual_text(c, px + (ci + 0.5) * slot_w - _measure_dual_width(cat, 9.5, fonts, False) / 2.0, slide_h - (py + ph + 14.0), cat, 9.5, fonts, False, muted_col)

        if is_line:
            for _, vals, scol, _ in series_data:
                pts = [(px + (ci + 0.5) * slot_w, py + ph * (1.0 - ((vals[ci] if ci < len(vals) else 0.0) - min_v) / span), vals[ci] if ci < len(vals) else 0.0) for ci in range(n_cat)]
                c.saveState()
                c.setStrokeColor(scol)
                c.setLineWidth(2.2)
                for i in range(len(pts) - 1):
                    c.line(pts[i][0], slide_h - pts[i][1], pts[i + 1][0], slide_h - pts[i + 1][1])
                c.setFillColor(scol)
                for cxp, cyp, _ in pts:
                    c.circle(cxp, slide_h - cyp, 3.5, stroke=0, fill=1)
                c.restoreState()
                if show_vals:
                    for cxp, cyp, v in pts:
                        draw_lbl(cxp, slide_h - (cyp - 7.0), v, body_col)
        else:
            group_w = min(slot_w * 0.64, 56.0 * n_ser)
            bar_w = min(slot_w * 0.56, 68.0) if is_stacked else max(6.0, (group_w - max(0, n_ser - 1) * 3.0) / max(1, n_ser))
            base_y = py + ph * (1.0 - (0.0 - min_v) / span)
            for ci in range(n_cat):
                c_pos, c_neg = 0.0, 0.0
                top_si = max((si for si, (_, vals, _, _) in enumerate(series_data) if (vals[ci] if ci < len(vals) else 0.0) > 0.0), default=-1)
                g_left = px + (ci + 0.5) * slot_w - (bar_w / 2.0 if is_stacked else group_w / 2.0)
                for si, (_, vals, scol, _) in enumerate(series_data):
                    v = vals[ci] if ci < len(vals) else 0.0
                    if is_stacked and abs(v) < 1e-9:
                        continue
                    if is_stacked:
                        if v >= 0.0:
                            yb, yt = py + ph * (1.0 - (c_pos - min_v) / span), py + ph * (1.0 - (c_pos + v - min_v) / span)
                            c_pos += v
                        else:
                            yt, yb = py + ph * (1.0 - (c_neg - min_v) / span), py + ph * (1.0 - (c_neg + v - min_v) / span)
                            c_neg += v
                        bx_bar, bh_bar, b_top = g_left, max(1.5, abs(yb - yt)), min(yt, yb)
                        r_val = min(3.0, bar_w / 4.0) if (si == top_si and bh_bar >= 6.0) else 0.0
                        _fill_rect(c, bx_bar, slide_h - b_top - bh_bar, bar_w, bh_bar, scol, r=r_val)
                        if r_val > 0:
                            _fill_rect(c, bx_bar, slide_h - b_top - bh_bar, bar_w, min(3.5, bh_bar / 2.0), scol)
                        if show_vals and bh_bar >= 15.0:
                            lum = 0.2126 * scol.red + 0.7152 * scol.green + 0.0722 * scol.blue
                            if _measure_dual_width(_fmt_chart_num(v, suffix), 8.8, fonts, True) <= bar_w + 6.0:
                                draw_lbl(bx_bar + bar_w / 2.0, slide_h - (b_top + bh_bar / 2.0 + 3.0), v, Color(1, 1, 1) if lum < 0.62 else Color(0.1, 0.1, 0.12), sz=8.8)
                    else:
                        yt, bx_bar = py + ph * (1.0 - (v - min_v) / span), g_left + si * (bar_w + 3.0)
                        bh_bar, b_top = max(1.5, abs(base_y - yt)), min(yt, base_y)
                        _fill_rect(c, bx_bar, slide_h - b_top - bh_bar, bar_w, bh_bar, scol, r=min(3.0, bar_w / 3.0))
                        if show_vals:
                            draw_lbl(bx_bar + bar_w / 2.0, slide_h - (b_top - 4.5), v, body_col)
        leg_items = [(n, col) for n, _, col, _ in series_data]

    if show_leg:
        widths = [12.0 + _measure_dual_width(lbl, 9.0, fonts, False) for lbl, _ in leg_items]
        cur_x = bx + max(4.0, (bw - (sum(widths) + 14.0 * max(0, len(leg_items) - 1))) / 2.0)
        for (lbl, col), iw in zip(leg_items, widths):
            _fill_rect(c, cur_x, slide_h - (by + bh - 14 + 7.5), 7.5, 7.5, col, r=2.0)
            _draw_dual_text(c, cur_x + 11.0, slide_h - (by + bh - 14 + 7.0), lbl, 9.0, fonts, False, muted_col)
            cur_x += iw + 14.0


def _extract_slide_title(slide) -> str:
    """Extract primary visible title text from a PPTX slide for PDF bookmarks."""
    best_upper, fallback = None, None
    for idx, shape in enumerate(slide.shapes):
        if not shape.has_text_frame or not (text := (shape.text_frame.text or "").replace("\x0b", "\n").strip()):
            continue
        top_pt = float(shape.top.pt) if hasattr(shape, "top") else 0.0
        if (top_pt >= 490.0 and re.fullmatch(r"\d+\s*/\s*\d+", text)) or not (first_line := next((ln.strip() for ln in text.splitlines() if ln.strip()), "")):
            continue
        compact = " ".join(first_line.split())
        snippet = compact[:60] + ("…" if len(compact) > 60 else "")
        size_pt = _para_run_style(shape.text_frame.paragraphs[0], 12.0)[0] if shape.text_frame.paragraphs else 12.0
        if top_pt < 490.0:
            score = (round(size_pt, 1), -top_pt, -idx, snippet)
            if best_upper is None or score > best_upper:
                best_upper = score
        elif fallback is None and size_pt >= 11.0:
            fallback = snippet
    return best_upper[3] if best_upper is not None else (fallback or "")


def _draw_autoshape(c: rl_canvas.Canvas, shape, slide_h: float) -> None:
    bx, by, bw, bh = float(shape.left.pt), float(shape.top.pt), float(shape.width.pt), float(shape.height.pt)
    fill_col, (stroke_col, stroke_w) = _solid_fill_color(shape.fill), _line_color_width(shape.line)
    has_fill, has_stroke = fill_col is not None, stroke_col is not None and stroke_w > 0
    if not (has_fill or has_stroke):
        return
    try:
        auto_type = shape.auto_shape_type
    except (AttributeError, ValueError):
        auto_type = None
    rad = max(0.0, float(shape.adjustments[0]) * min(bw, bh)) if (auto_type == MSO_SHAPE.ROUNDED_RECTANGLE and len(shape.adjustments) > 0) else 0.0
    c.saveState()
    if has_fill:
        c.setFillColor(fill_col)
    if has_stroke:
        c.setStrokeColor(stroke_col)
        c.setLineWidth(stroke_w)
    f_flag, s_flag = int(has_fill), int(has_stroke)
    if auto_type == MSO_SHAPE.OVAL:
        c.ellipse(bx, slide_h - by - bh, bx + bw, slide_h - by, stroke=s_flag, fill=f_flag)
    elif auto_type == MSO_SHAPE.RIGHT_ARROW:
        sh, my, ty, by_p, sx = bh * 0.36, slide_h - (by + bh / 2.0), slide_h - by, slide_h - (by + bh), bx + bw - min(bw * 0.52, bh * 0.85)
        p = c.beginPath()
        for i, (px, py) in enumerate(((bx, my + sh / 2.0), (sx, my + sh / 2.0), (sx, ty), (bx + bw, my), (sx, by_p), (sx, my - sh / 2.0), (bx, my - sh / 2.0))):
            p.moveTo(px, py) if i == 0 else p.lineTo(px, py)
        p.close()
        c.drawPath(p, stroke=s_flag, fill=f_flag)
    elif rad > 0.1:
        c.roundRect(bx, slide_h - by - bh, bw, bh, rad, stroke=s_flag, fill=f_flag)
    else:
        c.rect(bx, slide_h - by - bh, bw, bh, stroke=s_flag, fill=f_flag)
    c.restoreState()


def _draw_text_shape(c: rl_canvas.Canvas, shape, slide_h: float, fonts: _RenderFonts) -> None:
    bx, by, bw, bh, tf = float(shape.left.pt), float(shape.top.pt), float(shape.width.pt), float(shape.height.pt), shape.text_frame
    ml, mr, mt = (float(tf.margin_left.pt) if tf.margin_left is not None else 0.0), (float(tf.margin_right.pt) if tf.margin_right is not None else 0.0), (float(tf.margin_top.pt) if tf.margin_top is not None else 0.0)
    cursor_y, box_bottom = by + mt, by + bh

    for para in tf.paragraphs:
        sz, bold, text_col = _para_run_style(para)
        line_pt = float(para.line_spacing.pt) if (para.line_spacing is not None and hasattr(para.line_spacing, "pt")) else (sz * float(para.line_spacing) if isinstance(para.line_spacing, (int, float)) else sz * 1.25)
        space_after = float(para.space_after.pt) if (para.space_after is not None and hasattr(para.space_after, "pt")) else 0.0
        pPr = para._p.find(qn("a:pPr"))
        is_bullet = pPr is not None and pPr.find(qn("a:buChar")) is not None
        bullet_col, indent_pt = None, 0.0
        if is_bullet:
            srgb = pPr.find("a:buClr/a:srgbClr", namespaces={"a": "http://schemas.openxmlformats.org/drawingml/2006/main"})
            bullet_col = _rgb_to_color(srgb.get("val")) if (srgb is not None and srgb.get("val")) else None
            try:
                indent_pt = int(pPr.get("marL")) / 12700.0 if pPr.get("marL") else 14.0
            except ValueError:
                indent_pt = 14.0

        raw = (para.text or "").replace("\x0b", "\n")
        avail_w = max(10.0, bw - ml - mr - (indent_pt if is_bullet else 0.0))
        wrapped = raw.split("\n") if tf.word_wrap is False else [wl for hl in raw.split("\n") for wl in _wrap_line(hl, avail_w, sz, fonts, bold)]
        for li, line_str in enumerate(wrapped):
            if cursor_y + sz * 0.4 > box_bottom + 4:
                break
            y_base = slide_h - (cursor_y + sz * 0.86)
            lw = _measure_dual_width(line_str, sz, fonts, bold)
            draw_x = (bx + ml + max(0.0, (bw - ml - mr - lw) / 2.0)) if para.alignment == PP_ALIGN.CENTER else ((bx + bw - mr - lw) if para.alignment == PP_ALIGN.RIGHT else bx + ml + (indent_pt if is_bullet else 0.0))
            if is_bullet and li == 0 and line_str.strip():
                r = max(2.2, sz * 0.16)
                c.setFillColor(bullet_col or text_col)
                c.circle(bx + ml + r + 1.5, y_base + sz * 0.32, r, stroke=0, fill=1)
            _draw_dual_text(c, draw_x, y_base, line_str, sz, fonts, bold, text_col)
            cursor_y += line_pt
        cursor_y += space_after


def _render_pptx_to_pdf(pptx_path: pathlib.Path, pdf_path: pathlib.Path) -> int:
    """Render a Draftboard PPTX directly into a vector PDF via ReportLab."""
    prs = Presentation(str(pptx_path))
    slide_w, slide_h, fonts = float(prs.slide_width.pt), float(prs.slide_height.pt), _resolve_render_fonts()
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_pdf = pdf_path.with_name(f".{pdf_path.name}.{os.getpid()}.tmp")
    c = rl_canvas.Canvas(str(tmp_pdf), pagesize=(slide_w, slide_h))
    first_title = _extract_slide_title(prs.slides[0]) if len(prs.slides) > 0 else ""
    c.setTitle((prs.core_properties.title or "").strip() or first_title or pptx_path.stem)
    c.setAuthor((prs.core_properties.author or "").strip() or "Draftboard")
    c.setSubject("Generated by Draftboard")

    for s_idx, slide in enumerate(prs.slides, start=1):
        bkey, stitle = f"slide-{s_idx}", _extract_slide_title(slide)
        c.bookmarkPage(bkey)
        c.addOutlineEntry(f"{s_idx:02d}. {stitle}" if stitle else f"第 {s_idx} 页", bkey, level=0)
        bg = _solid_fill_color(slide.background.fill, Color(1, 1, 1)) or Color(1, 1, 1)
        c.setFillColor(bg)
        c.rect(0, 0, slide_w, slide_h, stroke=0, fill=1)
        for shape in slide.shapes:
            if shape.shape_type == MSO_SHAPE_TYPE.LINE or hasattr(shape, "begin_x"):
                lc, lw = _line_color_width(shape.line, Color(0.85, 0.85, 0.87))
                _stroke_line(c, float(shape.begin_x.pt), slide_h - float(shape.begin_y.pt), float(shape.end_x.pt), slide_h - float(shape.end_y.pt), lc or Color(0.85, 0.85, 0.87), lw or 1.0, cap=1)
            elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                c.drawImage(ImageReader(io.BytesIO(shape.image.blob)), float(shape.left.pt), slide_h - float(shape.top.pt) - float(shape.height.pt), width=float(shape.width.pt), height=float(shape.height.pt), mask="auto")
            elif shape.shape_type == MSO_SHAPE_TYPE.AUTO_SHAPE:
                _draw_autoshape(c, shape, slide_h)
                if shape.has_text_frame and (shape.text_frame.text or "").strip():
                    _draw_text_shape(c, shape, slide_h, fonts)
            elif shape.has_table:
                _render_pptx_table(c, shape, slide_h, fonts)
            elif shape.has_chart:
                _render_pptx_chart(c, shape, slide_h, fonts)
            elif shape.has_text_frame:
                _draw_text_shape(c, shape, slide_h, fonts)
        c.showPage()

    if len(prs.slides) > 0:
        c.showOutline()
    c.save()
    os.replace(tmp_pdf, pdf_path)
    return len(prs.slides)


def _save_png_atomic(pil_img, dst_path: pathlib.Path) -> pathlib.Path:
    tmp = dst_path.with_name(f".{dst_path.name}.{os.getpid()}.tmp")
    pil_img.save(tmp, format="PNG", compress_level=1)
    os.replace(tmp, dst_path)
    return dst_path


def render_preview(pptx_path: pathlib.Path, out_dir: pathlib.Path) -> list[pathlib.Path]:
    """Render a PPTX into a vector PDF (`deck.pdf`) and per-page HD PNGs under `out_dir`."""
    pptx_path, out_dir = pathlib.Path(pptx_path), pathlib.Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = out_dir / "deck.pdf"
    _render_pptx_to_pdf(pptx_path, pdf_path)
    with pdfium.PdfDocument(str(pdf_path)) as pdf:
        pil_pages = [pdf[i].render(scale=2.0).to_pil() for i in range(len(pdf))]
    targets = [out_dir / f"page-{i + 1:03d}.png" for i in range(len(pil_pages))]
    if pil_pages:
        with ThreadPoolExecutor(max_workers=min(len(pil_pages), max(1, os.cpu_count() or 2), 6)) as pool:
            list(pool.map(_save_png_atomic, pil_pages, targets))
    expected = {p.name for p in targets}
    for old in out_dir.glob("page-*.png"):
        if old.name not in expected:
            old.unlink(missing_ok=True)
    return targets

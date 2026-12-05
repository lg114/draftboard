"""Line-wrapping and height estimation backed by real font advance metrics."""

from __future__ import annotations

import os
import pathlib
import threading
from dataclasses import dataclass, field
from typing import Callable

from fontTools.ttLib import TTFont

HEIGHT_MARGIN = 0.08
NO_LINE_START = frozenset("。，、；：！？）］｝〉》」』】…～·‰℃,.;:!?)]}%")
NO_LINE_END = frozenset("（［｛〈《「『【([{")


def _is_ea(ch: str) -> bool:
    return ord(ch) >= 0x2E80


def _breakable(prev: str, cur: str) -> bool:
    return False if (prev in NO_LINE_END or cur in NO_LINE_START) else (prev in " \t-" or (_is_ea(prev) and _is_ea(cur)))


_FONT_LOCK = threading.Lock()
_FONT_DATA_CACHE: dict[tuple[str, int, int], tuple[int, dict[int, str], dict[str, tuple[int, int]], dict[int, int]]] = {}


def _load_font_entry(path: pathlib.Path):
    if not path.exists():
        raise FileNotFoundError(
            f"Font file not found: {path}. Configure a valid font path; measurement refuses to guess without the real font."
        )
    resolved = path.resolve()
    st = resolved.stat()
    key = (str(resolved), st.st_mtime_ns, st.st_size)
    with _FONT_LOCK:
        cached = _FONT_DATA_CACHE.get(key)
        if cached is not None:
            return cached
    font = TTFont(str(resolved), fontNumber=0, lazy=True)
    try:
        entry = (int(font["head"].unitsPerEm), dict(font.getBestCmap() or {}), dict(font["hmtx"].metrics), {})
    finally:
        font.close()
    with _FONT_LOCK:
        return _FONT_DATA_CACHE.setdefault(key, entry)


def _entry_units(entry, code: int) -> int:
    units_map = entry[3]
    units = units_map.get(code)
    if units is None:
        row = entry[2].get(entry[1].get(code, ".notdef")) or entry[2].get(".notdef")
        units = row[0] if row is not None else 0
        units_map[code] = units
    return units


class FontMetrics:
    """Per-character advance widths read from one font file."""

    def __init__(self, path: pathlib.Path | str) -> None:
        self._data = _load_font_entry(pathlib.Path(path))
        self._upem = self._data[0]

    def has_glyph(self, ch: str) -> bool:
        return ord(ch) in self._data[1]

    def advance_pt(self, ch: str, size_pt: float) -> float:
        return _entry_units(self._data, ord(ch)) * size_pt / self._upem


@dataclass
class FontPair:
    latin: FontMetrics
    ea: FontMetrics
    _width_tables: dict[tuple[int, int, float], dict[str, tuple[float, bool]]] = field(default_factory=dict, init=False, repr=False, compare=False)

    def advance_table(self, size_pt: float) -> dict[str, tuple[float, bool]]:
        key = (id(self.latin._data), id(self.ea._data), float(size_pt))
        table = self._width_tables.get(key)
        if table is None:
            if len(self._width_tables) >= 32:
                self._width_tables.clear()
            table = {}
            self._width_tables[key] = table
        return table


def _win_font_paths(names: tuple[str, ...], extra: tuple[str, ...]) -> list[pathlib.Path]:
    wf = pathlib.Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    return [wf / n for n in names] + [pathlib.Path(p) for p in extra]


def _default_latin_candidates() -> list[pathlib.Path]:
    return _win_font_paths(("calibri.ttf", "segoeui.ttf", "arial.ttf"), (
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ))


def _default_ea_candidates() -> list[pathlib.Path]:
    """TrueType CJK candidates shared with ReportLab PDF rendering (avoids CFF OTF)."""
    return _win_font_paths(("msyh.ttc", "simhei.ttf"), (
        "/System/Library/Fonts/PingFang.ttc", "/System/Library/Fonts/STHeiti Light.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansSC-Regular.ttf", "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ))


def default_bold_candidates() -> tuple[list[pathlib.Path], list[pathlib.Path]]:
    return (
        _win_font_paths(("calibrib.ttf", "segoeuib.ttf", "arialbd.ttf"), (
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        )),
        _win_font_paths(("msyhbd.ttc",), (
            "/usr/share/fonts/truetype/noto/NotoSansSC-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        )),
    )


def _first_existing_or_primary(candidates: list[pathlib.Path]) -> pathlib.Path:
    return next((p for p in candidates if p.is_file()), candidates[0])


def load_fonts(latin_path: str | pathlib.Path | None = None, ea_path: str | pathlib.Path | None = None) -> FontPair:
    """Resolve font files: explicit path > env override > platform TrueType default."""
    latin = latin_path if latin_path is not None else (os.environ.get("DRAFTBOARD_LATIN_FONT") or _first_existing_or_primary(_default_latin_candidates()))
    ea = ea_path if ea_path is not None else (os.environ.get("DRAFTBOARD_EA_FONT") or _first_existing_or_primary(_default_ea_candidates()))
    return FontPair(latin=FontMetrics(latin), ea=FontMetrics(ea))


@dataclass
class MeasureIssue:
    code: str
    message: str


@dataclass
class ParagraphMeasurement:
    lines: list[str]
    issues: list[MeasureIssue] = field(default_factory=list)
    line_count = property(lambda self: len(self.lines))


@dataclass
class BoxMeasurement:
    paragraphs: list[ParagraphMeasurement]
    required_height_pt: float
    fits: bool
    total_lines = property(lambda self: sum(p.line_count for p in self.paragraphs))
    issues = property(lambda self: [i for p in self.paragraphs for i in p.issues])


def wrap_line_linear(
    seg: str,
    avail_pt: float,
    width_of: Callable[[str], float],
    *,
    trim: bool = False,
    record_overlong: bool = True,
) -> tuple[list[str], list[MeasureIssue]]:
    """Linear-time word/CJK line wrapper with kinsoku punctuation rules."""
    if not seg:
        return [""], []
    issues, lines = [], []
    widths = [width_of(ch) for ch in seg]
    n, start, last_break, width, i = len(seg), 0, None, 0.0, 0
    while i < n:
        if i > start and _breakable(seg[i - 1], seg[i]):
            last_break = i
        cw = widths[i]
        if width + cw > avail_pt and i > start:
            if last_break is not None and last_break > start:
                end = last_break
            else:
                end = i
                if record_overlong:
                    issues.append(MeasureIssue("OVERLONG_WORD", f"Unbreakable text exceeds the line width ({avail_pt:.1f}pt): {seg[start:end][:40]!r}"))
            line_str = seg[start:end]
            lines.append(line_str.rstrip() if trim else line_str)
            if trim:
                while end < n and seg[end] in " \t":
                    end += 1
            start = end
            if i < start:
                i = start
            width = sum(widths[start:i]) if start < i else 0.0
            last_break = None
            continue
        width += cw
        i += 1
    tail = seg[start:].rstrip() if trim else seg[start:]
    if not trim or tail or not lines:
        lines.append(tail)
    return lines, issues


def _wrap_segment(seg: str, avail_pt: float, width_of) -> tuple[list[str], list[MeasureIssue]]:
    return wrap_line_linear(seg, avail_pt, width_of)


def measure_box(
    texts: list[str], *, fonts: FontPair, width_pt: float, height_pt: float, size_pt: float, line_pt: float,
    space_after_pt: float = 0, pad_x_pt: float = 8, pad_y_pt: float = 4, indent_pt: float = 0,
    margin: float = HEIGHT_MARGIN, wrap: bool = True,
) -> BoxMeasurement:
    """Estimate wrapping and required height for one text box."""
    avail, missing, table = width_pt - 2 * pad_x_pt - indent_pt, set(), fonts.advance_table(size_pt)
    l_data, e_data = fonts.latin._data, fonts.ea._data
    l_scale, e_scale = size_pt / l_data[0], size_pt / e_data[0]

    def width_of(ch: str) -> float:
        entry = table.get(ch)
        if entry is None:
            code, is_ea = ord(ch), ord(ch) >= 0x2E80
            p_d, p_s = (e_data, e_scale) if is_ea else (l_data, l_scale)
            f_d, f_s = (l_data, l_scale) if is_ea else (e_data, e_scale)
            hit = p_d if code in p_d[1] else (f_d if code in f_d[1] else None)
            entry = (_entry_units(hit or p_d, code) * (p_s if hit is p_d else (f_s if hit else p_s)), hit is None)
            table[ch] = entry
        if entry[1]:
            missing.add(ch)
        return entry[0]

    paragraphs: list[ParagraphMeasurement] = []
    for text in texts:
        lines, issues = [], []
        for seg in text.split("\n"):
            if wrap:
                sl, si = wrap_line_linear(seg, avail, width_of)
                lines.extend(sl)
                issues.extend(si)
            else:
                lines.append(seg)
                if seg and sum(width_of(ch) for ch in seg) > avail:
                    issues.append(MeasureIssue("OVERLONG_WORD", f"Unbreakable text exceeds the line width ({avail:.1f}pt): {seg[:40]!r}"))
        paragraphs.append(ParagraphMeasurement(lines=lines, issues=issues))

    if missing and paragraphs:
        paragraphs[0].issues.extend(MeasureIssue("MISSING_GLYPH", f"Character {ch!r} (U+{ord(ch):04X}) has no glyph in either font.") for ch in sorted(missing))
    required = sum(p.line_count for p in paragraphs) * line_pt + space_after_pt * len(paragraphs) + 2 * pad_y_pt
    return BoxMeasurement(paragraphs=paragraphs, required_height_pt=required, fits=required * (1 + margin) <= height_pt)

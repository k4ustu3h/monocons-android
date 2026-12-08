#!/usr/bin/env python3
import argparse
import json
import logging
import math
import re
import sys
import time
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, asdict
from enum import Enum, IntEnum
from pathlib import Path
from typing import Callable, List, Dict, Optional, Any, Type

try:
    from svgelements import (
        SVG,
        Path as SVGPath,
        SimpleLine,
        Polyline,
        Polygon,
        Rect,
        Circle,
        Ellipse,
    )
    HAS_SVGELEMENTS = True
except ImportError:
    HAS_SVGELEMENTS = False
    SVG = None
    SVGPath = None
    SimpleLine = None
    Polyline = None
    Polygon = None
    Rect = None
    Circle = None
    Ellipse = None

# --- Configuration ---
logging.basicConfig(format='%(levelname)s: %(message)s', level=logging.INFO)
logger = logging.getLogger(__name__)


class Status(Enum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    REVIEW = "REVIEW"
    EXEMPT = "EXEMPT"


class Speed(IntEnum):
    # Regex / String only
    FAST = 1
    # XML Tree
    MEDIUM = 2
    # svgelements / Geometry
    SLOW = 3


@dataclass(frozen=True)
class Outcome:
    id: str
    name: str
    output: str


@dataclass(frozen=True)
class RuleDefinition:
    id: str
    name: str
    description: str
    outcomes: Any  # Namespace class or Dict[str, Outcome]
    category: str = "Core"


@dataclass(frozen=True)
class Finding:
    outcome: Outcome
    metadata: Dict[str, Any] = field(default_factory=dict)
    status: Status = Status.FAIL


@dataclass
class CheckContext:
    filename: str
    raw_content: str
    xml_tree: Optional[ET.Element] = None
    svg_doc: Optional[Any] = None


RULES_REGISTRY: List[tuple[Callable, RuleDefinition]] = []


def register_rule(id: str, name: str, outcomes: Any, description: str = "", category: str = "Core"):
    """Decorator to register a rule with structured outcomes."""

    def decorator(func):
        rule_def = RuleDefinition(id, name, description, outcomes, category)
        RULES_REGISTRY.append((func, rule_def))
        return func

    return decorator


@dataclass(frozen=True)
class CheckResult:
    id: str
    name: str
    category: str
    status: Status
    outcome_id: Optional[str] = None
    outcome_name: Optional[str] = None
    message: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0


@dataclass
class FileReport:
    file_path: str
    results: List[CheckResult] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def has_failure(self):
        return any(r.status == Status.FAIL for r in self.results)


# --- Helper Functions ---
STYLE_PAIR_RE = re.compile(r'([\w-]+)\s*:\s*([^;]+)')


def parse_style_attribute(style_str: Optional[str]) -> Dict[str, str]:
    if not style_str:
        return {}
    return {k: v.strip() for k, v in STYLE_PAIR_RE.findall(style_str.lower())}

def _fmt_size(v: float):
    """Format a size value: integer if whole, one decimal otherwise."""
    r = round(v, 1)
    return int(r) if r.is_integer() else r

def _parse_px_number(value: Any, default: float = 0.0) -> float:
    """Parse a numeric SVG attribute, tolerating an optional 'px' unit."""
    if value is None:
        return default
    try:
        return float(str(value).replace('px', '').strip())
    except (TypeError, ValueError):
        return default


def _effective_stroke_width(el: Any) -> float:
    """Return stroke-width when an element actually draws a visible stroke."""
    values = getattr(el, 'values', {}) or {}
    stroke = values.get('stroke')
    if stroke is None or str(stroke).strip().lower() in ('none', 'transparent'):
        return 0.0
    return max(0.0, _parse_px_number(values.get('stroke-width')))


def _is_zero_opacity(values: dict) -> bool:
    for attr in ('opacity', 'fill-opacity'):
        val = values.get(attr)
        if val is not None and _parse_px_number(val, 1.0) <= 0.0:
            return True
    return False


def _has_visible_fill(el: Any, values: dict) -> bool:
    if _is_zero_opacity(values):
        return False
    fill = getattr(el, 'fill', None)
    if fill is None or getattr(fill, 'value', None) is None:
        return False
    if str(fill).lower() in ('none', 'transparent') or getattr(fill, 'alpha', 255) == 0:
        return False
    return True


def _has_visible_stroke(el: Any, values: dict) -> float:
    if _parse_px_number(values.get('opacity'), 1.0) <= 0.0:
        return 0.0
    if _parse_px_number(values.get('stroke-opacity'), 1.0) <= 0.0:
        return 0.0
    return _effective_stroke_width(el)


def _unit_vector(dx: float, dy: float) -> Optional[tuple[float, float]]:
    length = math.hypot(dx, dy)
    return (dx / length, dy / length) if length > 1e-9 else None


def _quad_roots_01(a: float, b: float, c: float) -> list[float]:
    roots: list[float] = []
    if abs(a) < 1e-12:
        if abs(b) > 1e-12:
            t = -c / b
            if 0.0 < t < 1.0:
                roots.append(t)
        return roots
    disc = b * b - 4.0 * a * c
    if disc < 0.0:
        return roots
    root_disc = math.sqrt(disc)
    for t in ((-b - root_disc) / (2.0 * a), (-b + root_disc) / (2.0 * a)):
        if 0.0 < t < 1.0:
            roots.append(t)
    return roots


def _bezier_extrema_ts(seg: Any, cls: str) -> list[float]:
    ts: list[float] = []
    if cls == 'CubicBezier':
        p0, p1, p2, p3 = seg.start, seg.control1, seg.control2, seg.end
        for coord in ('x', 'y'):
            v0, v1, v2, v3 = (
                getattr(p0, coord),
                getattr(p1, coord),
                getattr(p2, coord),
                getattr(p3, coord),
            )
            a = -v0 + 3.0 * v1 - 3.0 * v2 + v3
            b = 2.0 * (v0 - 2.0 * v1 + v2)
            c = v1 - v0
            ts.extend(_quad_roots_01(a, b, c))
    elif cls == 'QuadraticBezier':
        p0, p1, p2 = seg.start, seg.control, seg.end
        for coord in ('x', 'y'):
            v0, v1, v2 = getattr(p0, coord), getattr(p1, coord), getattr(p2, coord)
            denom = v0 - 2.0 * v1 + v2
            if abs(denom) > 1e-12:
                t = (v0 - v1) / denom
                if 0.0 < t < 1.0:
                    ts.append(t)
    return ts


def _seg_tangent(seg: Any, t: float) -> Optional[tuple[float, float]]:
    cls = seg.__class__.__name__
    if cls == 'Line':
        return _unit_vector(seg.end.x - seg.start.x, seg.end.y - seg.start.y)
    if cls == 'CubicBezier':
        p0, p1, p2, p3 = seg.start, seg.control1, seg.control2, seg.end
        mt = 1.0 - t
        dx = 3.0 * (
            mt * mt * (p1.x - p0.x)
            + 2.0 * mt * t * (p2.x - p1.x)
            + t * t * (p3.x - p2.x)
        )
        dy = 3.0 * (
            mt * mt * (p1.y - p0.y)
            + 2.0 * mt * t * (p2.y - p1.y)
            + t * t * (p3.y - p2.y)
        )
        vec = _unit_vector(dx, dy)
        if vec is not None:
            return vec
    elif cls == 'QuadraticBezier':
        p0, p1, p2 = seg.start, seg.control, seg.end
        mt = 1.0 - t
        dx = 2.0 * (mt * (p1.x - p0.x) + t * (p2.x - p1.x))
        dy = 2.0 * (mt * (p1.y - p0.y) + t * (p2.y - p1.y))
        vec = _unit_vector(dx, dy)
        if vec is not None:
            return vec

    eps = 1e-4
    t0, t1 = max(0.0, t - eps), min(1.0, t + eps)
    if t1 <= t0:
        return None
    try:
        q0, q1 = seg.point(t0), seg.point(t1)
        return _unit_vector(q1.x - q0.x, q1.y - q0.y)
    except Exception:
        return None


def _arc_extrema_ts(seg: Any, grid_n: int = 32) -> list[float]:
    ts: list[float] = []
    prev_t = 0.0
    prev_tan = _seg_tangent(seg, prev_t)
    for k in range(1, grid_n + 1):
        cur_t = k / grid_n
        cur_tan = _seg_tangent(seg, cur_t)
        if prev_tan is not None and cur_tan is not None:
            for axis in (0, 1):
                if prev_tan[axis] * cur_tan[axis] < 0.0:
                    lo, hi, lo_v = prev_t, cur_t, prev_tan[axis]
                    for _ in range(16):
                        mid = 0.5 * (lo + hi)
                        mid_tan = _seg_tangent(seg, mid)
                        if mid_tan is None:
                            break
                        if mid_tan[axis] == 0.0:
                            lo = hi = mid
                            break
                        if (lo_v > 0.0) == (mid_tan[axis] > 0.0):
                            lo, lo_v = mid, mid_tan[axis]
                        else:
                            hi = mid
                    ts.append(0.5 * (lo + hi))
        prev_t, prev_tan = cur_t, cur_tan
    return ts


def _stroke_cap_extent(
    tan: Optional[tuple[float, float]], half: float, cap: str
) -> tuple[float, float]:
    if tan is None:
        return (half, half) if cap != 'butt' else (0.0, 0.0)
    tx, ty = tan
    if cap == 'round':
        return (half, half)
    if cap == 'square':
        ext = half * (abs(tx) + abs(ty))
        return (ext, ext)
    return (half * abs(ty), half * abs(tx))


def _path_visual_bbox(
    el: Any,
    half: float,
    cap: str,
    fill_bbox: Optional[tuple[float, float, float, float]],
) -> Optional[tuple[float, float, float, float]]:
    if fill_bbox is not None:
        min_x, min_y, max_x, max_y = fill_bbox
    else:
        min_x = min_y = float('inf')
        max_x = max_y = float('-inf')

    def include(x: float, y: float, ex: float, ey: float) -> None:
        nonlocal min_x, min_y, max_x, max_y
        min_x = min(min_x, x - ex)
        min_y = min(min_y, y - ey)
        max_x = max(max_x, x + ex)
        max_y = max(max_y, y + ey)

    for segs, closed in _path_subpaths(el):
        draw_segs = [
            s for s in segs if s.__class__.__name__ not in ('Move', 'Close')
        ]
        for idx, seg in enumerate(draw_segs):
            cls = seg.__class__.__name__
            is_first = not closed and idx == 0
            is_last = not closed and idx == len(draw_segs) - 1
            if cls == 'Line':
                tan = _seg_tangent(seg, 0.0)
                ex0, ey0 = _stroke_cap_extent(tan, half, cap) if is_first else (half, half)
                ex1, ey1 = _stroke_cap_extent(tan, half, cap) if is_last else (half, half)
                include(float(seg.start.x), float(seg.start.y), ex0, ey0)
                include(float(seg.end.x), float(seg.end.y), ex1, ey1)
            elif not is_first and not is_last:
                sb = seg.bbox()
                if sb:
                    min_x = min(min_x, float(sb[0]) - half)
                    min_y = min(min_y, float(sb[1]) - half)
                    max_x = max(max_x, float(sb[2]) + half)
                    max_y = max(max_y, float(sb[3]) + half)
            else:
                ts = [k / 32.0 for k in range(1, 32)]
                if cls in ('CubicBezier', 'QuadraticBezier'):
                    ts.extend(_bezier_extrema_ts(seg, cls))
                elif cls == 'Arc':
                    ts.extend(_arc_extrema_ts(seg))
                ex0, ey0 = _stroke_cap_extent(_seg_tangent(seg, 0.0), half, cap) if is_first else (half, half)
                ex1, ey1 = _stroke_cap_extent(_seg_tangent(seg, 1.0), half, cap) if is_last else (half, half)
                include(float(seg.start.x), float(seg.start.y), ex0, ey0)
                include(float(seg.end.x), float(seg.end.y), ex1, ey1)
                for t in ts:
                    pt = seg.point(t)
                    tan = _seg_tangent(seg, t)
                    ex, ey = _stroke_cap_extent(tan, half, 'butt') if tan is not None else (half, half)
                    include(float(pt.x), float(pt.y), ex, ey)

    if min_x == float('inf'):
        return None
    return (min_x, min_y, max_x, max_y)


def _element_visual_bbox(el: Any) -> Optional[tuple[float, float, float, float]]:
    """Return element bbox accounting for visible fill and stroke-linecap geometry."""
    values = getattr(el, 'values', {}) or {}
    sw = _has_visible_stroke(el, values)
    has_fill = _has_visible_fill(el, values)
    if sw <= 0.0 and not has_fill:
        return None
    try:
        base_bbox = el.bbox()
    except (AttributeError, TypeError):
        return None
    if not base_bbox:
        return None

    b0, b1, b2, b3 = float(base_bbox[0]), float(base_bbox[1]), float(base_bbox[2]), float(base_bbox[3])
    if sw <= 0.0:
        return (b0, b1, b2, b3)

    half = sw / 2.0
    cap = str(values.get('stroke-linecap', 'butt') or 'butt').strip().lower()
    if cap == 'round' or isinstance(el, (Circle, Ellipse, Rect, Polygon)):
        return (b0 - half, b1 - half, b2 + half, b3 + half)

    fill_bbox = (b0, b1, b2, b3) if has_fill else None
    if isinstance(el, SimpleLine):
        ex, ey = _stroke_cap_extent(_unit_vector(el.x2 - el.x1, el.y2 - el.y1), half, cap)
        x1, y1, x2, y2 = float(el.x1), float(el.y1), float(el.x2), float(el.y2)
        min_x = min(x1, x2) - ex
        min_y = min(y1, y2) - ey
        max_x = max(x1, x2) + ex
        max_y = max(y1, y2) + ey
        if fill_bbox is not None:
            min_x, min_y = min(min_x, b0), min(min_y, b1)
            max_x, max_y = max(max_x, b2), max(max_y, b3)
        return (min_x, min_y, max_x, max_y)

    if isinstance(el, Polyline):
        pts = [(float(p.x), float(p.y)) for p in (getattr(el, 'points', []) or [])]
        if len(pts) < 2:
            return (b0 - half, b1 - half, b2 + half, b3 + half)
        min_x, min_y = (b0, b1) if has_fill else (float('inf'), float('inf'))
        max_x, max_y = (b2, b3) if has_fill else (float('-inf'), float('-inf'))
        for i, (px, py) in enumerate(pts):
            if i == 0:
                ex, ey = _stroke_cap_extent(_unit_vector(pts[1][0] - px, pts[1][1] - py), half, cap)
            elif i == len(pts) - 1:
                ex, ey = _stroke_cap_extent(_unit_vector(px - pts[-2][0], py - pts[-2][1]), half, cap)
            else:
                ex, ey = (half, half)
            min_x, min_y = min(min_x, px - ex), min(min_y, py - ey)
            max_x, max_y = max(max_x, px + ex), max(max_y, py + ey)
        return (min_x, min_y, max_x, max_y)

    if isinstance(el, SVGPath):
        return _path_visual_bbox(el, half, cap, fill_bbox)

    return (b0 - half, b1 - half, b2 + half, b3 + half)


def _visual_dimensions(svg) -> Optional[tuple[float, float, float, float]]:
    """Return (total_w, total_h, max_side, min_side) including visible stroke-width."""
    min_x = min_y = float('inf')
    max_x = max_y = float('-inf')

    for el in svg.elements():
        if isinstance(el, SVG):
            continue
        eb = _element_visual_bbox(el)
        if not eb:
            continue
        min_x = min(min_x, eb[0])
        min_y = min(min_y, eb[1])
        max_x = max(max_x, eb[2])
        max_y = max(max_y, eb[3])

    if min_x == float('inf'):
        return None

    total_w = max_x - min_x
    total_h = max_y - min_y
    return total_w, total_h, max(total_w, total_h), min(total_w, total_h)

def _path_subpaths(el) -> list[tuple[list, bool]]:
    """Split a svgelements Path into subpaths: (segments, is_closed)."""
    subpaths = []
    current = []
    for seg in el:
        name = seg.__class__.__name__
        if name == 'Move':
            if current:
                subpaths.append((current, False))
            current = [seg]
        elif name == 'Close':
            current.append(seg)
            subpaths.append((current, True))
            current = []
        else:
            current.append(seg)
    if current:
        subpaths.append((current, False))

    # Treat start ≈ end as closed even without an explicit Close.
    result = []
    for segs, closed in subpaths:
        if not closed and len(segs) > 1:
            start = segs[0].end
            end = segs[-1].end
            if start and end and abs(start.x - end.x) < 1 and abs(start.y - end.y) < 1:
                closed = True
        result.append((segs, closed))
    return result


# --- Rules Implementation ---

# --- Core Rules ---

class C01Outcomes:
    WRONG_SIZE = Outcome("WRONG_SIZE", "Wrong canvas size", "canvas: {width}×{height} px")
    MISSING = Outcome("MISSING", "No canvas", "no canvas")
    MALFORMED = Outcome("MALFORMED", "Malformed viewBox", "canvas: malformed viewBox '{vb}'")


@register_rule(
    id="C01",
    name="Canvas size",
    description="Ensures canvas is exactly 192x192.",
    outcomes=C01Outcomes
)
def rule_canvas_size(ctx: CheckContext, max_speed: Speed) -> List[Finding]:
    if max_speed < Speed.MEDIUM:
        return []
    if ctx.xml_tree is None:
        return [Finding(C01Outcomes.MISSING)]

    vb_str = ctx.xml_tree.get('viewBox', '')
    vb = vb_str.split()
    w = ctx.xml_tree.get('width', '').strip('px ')
    h = ctx.xml_tree.get('height', '').strip('px ')

    if vb == ['0', '0', '192', '192'] or (w == '192' and h == '192'):
        return []

    if not vb and not (w or h):
        return [Finding(C01Outcomes.MISSING)]

    if vb and len(vb) != 4:
        return [Finding(C01Outcomes.MALFORMED, {"vb": vb_str})]

    return [Finding(C01Outcomes.WRONG_SIZE, {"width": w or "?", "height": h or "?"})]


class C02Outcomes:
    WRONG_SIZE = Outcome("WRONG_SIZE", "Wrong icon size", "icon size: {width}×{height} px")


def _is_square_icon(
    svg,
    total_w: float,
    total_h: float,
    max_side: float,
) -> bool:
    """Return True if an icon is near-square (<= 3px diff) with >= 50% perimeter edge fill."""
    if abs(total_w - total_h) > 3:
        return False

    bbox = svg.bbox()
    if not bbox:
        return False

    bw = bbox[2] - bbox[0]
    bh = bbox[3] - bbox[1]

    content_area = int(round(max_side))
    perimeter = 4 * content_area
    if perimeter <= 0:
        return False

    sides_found: set[str] = set()
    total_fill = 0.0

    for el in svg.elements():
        if isinstance(el, Rect):
            b = el.bbox()
            if not b:
                continue
            sw = _effective_stroke_width(el)
            values = getattr(el, 'values', {}) or {}
            rx = _parse_px_number(values.get('rx'))
            ry = _parse_px_number(values.get('ry', rx))
            seg_w = max(0.0, (b[2] - b[0]) - 2 * rx)
            seg_h = max(0.0, (b[3] - b[1]) - 2 * ry)
            if abs(b[1] - bbox[1]) < 5 and 'top' not in sides_found:
                total_fill += (bw + sw) if seg_w >= 0.9 * bw else (seg_w + sw)
                sides_found.add('top')
            if abs(b[3] - bbox[3]) < 5 and 'bottom' not in sides_found:
                total_fill += (bw + sw) if seg_w >= 0.9 * bw else (seg_w + sw)
                sides_found.add('bottom')
            if abs(b[0] - bbox[0]) < 5 and 'left' not in sides_found:
                total_fill += (bh + sw) if seg_h >= 0.9 * bh else (seg_h + sw)
                sides_found.add('left')
            if abs(b[2] - bbox[2]) < 5 and 'right' not in sides_found:
                total_fill += (bh + sw) if seg_h >= 0.9 * bh else (seg_h + sw)
                sides_found.add('right')
            continue

        if not isinstance(el, SVGPath):
            continue

        sw = _effective_stroke_width(el)

        for seg in el:
            if seg.start is None or seg.end is None:
                continue

            x1, y1 = seg.start.x, seg.start.y
            x2, y2 = seg.end.x, seg.end.y
            seg_len = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5

            if abs(y1 - y2) < 2:
                if abs(y1 - bbox[1]) < 5 and 'top' not in sides_found:
                    total_fill += (bw + sw) if seg_len >= 0.9 * bw else (seg_len + sw)
                    sides_found.add('top')
                elif abs(y1 - bbox[3]) < 5 and 'bottom' not in sides_found:
                    total_fill += (bw + sw) if seg_len >= 0.9 * bw else (seg_len + sw)
                    sides_found.add('bottom')

            if abs(x1 - x2) < 2:
                if abs(x1 - bbox[0]) < 5 and 'left' not in sides_found:
                    total_fill += (bh + sw) if seg_len >= 0.9 * bh else (seg_len + sw)
                    sides_found.add('left')
                elif abs(x1 - bbox[2]) < 5 and 'right' not in sides_found:
                    total_fill += (bh + sw) if seg_len >= 0.9 * bh else (seg_len + sw)
                    sides_found.add('right')

    pct = total_fill / perimeter * 100
    return pct >= 50


@register_rule(
    id="C02",
    name="Icon size",
    description="Checks visual icon size including stroke-width (valid: 160px max side or 154×154 square).",
    outcomes=C02Outcomes
)
def rule_icon_size(ctx: CheckContext, max_speed: Speed) -> List[Finding]:
    if max_speed < Speed.SLOW or ctx.svg_doc is None:
        return []

    dims = _visual_dimensions(ctx.svg_doc)
    if dims is None:
        return []

    total_w, total_h, max_side, min_side = dims

    is_160 = abs(max_side - 160) < 0.1
    is_154 = abs(max_side - 154) < 0.1 and (
        abs(min_side - 154) < 0.1
        or _is_square_icon(ctx.svg_doc, total_w, total_h, max_side)
    )

    if is_160 or is_154:
        return []

    return [Finding(C02Outcomes.WRONG_SIZE, {
        "width": _fmt_size(max_side),
        "height": _fmt_size(min_side),
    })]


@register_rule(id="C03", name="Outside content", outcomes={},
               description="Checks for elements outside the content area.")
def rule_placeholder_outside_content(ctx: CheckContext, max_speed: Speed) -> List[Finding]:
    return []


class C04Outcomes:
    SQUARE_TOO_BIG = Outcome("SQUARE_TOO_BIG", "Square icon too large", "square icon size: {size}×{size} px")


@register_rule(
    id="C04",
    name="Square size",
    description="Square icons should be 154×154, not 160×160.",
    outcomes=C04Outcomes
)
def rule_square_size(ctx: CheckContext, max_speed: Speed) -> List[Finding]:
    if max_speed < Speed.SLOW or ctx.svg_doc is None:
        return []

    svg = ctx.svg_doc

    dims = _visual_dimensions(svg)
    if dims is None:
        return []

    total_w, total_h, max_side, _ = dims

    # Only check 160px icons; 154px square icons are already valid and other sizes fail C02.
    if abs(max_side - 160) >= 0.1:
        return []

    if _is_square_icon(svg, total_w, total_h, max_side):
        return [Finding(C04Outcomes.SQUARE_TOO_BIG, {"size": int(round(max_side))})]

    return []


class C05Outcomes:
    FORBIDDEN_EFFECT = Outcome("FORBIDDEN_EFFECT", "Forbidden effect", "{effect}: yes")


@register_rule(
    id="C05",
    name="Effects",
    description="Bans filter, shadow, and blur effects (transparency is allowed).",
    outcomes=C05Outcomes
)
def rule_effects(ctx: CheckContext, max_speed: Speed) -> List[Finding]:
    if max_speed < Speed.MEDIUM or ctx.xml_tree is None:
        return []

    effects = set()

    for el in ctx.xml_tree.iter():
        tag = el.tag.split('}')[-1]
        if tag == 'filter':
            effects.add('filter')
        elif tag.startswith('fe'):
            effects.add('shadow or effect')

        val = el.get('filter')
        if val and val.strip().lower() != 'none':
            normalized = val.strip().lower()
            effects.add("shadow or effect" if any(x in normalized for x in ["shadow", "blur"]) else "filter")

        style_val = el.get('style')
        if style_val:
            style_map = parse_style_attribute(style_val)
            filter_val = style_map.get('filter')
            if filter_val and filter_val.strip().lower() != 'none':
                normalized = filter_val.strip().lower()
                effects.add("shadow or effect" if any(x in normalized for x in ["shadow", "blur"]) else "filter")

    if "shadow or effect" in effects:
        return [Finding(C05Outcomes.FORBIDDEN_EFFECT, {"effect": "shadow or effect"})]
    if "filter" in effects:
        return [Finding(C05Outcomes.FORBIDDEN_EFFECT, {"effect": "filter"})]
    return []


class C07Outcomes:
    UNAUTHORIZED_FILL = Outcome(
        "UNAUTHORIZED_FILL",
        "Unauthorized fill",
        "<{tag}> has unauthorized fill '{fill}'. Monocons must be monochrome (black, none, or gradients)."
    )
    UNAUTHORIZED_STROKE = Outcome(
        "UNAUTHORIZED_STROKE",
        "Unauthorized stroke",
        "<{tag}> has unauthorized stroke '{stroke}'. Must be monochrome (black, none, or gradients)."
    )


@register_rule(
    id="C07",
    name="Monochrome colors",
    description="Enforces monochrome shapes (allows explicit black, implicit fill, none, transparent, or monochrome gradients).",
    outcomes=C07Outcomes
)
def rule_monochrome_colors(ctx: CheckContext, max_speed: Speed) -> List[Finding]:
    if max_speed < Speed.MEDIUM or ctx.xml_tree is None:
        return []

    # An omitted fill attribute effectively defaults to 'black'.
    # url(...) is permitted to reference monochrome <linearGradient>/<radialGradient>.
    allowed_colors = {'none', 'transparent', '#000000', '#000', 'black'}
    findings = []

    root = ctx.xml_tree.getroot() if hasattr(ctx.xml_tree, 'getroot') else ctx.xml_tree
    root_style = parse_style_attribute(root.get('style'))
    root_fill = (root_style.get('fill') or root.get('fill', 'black')).strip().lower()
    root_stroke = (root_style.get('stroke') or root.get('stroke', 'none')).strip().lower()

    stack = [(root, root_fill, root_stroke)]

    while stack:
        el, inherited_fill, inherited_stroke = stack.pop()
        tag = el.tag.split('}')[-1]

        local_style = parse_style_attribute(el.get('style'))
        local_fill = local_style.get('fill') or el.get('fill')
        current_fill = local_fill.strip().lower() if local_fill else inherited_fill

        local_stroke = local_style.get('stroke') or el.get('stroke')
        current_stroke = local_stroke.strip().lower() if local_stroke else inherited_stroke

        if tag in ['defs', 'style', 'clipPath', 'linearGradient', 'radialGradient', 'g', 'svg']:
            for child in el:
                stack.append((child, current_fill, current_stroke))
            continue

        if tag in ['path', 'circle', 'rect', 'ellipse', 'line', 'polygon', 'polyline']:
            if current_fill not in allowed_colors and not current_fill.startswith('url('):
                findings.append(Finding(C07Outcomes.UNAUTHORIZED_FILL, {"tag": tag, "fill": current_fill}))
            if current_stroke not in allowed_colors and not current_stroke.startswith('url('):
                findings.append(Finding(C07Outcomes.UNAUTHORIZED_STROKE, {"tag": tag, "stroke": (local_stroke or current_stroke).strip()}))

        for child in el:
            stack.append((child, current_fill, current_stroke))

    return findings


_SAMPLE_STEP = 3.0


def _sample_seg_points(seg: Any) -> list[tuple[float, float]]:
    # CubicBezier.length() is very slow in svgelements; the bbox is enough here.
    try:
        bbox = seg.bbox()
        span = math.hypot(bbox[2] - bbox[0], bbox[3] - bbox[1])
    except Exception:
        try:
            p0, p1 = seg.point(0), seg.point(1)
            span = math.hypot(p1.x - p0.x, p1.y - p0.y)
        except Exception:
            span = 0.0

    count = max(2, min(200, int(span / _SAMPLE_STEP) + 1))
    points = []
    for i in range(count + 1):
        try:
            p = seg.point(i / count)
        except Exception:
            return []
        points.append((float(p.x), float(p.y)))
    return points if len(points) >= 2 else []


def _collect_stroke_segments(
    el: Any, sw: float
) -> list[tuple[list[tuple[float, float]], float, bool]]:
    """Collect sampled stroke polylines (points, stroke_width, is_open) for one SVG element."""
    segments: list[tuple[list[tuple[float, float]], float, bool]] = []

    if isinstance(el, SVGPath):
        for sub_segs, closed in _path_subpaths(el):
            combined: list[tuple[float, float]] = []
            for seg in sub_segs:
                cls = seg.__class__.__name__
                if cls == 'Move':
                    continue
                if cls == 'Close':
                    if getattr(seg, 'start', None) and getattr(seg, 'end', None):
                        pts = [(float(seg.start.x), float(seg.start.y)),
                               (float(seg.end.x), float(seg.end.y))]
                        if not combined:
                            combined.extend(pts)
                        else:
                            combined.extend(pts[1:])
                    continue
                pts = _sample_seg_points(seg)
                if pts:
                    if not combined:
                        combined.extend(pts)
                    else:
                        combined.extend(pts[1:])
            if len(combined) >= 2:
                segments.append((combined, sw, not closed))
    elif isinstance(el, SimpleLine):
        pts = _sample_seg_points(el)
        if pts:
            segments.append((pts, sw, True))
    elif isinstance(el, Polyline):
        pts = [(float(p.x), float(p.y)) for p in (getattr(el, 'points', []) or [])]
        if len(pts) >= 2:
            segments.append((pts, sw, True))
    elif isinstance(el, (Circle, Ellipse, Rect, Polygon)):
        pts = _sample_seg_points(el)
        if pts:
            segments.append((pts, sw, False))

    return segments



class C11Outcomes:
    DISALLOWED_STYLE = Outcome(
        "DISALLOWED_STYLE",
        "Disallowed <style> tag",
        "<style> tags are not allowed. Use inline attributes instead."
    )


@register_rule(
    id="C11",
    name="Disallow style",
    outcomes=C11Outcomes,
    description="Disallows <style> tags (must use inline attributes)."
)
def rule_disallow_style(ctx: CheckContext, max_speed: Speed) -> List[Finding]:
    if max_speed < Speed.MEDIUM or ctx.xml_tree is None:
        return []

    for el in ctx.xml_tree.iter():
        tag = el.tag.split('}')[-1]
        if tag == 'style':
            return [Finding(C11Outcomes.DISALLOWED_STYLE)]

    return []


# --- Quality Rules ---

_RASTER_SCALE = 2
_RASTER_CANVAS = 192
_RASTER_W = _RASTER_CANVAS * _RASTER_SCALE
_RASTER_SAMPLE_STEP = 2.0
_RASTER_OFFSETS: Dict[int, list] = {}


def _is_rasterizable_shape(el: Any) -> bool:
    tag = el.__class__.__name__
    if tag in ('Rect', 'Circle', 'Ellipse', 'Polygon',
               'Line', 'SimpleLine', 'Polyline'):
        return True
    return isinstance(el, SVGPath)


def _raster_disk_offsets(radius: float) -> list:
    key = int(round(radius))
    if key not in _RASTER_OFFSETS:
        rr = key * key
        _RASTER_OFFSETS[key] = [
            (dx, dy)
            for dy in range(-key, key + 1)
            for dx in range(-key, key + 1)
            if dx * dx + dy * dy <= rr
        ]
    return _RASTER_OFFSETS[key]


def _rasterize_circle_or_ellipse(mask: bytearray, b: tuple, scale: int, width: int) -> None:
    cx = (b[0] + b[2]) / 2 * scale
    cy = (b[1] + b[3]) / 2 * scale
    rx = max(0.5, (b[2] - b[0]) / 2 * scale)
    ry = max(0.5, (b[3] - b[1]) / 2 * scale)
    x0, x1 = max(0, int(cx - rx)), min(width - 1, int(cx + rx))
    y0, y1 = max(0, int(cy - ry)), min(width - 1, int(cy + ry))
    for y in range(y0, y1 + 1):
        dy = (y + 0.5 - cy) / ry
        row = y * width
        for x in range(x0, x1 + 1):
            dx = (x + 0.5 - cx) / rx
            if dx * dx + dy * dy <= 1.0:
                mask[row + x] = 1


def _rasterize_rect(mask: bytearray, el: Any, b: tuple, values: dict, scale: int, width: int) -> None:
    rx_raw = getattr(el, 'rx', None) if getattr(el, 'rx', None) is not None else values.get('rx')
    ry_raw = getattr(el, 'ry', None) if getattr(el, 'ry', None) is not None else values.get('ry', rx_raw)
    rx = _parse_px_number(rx_raw) * scale
    ry = _parse_px_number(ry_raw, rx / scale) * scale
    if rx == 0.0 and ry > 0.0:
        rx = ry
    x0f, y0f, x1f, y1f = b[0] * scale, b[1] * scale, b[2] * scale, b[3] * scale
    for y in range(max(0, int(y0f)), min(width - 1, int(y1f)) + 1):
        yf = y + 0.5
        row = y * width
        for x in range(max(0, int(x0f)), min(width - 1, int(x1f)) + 1):
            xf = x + 0.5
            if not (x0f <= xf <= x1f and y0f <= yf <= y1f):
                continue
            if rx > 0 and ry > 0:
                cx = x0f + rx if xf < x0f + rx else (x1f - rx if xf > x1f - rx else None)
                cy = y0f + ry if yf < y0f + ry else (y1f - ry if yf > y1f - ry else None)
                if cx is not None and cy is not None:
                    if ((xf - cx) / rx) ** 2 + ((yf - cy) / ry) ** 2 > 1.0:
                        continue
            mask[row + x] = 1


def _subpath_polygon_points(segs: list, scale: int) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for seg in segs:
        cls = seg.__class__.__name__
        if cls in ('Move', 'Close'):
            continue
        if cls == 'Line':
            if not pts and getattr(seg, 'start', None) is not None:
                pts.append((float(seg.start.x) * scale, float(seg.start.y) * scale))
            if getattr(seg, 'end', None) is not None:
                pts.append((float(seg.end.x) * scale, float(seg.end.y) * scale))
            continue
        spts = _sample_seg_points(seg)
        if spts:
            if not pts:
                pts.append((spts[0][0] * scale, spts[0][1] * scale))
            for px, py in spts[1:]:
                pts.append((px * scale, py * scale))
    if len(pts) >= 3 and pts[0] != pts[-1]:
        pts.append(pts[0])
    return pts


def _scanline_fill_polygons(mask: bytearray, polys: list[list[tuple[float, float]]],
                           evenodd: bool, width: int) -> None:
    edges = []
    min_y, max_y = width, 0
    for pts in polys:
        for (px0, py0), (px1, py1) in zip(pts, pts[1:]):
            if py0 == py1:
                continue
            if py0 < py1:
                edges.append((px0, py0, px1, py1, 1))
                min_y = min(min_y, int(py0))
                max_y = max(max_y, int(py1) + 1)
            else:
                edges.append((px1, py1, px0, py0, -1))
                min_y = min(min_y, int(py1))
                max_y = max(max_y, int(py0) + 1)
    if not edges:
        return
    for y in range(max(0, min_y), min(width, max_y)):
        yf = y + 0.5
        hits = [
            (x0 + (yf - y0) * (x1 - x0) / (y1 - y0), d)
            for x0, y0, x1, y1, d in edges
            if y0 <= yf < y1
        ]
        if not hits:
            continue
        hits.sort(key=lambda h: h[0])
        wind = 0
        row = y * width
        for i in range(len(hits) - 1):
            wind += hits[i][1]
            inside = (wind % 2 != 0) if evenodd else (wind != 0)
            if inside:
                xs = max(0, int(math.ceil(hits[i][0] - 0.5)))
                xe = min(width, int(math.floor(hits[i + 1][0] - 0.5)) + 1)
                for x in range(xs, xe):
                    mask[row + x] = 1


def _rasterize_svg(svg) -> bytearray:
    """Rasterize stroked and filled geometry once with 2x supersampling."""
    cached = getattr(svg, '_monocons_raster_mask', None)
    if cached is not None:
        return cached

    mask = bytearray(_RASTER_W * _RASTER_W)
    for el in svg.elements():
        if isinstance(el, SVG):
            continue
        values = getattr(el, 'values', {}) or {}
        if _parse_px_number(values.get('opacity'), 1.0) <= 0.0:
            continue

        sw = _has_visible_stroke(el, values)
        if sw > 0:
            cap = str(values.get('stroke-linecap', 'butt') or 'butt').strip().lower()
            half = sw / 2.0
            offsets = _raster_disk_offsets(half * _RASTER_SCALE)
            for points, _seg_sw, is_open in _collect_stroke_segments(el, sw):
                clip_butt = is_open and cap == 'butt'
                start_plane = None
                end_plane = None
                total_len = 0.0
                if clip_butt:
                    seg_lens = [
                        math.hypot(q[0] - p[0], q[1] - p[1])
                        for p, q in zip(points, points[1:])
                    ]
                    total_len = sum(seg_lens)
                    st = _unit_vector(points[1][0] - points[0][0], points[1][1] - points[0][1])
                    et = _unit_vector(points[-1][0] - points[-2][0], points[-1][1] - points[-2][1])
                    if st is not None:
                        start_plane = (points[0][0], points[0][1], st[0], st[1])
                    if et is not None:
                        end_plane = (points[-1][0], points[-1][1], et[0], et[1])

                arc_pos = 0.0
                for p, q in zip(points, points[1:]):
                    ax, ay = p[0], p[1]
                    bx, by = q[0], q[1]
                    dist = math.hypot(bx - ax, by - ay)
                    n = max(1, math.ceil(dist / _RASTER_SAMPLE_STEP))
                    for k in range(n + 1):
                        t = k / n
                        fx = ax + (bx - ax) * t
                        fy = ay + (by - ay) * t
                        cur_arc = arc_pos + dist * t
                        use_start = start_plane is not None and cur_arc <= half + _RASTER_SAMPLE_STEP
                        use_end = end_plane is not None and (total_len - cur_arc) <= half + _RASTER_SAMPLE_STEP
                        x = int(round(fx * _RASTER_SCALE))
                        y = int(round(fy * _RASTER_SCALE))
                        for dx, dy in offsets:
                            px, py = x + dx, y + dy
                            if 0 <= px < _RASTER_W and 0 <= py < _RASTER_W:
                                if use_start:
                                    sx, sy, stx, sty = start_plane
                                    if (px / _RASTER_SCALE - sx) * stx + (py / _RASTER_SCALE - sy) * sty < 0.0:
                                        continue
                                if use_end:
                                    ex, ey, etx, ety = end_plane
                                    if (px / _RASTER_SCALE - ex) * etx + (py / _RASTER_SCALE - ey) * ety > 0.0:
                                        continue
                                mask[py * _RASTER_W + px] = 1
                    arc_pos += dist

        if not _is_rasterizable_shape(el) or not _has_visible_fill(el, values):
            continue

        if isinstance(el, (Circle, Ellipse)):
            b = el.bbox()
            if b:
                _rasterize_circle_or_ellipse(mask, b, _RASTER_SCALE, _RASTER_W)
        elif isinstance(el, Rect):
            b = el.bbox()
            if b:
                _rasterize_rect(mask, el, b, values, _RASTER_SCALE, _RASTER_W)
        else:
            polys: list[list[tuple[float, float]]] = []
            if isinstance(el, (Polygon, Polyline)):
                pts = [(float(p.x) * _RASTER_SCALE, float(p.y) * _RASTER_SCALE)
                       for p in (getattr(el, 'points', []) or [])]
                if len(pts) >= 3:
                    if pts[0] != pts[-1]:
                        pts.append(pts[0])
                    polys.append(pts)
            elif isinstance(el, SVGPath):
                for segs, _closed in _path_subpaths(el):
                    pts = _subpath_polygon_points(segs, _RASTER_SCALE)
                    if len(pts) >= 3:
                        polys.append(pts)
            if polys:
                use_evenodd = str(values.get('fill-rule', '')).strip().lower() == 'evenodd'
                _scanline_fill_polygons(mask, polys, use_evenodd, _RASTER_W)

    svg._monocons_raster_mask = mask
    return mask


# --- Q04: visual alignment (shape-aware) ---
_Q04_CENTER = 96.0
_Q04_PRIMITIVE_COVERAGE = 0.75  # share of the icon bbox a primitive must cover
_Q04_PRIMITIVE_TOL = 0.75       # px: max(|dx|, |dy|) of a dominant primitive
_Q04_EXCESS_TOL = 6.0           # px: offset beyond the shape's own asymmetry
_Q04_GROSS_TOL = 14.5           # px: absolute bbox offset that is always wrong
_Q04_SYMMETRY_NEAR = 0.3        # px: centroid~bbox; the mass justifies no shift
_Q04_DRIFT_MIN = 2.0            # px: allow subtle shifts up to 2 px
_Q04_DRIFT_MAX = 2.5            # px: larger drift is no longer a subtle case
_Q04_TRACK_TOL = 2.1            # px: ink center still follows its own bbox
_Q04_TRACK_OFFSET = 4.0         # px: bbox offset no longer excused when symmetric
_Q04_TRACK_ASPECT = 0.85        # near-square silhouette (no wide/tall excuse)
_Q04_FAR_OFFSET = 4.0           # px: bbox and ink both shifted the same way
_Q04_FAR_MASS = 12.0            # px: ink center far from the canvas center
_Q04_PINNED = 158.5             # px: axis nearly spans the canvas
_Q04_PRIMITIVES = tuple(t for t in (Circle, Ellipse, Rect) if t is not None)


@dataclass(frozen=True)
class _Q04Box:
    min_x: float
    min_y: float
    max_x: float
    max_y: float


def _q04_element_bbox(el) -> Optional[_Q04Box]:
    """Element visual bbox including fill and stroke-linecap geometry, in px."""
    bbox = _element_visual_bbox(el)
    return _Q04Box(*bbox) if bbox is not None else None


def _q04_overall_bbox(svg) -> Optional[_Q04Box]:
    boxes = [_q04_element_bbox(el) for el in svg.elements()
             if not isinstance(el, SVG)]
    boxes = [b for b in boxes if b is not None]
    if not boxes:
        return None
    return _Q04Box(min(b.min_x for b in boxes), min(b.min_y for b in boxes),
                   max(b.max_x for b in boxes), max(b.max_y for b in boxes))


def _q04_dominant_primitive_offset(
        svg, whole: Optional[_Q04Box] = None) -> Optional[tuple[float, float]]:
    """Center offset of the largest circle/ellipse/rect, in px.

    Only a primitive that forms the whole silhouette counts: every other
    element must lie inside it.  Such a symmetric shape has no optical reason
    to leave the geometric center (e.g. the oval in mercado_libre), while a
    circle with a tail or a stand legitimately sits off-center.
    """
    if not _Q04_PRIMITIVES:
        return None
    whole = whole or _q04_overall_bbox(svg)
    if whole is None:
        return None
    width = whole.max_x - whole.min_x
    height = whole.max_y - whole.min_y
    if width <= 0 or height <= 0:
        return None
    boxes = [(el, _q04_element_bbox(el)) for el in svg.elements()
             if not isinstance(el, SVG)]
    boxes = [(el, b) for el, b in boxes if b is not None]
    best: Optional[tuple[float, tuple[float, float]]] = None
    for el, box in boxes:
        if not isinstance(el, _Q04_PRIMITIVES):
            continue
        coverage = min((box.max_x - box.min_x) / width,
                       (box.max_y - box.min_y) / height)
        if coverage < _Q04_PRIMITIVE_COVERAGE:
            continue
        if any(o.min_x < box.min_x - 1 or o.max_x > box.max_x + 1 or
               o.min_y < box.min_y - 1 or o.max_y > box.max_y + 1
               for _, o in boxes):
            continue
        center = ((box.min_x + box.max_x) / 2 - _Q04_CENTER,
                  (box.min_y + box.max_y) / 2 - _Q04_CENTER)
        if best is None or coverage > best[0]:
            best = (coverage, center)
    return None if best is None else best[1]


def _q04_ink_center(mask: bytearray) -> Optional[tuple[float, float]]:
    sx = sy = count = 0
    for i, ink in enumerate(mask):
        if not ink:
            continue
        sx += i % _RASTER_W
        sy += i // _RASTER_W
        count += 1
    if not count:
        return None
    return (sx / count / _RASTER_SCALE, sy / count / _RASTER_SCALE)


def _q04_analyze(svg) -> Optional[tuple[int, float, float]]:
    """Return (stage, dx, dy); stage 1 = hard error, stage 2 = needs a check."""
    whole = _q04_overall_bbox(svg)
    if whole is None:
        return None
    box = ((whole.min_x + whole.max_x) / 2 - _Q04_CENTER,
           (whole.min_y + whole.max_y) / 2 - _Q04_CENTER)
    mass = _q04_ink_center(_rasterize_svg(svg))
    if mass is None:
        return None
    bx, by = box
    mx, my = mass[0] - _Q04_CENTER, mass[1] - _Q04_CENTER
    rel_x, rel_y = mx - bx, my - by
    offset = max(abs(bx), abs(by))
    asymmetry = math.hypot(rel_x, rel_y)
    width = whole.max_x - whole.min_x
    height = whole.max_y - whole.min_y
    aspect = min(width, height) / max(width, height) if max(width, height) else 0.0

    prim_off = _q04_dominant_primitive_offset(svg, whole)
    if (prim_off is not None and
            max(abs(prim_off[0]), abs(prim_off[1])) > _Q04_PRIMITIVE_TOL):
        return 1, prim_off[0], prim_off[1]

    # Allow offset only as far as the shape's own asymmetry explains; hard-flag
    # gross absolute offsets.
    dx_excess = abs(bx) - abs(rel_x)
    dy_excess = abs(by) - abs(rel_y)
    if offset > _Q04_GROSS_TOL or max(dx_excess, dy_excess) > _Q04_EXCESS_TOL:
        return 1, bx, by

    # A near-square bbox whose ink stays centered inside it has no optical
    # reason to be shifted: the whole silhouette is simply off the center.
    if (aspect >= _Q04_TRACK_ASPECT and offset >= _Q04_TRACK_OFFSET and
            max(abs(rel_x), abs(rel_y)) <= _Q04_TRACK_TOL):
        return 1, bx, by

    # Both the bbox and the ink are far from the center in the same direction:
    # that is too much shift to pass as an optical correction.
    if ((width < _Q04_PINNED and abs(bx) >= _Q04_FAR_OFFSET and
         abs(mx) >= _Q04_FAR_MASS) or
            (height < _Q04_PINNED and abs(by) >= _Q04_FAR_OFFSET and
             abs(my) >= _Q04_FAR_MASS)):
        return 1, bx, by

    if asymmetry <= _Q04_SYMMETRY_NEAR and _Q04_DRIFT_MIN < offset <= _Q04_DRIFT_MAX:
        return 2, bx, by
    return None


class Q04Outcomes:
    GEOMETRIC_OFF = Outcome("GEOMETRIC_OFF", "Icon off the geometric center",
                            "alignment: off")
    OPTICAL_OFF = Outcome("OPTICAL_OFF", "Alignment needs a check",
                          "alignment: needs check")


@register_rule(id="Q04", name="Visual alignment", outcomes=Q04Outcomes,
               description="Checks that the visual bounding box, and any dominant "
                           "symmetric shape, is centered; subtle drift is advisory.",
               category="Quality")
def rule_visual_alignment(ctx: CheckContext, max_speed: Speed) -> List[Finding]:
    if max_speed < Speed.SLOW or ctx.svg_doc is None:
        return []

    result = _q04_analyze(ctx.svg_doc)
    if result is None:
        return []

    stage, _dx, _dy = result
    if stage == 1:
        return [Finding(Q04Outcomes.GEOMETRIC_OFF, {}, Status.FAIL)]
    return [Finding(Q04Outcomes.OPTICAL_OFF, {}, Status.REVIEW)]


class O01Outcomes:
    TOO_LARGE = Outcome("TOO_LARGE", "SVG too large", "size: {size} KB")


@register_rule(id="O01", name="SVG size", outcomes=O01Outcomes,
               description="Flags SVGs larger than 10KB.", category="Optimization")
def rule_svg_size(ctx: CheckContext, max_speed: Speed) -> List[Finding]:
    size_kb = len(ctx.raw_content.encode('utf-8')) / 1024
    if size_kb > 10:
        return [Finding(O01Outcomes.TOO_LARGE, {"size": round(size_kb, 1)}, Status.FAIL)]
    return []


# --- Output System (Modular) ---

class OutputHandler(ABC):
    """Base class for modular output formats."""

    def __init__(self, dest: Any = sys.stdout, verbose: bool = False):
        self.dest = dest
        self.verbose = verbose
        self.failed_count = 0

    @abstractmethod
    def start(self): pass

    @abstractmethod
    def process(self, report: FileReport): pass

    @abstractmethod
    def finish(self): pass


class ConsoleOutput(OutputHandler):
    COLORS = {
        Status.PASS: "\033[92m",  # Green
        Status.WARN: "\033[93m",  # Yellow
        Status.FAIL: "\033[91m",  # Red
        Status.REVIEW: "\033[95m",  # Magenta
        Status.EXEMPT: "\033[90m",  # Grey
    }
    RESET = "\033[0m"

    def start(self):
        pass

    def process(self, report: FileReport):
        if report.error:
            print(f"{self.COLORS[Status.FAIL]}ERR{self.RESET} {report.file_path}: {report.error}",
                  file=self.dest)
            self.failed_count += 1
            return

        actionable = [r for r in report.results if r.status not in (Status.PASS, Status.EXEMPT)]
        if any(r.status == Status.FAIL for r in report.results):
            self.failed_count += 1

        if not self.verbose and not actionable:
            return

        print(f"\n{report.file_path}", file=self.dest)
        for r in report.results:
            if not self.verbose and r.status == Status.PASS:
                continue
            color = self.COLORS.get(r.status, "")
            timing = f" ({r.duration_ms:.1f} ms)" if self.verbose else ""
            print(
                f"  [{color}{r.status.name:6}{self.RESET}] [{r.category}: {r.id}] {r.message}{timing}",
                file=self.dest)

    def finish(self):
        print(f"\nAnalysis complete. Failed files: {self.failed_count}", file=self.dest)


class JsonOutput(OutputHandler):
    def start(self):
        self.dest.write("[\n")
        self.first = True

    def process(self, report: FileReport):
        if any(r.status == Status.FAIL for r in report.results):
            self.failed_count += 1

        actionable = [r for r in report.results if r.status != Status.PASS]
        if not self.verbose and not actionable and not report.error:
            return

        if not self.first:
            self.dest.write(",\n")
        self.first = False

        data = asdict(report)
        for r in data['results']:
            r['status'] = r['status'].value

        if not self.verbose:
            data['results'] = [r for r in data['results'] if r['status'] != "PASS"]

        self.dest.write(json.dumps(data))

    def finish(self):
        self.dest.write("\n]\n")


class CompactOutput(OutputHandler):
    """
    Minimalist output:
    filename.svg: ID-01, ID-02
    """

    def start(self):
        pass

    def process(self, report: FileReport):
        failed_ids = [r.id for r in report.results if r.status == Status.FAIL]

        if report.error:
            self.dest.write(
                f"{Path(report.file_path).name}: CRITICAL_ERROR ({report.error})\n")
            self.failed_count += 1
        elif failed_ids:
            ids_str = ", ".join(sorted(set(failed_ids)))
            self.dest.write(f"{Path(report.file_path).name}: {ids_str}\n")
            self.failed_count += 1

    def finish(self):
        if self.failed_count > 0:
            print(
                f"\nFound {self.failed_count} files with failures.", file=sys.stderr)


OUTPUT_FACTORIES: Dict[str, Type[OutputHandler]] = {
    'text': ConsoleOutput,
    'json': JsonOutput,
    'compact': CompactOutput,
}


# --- Worker Logic ---


def analyze_file(filepath_str: str, max_speed: Speed,
                 exceptions: Dict[str, List[str]],
                 rule_ids: Optional[set] = None,
                 cpu_load: int = 100) -> FileReport:
    path = Path(filepath_str)
    report = FileReport(filepath_str)
    filename = path.name
    t_file_start = time.perf_counter()

    # 1. Load context
    try:
        raw = path.read_text(encoding='utf-8')
    except Exception as e:
        report.error = f"Read Error: {e}"
        return report

    ctx = CheckContext(filename=filename, raw_content=raw)

    # Lazy Load parsing based on max_speed
    if max_speed >= Speed.MEDIUM:
        try:
            ctx.xml_tree = ET.fromstring(raw)
        except ET.ParseError:
            pass  # Handled inside rules that require XML

    if max_speed >= Speed.SLOW and HAS_SVGELEMENTS and ctx.xml_tree is not None:
        try:
            from io import BytesIO
            ctx.svg_doc = SVG.parse(  # type: ignore
                BytesIO(raw.encode('utf-8')))  # type: ignore
        except Exception:
            pass

    # 2. Execute Rules sequentially
    for rule_func, rule_def in RULES_REGISTRY:
        if rule_ids is not None and rule_def.id not in rule_ids:
            continue
        t0 = time.perf_counter()

        try:
            findings = rule_func(ctx, max_speed)
        except Exception as e:
            findings = [Finding(Outcome("EXCEPTION", "Rule Exception", str(e)), status=Status.FAIL)]

        dt = (time.perf_counter() - t0) * 1000

        if not findings:
            report.results.append(CheckResult(
                id=rule_def.id,
                name=rule_def.name,
                category=rule_def.category,
                status=Status.PASS,
                duration_ms=dt
            ))
            continue

        for f in findings:
            status = f.status
            msg = f.outcome.output.format(**f.metadata)

            if status not in (Status.PASS, Status.WARN):
                if filename in exceptions.get(rule_def.id, []):
                    status = Status.EXEMPT
                    msg = f"[EXEMPTED] {msg}"

            report.results.append(CheckResult(
                id=rule_def.id,
                name=rule_def.name,
                category=rule_def.category,
                status=status,
                outcome_id=f.outcome.id,
                outcome_name=f.outcome.name,
                message=msg,
                metadata=f.metadata,
                duration_ms=dt
            ))

    if cpu_load < 100:
        cpu_load = max(1, min(100, int(cpu_load)))
        busy = time.perf_counter() - t_file_start
        pause = busy * (100 - cpu_load) / cpu_load
        if pause > 0:
            time.sleep(pause)

    return report


# --- Main ---


def _parse_rule_list(values: Optional[List[str]]) -> List[str]:
    """Flatten repeated or comma-separated rule arguments."""
    rules: List[str] = []
    for value in values or []:
        for part in value.split(","):
            rule = part.strip().upper()
            if rule and rule not in rules:
                rules.append(rule)
    return rules


def _display_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(path)


def _load_report(report_path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"Report not found: {report_path}", file=sys.stderr)
        raise SystemExit(2)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Cannot read report {report_path}: {exc}", file=sys.stderr)
        raise SystemExit(2)
    if not isinstance(data, dict):
        print(f"Invalid report: {report_path}", file=sys.stderr)
        raise SystemExit(2)
    if not isinstance(data.get("icons", []), list):
        print(f"Invalid report, 'icons' is not a list: {report_path}",
              file=sys.stderr)
        raise SystemExit(2)
    return data


def _svg_index(svgs_dir: Path) -> Dict[str, Path]:
    index: Dict[str, Path] = {}
    for path in svgs_dir.rglob("*.svg"):
        index.setdefault(path.name, path)
    return index


def _report_targets(data: Dict[str, Any], svgs_dir: Path,
                    rules: List[str]) -> tuple[List[str], List[str], int]:
    """Select SVGs listed in a low-quality report for the given rules."""
    by_name = _svg_index(svgs_dir)

    selected: List[str] = []
    missing: List[str] = []
    seen: set[str] = set()
    for icon in data.get("icons", []):
        if not isinstance(icon, dict):
            continue
        problems = icon.get("problems")
        if not isinstance(problems, list):
            continue
        if not any(rule in problems for rule in rules):
            continue
        name = icon.get("file")
        if not isinstance(name, str) or name in seen:
            continue
        seen.add(name)
        path = by_name.get(name)
        if path is None:
            missing.append(name)
            continue
        selected.append(_display_path(path))
    return selected, missing, len(seen)


_REPORT_PREFIX_ORDER = {"C": 0, "Q": 1, "O": 2, "ERROR": 3}


def _report_rule_key(rule_id: str) -> tuple:
    match = re.fullmatch(r"([A-Z]+)(\d+)", rule_id)
    if not match:
        return (99, 0, rule_id)
    prefix, number = match.groups()
    return (_REPORT_PREFIX_ORDER.get(prefix, 50), int(number), prefix)


def _outcome_patterns(rule_def: RuleDefinition) -> List[re.Pattern]:
    outcomes = rule_def.outcomes
    values = (outcomes.values() if isinstance(outcomes, dict)
              else vars(outcomes).values())
    patterns = []
    for outcome in values:
        if not isinstance(outcome, Outcome):
            continue
        pieces = re.split(r"\{[^}]*\}", outcome.output)
        regex = ".*?".join(re.escape(piece) for piece in pieces)
        patterns.append(re.compile("^" + regex + r"(?: \(review\))?$"))
    return patterns


def _rule_reported(result: CheckResult) -> bool:
    if not result.message:
        return False
    if result.id in {"Q02", "Q04"}:
        return result.status in (Status.FAIL, Status.REVIEW)
    return result.status == Status.FAIL


def _result_feedback(result: CheckResult) -> str:
    message = result.message or ""
    if result.status == Status.REVIEW and result.id != "Q04":
        return f"{message} (review)"
    return message


def _rule_feedback(results: List[CheckResult]) -> List[str]:
    """Build feedback lines the same way low_quality_icons.py does."""
    items = []
    seen = set()
    for result in results:
        feedback = _result_feedback(result)
        advisory = result.status == Status.REVIEW
        key = (feedback, result.category, advisory)
        if key in seen:
            continue
        seen.add(key)
        items.append((advisory, feedback))
    items.sort(key=lambda item: item[0])
    return [feedback for _advisory, feedback in items]


def _feedback_owners(line: str, problems: List[str],
                     patterns_by_rule: Dict[str, List[re.Pattern]]) -> set:
    return {
        rule for rule in problems
        if any(pattern.match(line)
               for pattern in patterns_by_rule.get(rule, []))
    }


def _problem_names(problems: List[str], feedback: List[str],
                   rule_names: Dict[str, str]) -> List[str]:
    unique: List[str] = []
    for rule in problems:
        name = rule_names.get(rule, rule)
        if name not in unique:
            unique.append(name)
    return unique


def _observed_rule_names(icons: List[Any]) -> Dict[str, str]:
    names: Dict[str, str] = {}
    for icon in icons:
        if not isinstance(icon, dict):
            continue
        problems = icon.get("problems")
        problem_names = icon.get("problem_names")
        if (isinstance(problems, list) and isinstance(problem_names, list)
                and len(problems) == len(problem_names)):
            for rule, name in zip(problems, problem_names):
                if isinstance(rule, str) and isinstance(name, str):
                    names.setdefault(rule, name)
    return names


def _update_report(data: Dict[str, Any], reports: List[FileReport],
                   rules: List[str], *, all_scope: bool,
                   rule_names: Dict[str, str],
                   patterns_by_rule: Dict[str, List[re.Pattern]],
                   total_icons: Optional[int] = None) -> Dict[str, int]:
    """Apply rule results to a low-quality report in place."""
    by_file: Dict[str, Dict[str, Any]] = {}
    for icon in data.get("icons", []):
        if isinstance(icon, dict) and isinstance(icon.get("file"), str):
            by_file[icon["file"]] = icon
    old_names = set(by_file)

    stats = {"flagged": 0, "clean": 0, "errors": 0,
             "updated": 0, "removed": 0, "added": 0}

    for report in reports:
        if report.error:
            stats["errors"] += 1
            continue

        name = Path(report.file_path).name
        entry = by_file.get(name)
        hits = {
            rule: [result for result in report.results
                   if result.id == rule and _rule_reported(result)]
            for rule in rules
        }
        if any(hits.values()):
            stats["flagged"] += 1
        else:
            stats["clean"] += 1

        if entry is None and not all_scope:
            continue

        if entry is None:
            problems: List[str] = []
            feedback: List[str] = []
        else:
            problems = [p for p in entry.get("problems", []) if isinstance(p, str)]
            feedback = [f for f in entry.get("feedback", []) if isinstance(f, str)]

        old_problems = list(problems)
        changed = False

        for rule in rules:
            present = rule in problems
            current = _rule_feedback(hits[rule])
            if hits[rule]:
                if not present:
                    problems.append(rule)
                    feedback.extend(current)
                    changed = True
                else:
                    owned = [
                        line for line in feedback
                        if _feedback_owners(line, old_problems,
                                            patterns_by_rule) == {rule}
                    ]
                    if sorted(owned) != sorted(current):
                        feedback = [line for line in feedback
                                    if line not in owned]
                        feedback.extend(current)
                        changed = True
            elif present:
                problems.remove(rule)
                feedback = [
                    line for line in feedback
                    if _feedback_owners(line, old_problems,
                                        patterns_by_rule) != {rule}
                ]
                changed = True

        if entry is not None and not changed:
            continue

        if not problems:
            if entry is not None:
                del by_file[name]
                stats["removed"] += 1
            continue

        if entry is None:
            entry = {"file": name}
            stats["added"] += 1
        else:
            stats["updated"] += 1

        problems = sorted(problems, key=_report_rule_key)
        entry["problems"] = problems
        entry["group"] = "".join(problems)
        entry["feedback"] = feedback
        entry["problem_names"] = _problem_names(problems, feedback, rule_names)
        by_file[name] = entry

    data["icons"] = sorted(by_file.values(), key=lambda icon: icon["file"])

    summary = data.setdefault("summary", {})
    if isinstance(summary, dict):
        groups: Dict[str, int] = {}
        for icon in data["icons"]:
            group = icon.get("group", "")
            groups[group] = groups.get(group, 0) + 1
        summary["problem_icons"] = len(data["icons"])
        if groups:
            summary["groups"] = dict(sorted(groups.items()))
        else:
            summary.pop("groups", None)
        if total_icons is not None:
            summary["total_icons"] = total_icons

    recheck = data.setdefault("recheck", {})
    if not isinstance(recheck, dict):
        recheck = {}
        data["recheck"] = recheck
    remaining = recheck.get("remaining", [])
    if not isinstance(remaining, list):
        remaining = []
    remaining = [name for name in remaining
                 if isinstance(name, str) and name in by_file]
    remaining.extend(sorted(set(by_file) - old_names))
    recheck["remaining"] = sorted(set(remaining))

    data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return stats


def _write_report(report_path: Path, data: Dict[str, Any]) -> None:
    tmp_path = report_path.with_name(report_path.name + ".tmp")
    tmp_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8")
    tmp_path.replace(report_path)


def main():
    parser = argparse.ArgumentParser(
        description="SVG Linter & Optimizer",
        epilog=(
            "Examples:\n"
            "  python3 lint_icons.py svgs/\n"
            "  python3 lint_icons.py --recheck C02\n"
            "  python3 lint_icons.py --recheck C02 --all\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("inputs", nargs="*",
                        help="One or more SVG files and/or directories")
    parser.add_argument("--verbose", action="store_true",
                        help="Show all checks, including PASS")
    parser.add_argument("--format", choices=OUTPUT_FACTORIES.keys(),
                        default="text", help="Output format")
    parser.add_argument(
        "--output-file", help="Write output to file instead of stdout")
    parser.add_argument(
        "--speed", choices=["fast", "medium", "slow"], default="slow", help="Max check complexity")
    parser.add_argument("--workers", type=int, default=4,
                        help="Parallel processes")
    parser.add_argument("--cpu-load", type=int, default=100, metavar="PCT",
                        help="Target CPU load in percent (1-100). Adds a pause "
                             "after each check so busy/(busy+pause) ~= PCT. "
                             "Use with --workers 1 for predictable total load.")
    parser.add_argument("--exceptions", default="exceptions.json",
                        help="JSON file for allowlists")
    parser.add_argument(
        "--recheck", action="append", metavar="RULE",
        help="Recheck icons listed for this problem in low-quality-icons.json "
             "and update the report. Repeat or comma-separate for several "
             "rules.")
    parser.add_argument(
        "--all", action="store_true",
        help="With --recheck, scan every SVG instead of only the listed icons.")
    parser.add_argument(
        "--report",
        default=str(Path(__file__).resolve().parent / "low-quality-icons.json"),
        help="Report used by --recheck (default: low-quality-icons.json next "
             "to this script).")

    args = parser.parse_args()

    if args.recheck and args.inputs:
        parser.error("--recheck cannot be combined with positional inputs")
    if args.all and not args.recheck:
        parser.error("--all requires --recheck")
    if not args.inputs and not args.recheck:
        parser.error("the following arguments are required: inputs")
    if not (1 <= args.cpu_load <= 100):
        parser.error("--cpu-load must be between 1 and 100")

    known_rules = {rule_def.id for _func, rule_def in RULES_REGISTRY}
    recheck_rules = _parse_rule_list(args.recheck)
    unknown = sorted(set(recheck_rules) - known_rules)
    if unknown:
        parser.error(f"unknown rule(s): {', '.join(unknown)}")
    only_rules = set(recheck_rules) or None

    # Load Exceptions
    exceptions = {}
    exc_path = Path(args.exceptions)
    if exc_path.exists():
        try:
            exceptions = json.loads(exc_path.read_text())
            # Format: { "WGT-01": ["icon.svg", "icon2.svg"] }
        except Exception as e:
            print(f"Error loading exceptions: {e}")
            sys.exit(1)

    speed_map = {
        "fast": Speed.FAST,
        "medium": Speed.MEDIUM,
        "slow": Speed.SLOW
    }
    max_speed = Speed.SLOW if recheck_rules else speed_map[args.speed]

    files: List[str] = []
    seen: set[str] = set()
    for raw_input in args.inputs:
        input_path = Path(raw_input)
        if input_path.is_file():
            candidates = [input_path]
        elif input_path.is_dir():
            candidates = list(input_path.rglob("*.svg"))
        else:
            print(f"Input not found: {input_path}")
            sys.exit(2)

        for candidate in candidates:
            candidate_str = str(candidate)
            if candidate_str in seen:
                continue
            seen.add(candidate_str)
            files.append(candidate_str)

    if recheck_rules:
        report_data = _load_report(Path(args.report))
        svgs_dir = Path(__file__).resolve().parent / "svgs"
        if not svgs_dir.is_dir():
            print(f"SVG directory not found: {svgs_dir}", file=sys.stderr)
            sys.exit(2)

        listed_paths, missing, listed = _report_targets(
            report_data, svgs_dir, recheck_rules)
        print(
            f"Recheck {', '.join(recheck_rules)}: {listed} icon(s) listed, "
            f"{len(listed_paths)} found, {len(missing)} missing.",
            file=sys.stderr)
        if missing:
            preview = ", ".join(missing[:10])
            if len(missing) > 10:
                preview += ", ..."
            print(f"Missing from {svgs_dir}: {preview}", file=sys.stderr)

        files = listed_paths
        if args.all:
            all_paths = sorted(
                path for path in svgs_dir.rglob("*.svg") if path.is_file())
            names_seen: set[str] = set()
            duplicates: set[str] = set()
            for path in all_paths:
                if path.name in names_seen:
                    duplicates.add(path.name)
                names_seen.add(path.name)
            if duplicates:
                preview = ", ".join(sorted(duplicates)[:10])
                print(
                    f"Duplicate SVG filenames cannot be updated by basename: "
                    f"{preview}",
                    file=sys.stderr)
                sys.exit(2)
            files = [_display_path(path) for path in all_paths]

    if not files:
        print("No SVG files found.")
        sys.exit(0)

    out_stream = sys.stdout
    if args.output_file:
        out_stream = open(args.output_file, 'w', encoding='utf-8')
    handler = OUTPUT_FACTORIES[args.format](
        out_stream, verbose=args.verbose)

    handler.start()

    # imap_unordered is crucial for large file counts: it yields results as they finish.
    # We use a chunksize to reduce IPC overhead.
    workers = max(1, args.workers)

    chunk_size = max(1, len(files) // (workers * 4))
    cpu_load = max(1, min(100, int(args.cpu_load)))

    reports: List[FileReport] = []
    with ProcessPoolExecutor(max_workers=workers) as executor:
        # We use a partial or a list comprehension approach
        futures = executor.map(
            analyze_file,
            files, [max_speed] * len(files), [exceptions] * len(files),
            [only_rules] * len(files), [cpu_load] * len(files),
            chunksize=chunk_size
        )

        for report in futures:
            reports.append(report)
            handler.process(report)
            if recheck_rules and len(reports) % 1000 == 0:
                print(
                    f"Recheck progress: {len(reports)}/{len(files)}",
                    file=sys.stderr)

    handler.finish()

    if args.output_file:
        out_stream.close()

    if recheck_rules:
        rule_defs = {rule_def.id: rule_def for _func, rule_def in RULES_REGISTRY}
        rule_names = {
            rule_id: rule_def.name for rule_id, rule_def in rule_defs.items()
        }
        rule_names.update(_observed_rule_names(report_data.get("icons", [])))
        patterns_by_rule = {
            rule: _outcome_patterns(rule_defs[rule])
            for rule in recheck_rules
        }
        stats = _update_report(
            report_data,
            reports,
            recheck_rules,
            all_scope=args.all,
            rule_names=rule_names,
            patterns_by_rule=patterns_by_rule,
            total_icons=len(files) if args.all else None,
        )

        _write_report(Path(args.report), report_data)
        print(f"Report updated: {args.report}", file=sys.stderr)

        print(
            f"Recheck {', '.join(recheck_rules)}: {len(reports)} checked, "
            f"{stats['flagged']} still flagged, {stats['clean']} clean"
            + (f", {stats['errors']} error(s)" if stats["errors"] else "")
            + ".",
            file=sys.stderr,
        )
        print(
            f"Report changes: {stats['updated']} updated, "
            f"{stats['removed']} removed, {stats['added']} added.",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()

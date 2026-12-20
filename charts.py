"""Tiny dependency-free SVG chart helpers (bar, line, donut). Output is self-contained, prints cleanly and needs no JavaScript or CDN.
All text is escaped.

Layout rules (so charts never overlap, clip or truncate):
- sizes come from the CONTENT: label widths are estimated from their length, rows / slots grow to fit, and the SVG gets the width it needs;
- labels are wrapped onto several lines, never cut off with "..." or slicing;
- the SVG scales up to fill a wide panel and, when the panel is narrower than the content needs, scrolls sideways inside .chart-svg-scroll
  (min-width = natural width) instead of shrinking the text until it is unreadable;
- the donut legend is part of the drawing and grows with its entries."""
from html import escape
from markupsafe import Markup

PALETTE = ["#1f6feb", "#2da44e", "#f0883e", "#a371f7", "#d1242f", "#0ea5a5", "#bf8700", "#6e7781", "#e85aad", "#3fb950"]
CH = 6.4          # estimated average glyph width at 11px (px)


def _fmt(v):
    return f"{v:.1f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)


def _wrap(text, max_chars):
    words, lines, cur = str(text).split(), [], ""
    for w in words:
        t = f"{cur} {w}".strip()
        if not cur or len(t) <= max_chars:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines or [""]


def _tspans(x, lines, lh=12):
    return "".join(f'<tspan x="{x:.1f}" dy="{0 if i == 0 else lh}">{escape(l)}</tspan>' for i, l in enumerate(lines))


def _wrap_svg(parts, width, height, title, cls="chart"):
    svg = (f'<svg viewBox="0 0 {width:.0f} {height:.0f}" width="100%" role="img" aria-label="{escape(title)}" class="{cls}" '
           f'style="min-width:{width:.0f}px;max-height:none">' + "".join(parts) + "</svg>")
    return Markup(f'<div class="chart-svg-scroll">{svg}</div>')


def bar_chart(items, title, unit="", max_value=None, horizontal=None, color=None):
    """items: [(label, value)]. Horizontal bars when labels are long or numerous."""
    items = [(str(l), float(v or 0)) for l, v in items]
    if not items:
        return empty(title)
    horizontal = horizontal if horizontal is not None else (len(items) > 6 or max(len(l) for l, _ in items) > 10)
    top = max_value or max(max(v for _, v in items), 1)
    if horizontal:
        label_chars = 28
        wrapped = [_wrap(l, label_chars) for l, _ in items]
        left = int(min(max(len(x) for w in wrapped for x in w), label_chars) * CH) + 18
        width = max(560, left + 320)
        parts, y = [], 6
        for i, ((l, v), lines) in enumerate(zip(items, wrapped)):
            row_h = max(26, len(lines) * 12 + 10)
            w = (width - left - 80) * (v / top)
            fill = color or PALETTE[0]
            parts.append(f'<text x="{left-8}" y="{y+row_h/2-(len(lines)-1)*6+4:.1f}" text-anchor="end" font-size="11" class="chart-label">{_tspans(left-8, lines)}</text>')
            parts.append(f'<rect x="{left}" y="{y+4}" width="{max(w,1):.1f}" height="{row_h-8}" rx="3" fill="{fill}"><title>{escape(l)}: {_fmt(v)}{unit}</title></rect>')
            parts.append(f'<text x="{left+w+6:.1f}" y="{y+row_h/2+4:.1f}" font-size="11" font-weight="700">{_fmt(round(v,1))}{unit}</text>')
            y += row_h
        return _wrap_svg(parts, width, y + 6, title)
    n = len(items)
    wrapped = [_wrap(l, 12) for l, _ in items]
    longest = max(len(x) for w in wrapped for x in w)
    slot = max(54, longest * CH + 10, (len(_fmt(round(max(v for _, v in items), 1)) + unit) * 7 + 12))
    left, bottom = 40, max(wrapped, key=len).__len__() * 12 + 22
    width, height = max(560, left + n * slot + 10), 190 + bottom
    plot_h = height - bottom - 24
    bw = min(56, slot * 0.62)
    parts = []
    for g in range(5):
        gy = 20 + plot_h * g / 4
        parts.append(f'<line x1="{left}" x2="{width-6}" y1="{gy:.1f}" y2="{gy:.1f}" class="chart-grid" stroke="#e5e7eb"/>')
        parts.append(f'<text x="{left-5}" y="{gy+4:.1f}" text-anchor="end" font-size="10" class="chart-axis" fill="#666">{_fmt(round(top*(4-g)/4,1))}</text>')
    for i, ((l, v), lines) in enumerate(zip(items, wrapped)):
        cx = left + i * slot + slot / 2
        bh = plot_h * (v / top)
        y = 20 + plot_h - bh
        parts.append(f'<rect x="{cx-bw/2:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{max(bh,1):.1f}" rx="3" fill="{color or PALETTE[i % len(PALETTE)]}"><title>{escape(l)}: {_fmt(v)}{unit}</title></rect>')
        parts.append(f'<text x="{cx:.1f}" y="{y-4:.1f}" text-anchor="middle" font-size="10" font-weight="700">{_fmt(round(v,1))}{unit}</text>')
        parts.append(f'<text x="{cx:.1f}" y="{20+plot_h+16:.1f}" text-anchor="middle" font-size="10" class="chart-label">{_tspans(cx, lines)}</text>')
    return _wrap_svg(parts, width, height, title)


def line_chart(points, title, unit="", max_value=None):
    """points: [(label, value or None)] in order."""
    pts = [(str(l), None if v is None else float(v)) for l, v in points]
    vals = [v for _, v in pts if v is not None]
    if len(vals) < 1:
        return empty(title)
    n = len(pts)
    wrapped = [_wrap(l, 12) for l, _ in pts]
    longest = max(len(x) for w in wrapped for x in w)
    slot = max(52, longest * CH + 8)
    left, bottom = 40, max(wrapped, key=len).__len__() * 12 + 22
    width, height = max(560, left + n * slot + 14), 190 + bottom
    plot_h = height - bottom - 24
    top = max_value or max(max(vals) * 1.1, 1)
    xy = lambda i, v: (left + slot * i + slot / 2, 20 + plot_h * (1 - v / top))
    parts = []
    for g in range(5):
        gy = 20 + plot_h * g / 4
        parts.append(f'<line x1="{left}" x2="{width-6}" y1="{gy:.1f}" y2="{gy:.1f}" class="chart-grid" stroke="#e5e7eb"/>')
        parts.append(f'<text x="{left-5}" y="{gy+4:.1f}" text-anchor="end" font-size="10" class="chart-axis" fill="#666">{_fmt(round(top*(4-g)/4,1))}</text>')
    seg = []
    def flush():
        if len(seg) > 1:
            parts.append(f'<polyline points="{" ".join(seg)}" fill="none" stroke="{PALETTE[0]}" stroke-width="2.5" stroke-linejoin="round"/>')
        seg.clear()
    for i, (l, v) in enumerate(pts):
        if v is None:
            flush()
            continue
        seg.append("%.1f,%.1f" % xy(i, v))
    flush()
    for i, ((l, v), lines) in enumerate(zip(pts, wrapped)):
        x = left + slot * i + slot / 2
        if v is not None:
            _, y = xy(i, v)
            parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" fill="{PALETTE[0]}"><title>{escape(l)}: {_fmt(round(v,1))}{unit}</title></circle>')
            parts.append(f'<text x="{x:.1f}" y="{y-8:.1f}" text-anchor="middle" font-size="10" font-weight="700">{_fmt(round(v,1))}{unit}</text>')
        parts.append(f'<text x="{x:.1f}" y="{20+plot_h+16:.1f}" text-anchor="middle" font-size="10" class="chart-label">{_tspans(x, lines)}</text>')
    return _wrap_svg(parts, width, height, title)


def donut_chart(items, title, center_label=""):
    import math
    items = [(str(l), float(v or 0)) for l, v in items if (v or 0) > 0]
    total = sum(v for _, v in items)
    if not items or total <= 0:
        return empty(title)
    cx, cy, r, sw = 90, 90, 62, 26
    rows = []
    for i, (l, v) in enumerate(items):
        n = int(v) if v == int(v) else round(v, 1)
        rows.append(f"{l} — {_fmt(n)} ({v*100/total:.0f}%)")
    width = max(360, int(200 + max(len(t) for t in rows) * CH))
    height = max(180, 26 + len(items) * 20)
    parts = []
    if len(items) == 1:
        parts.append(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{PALETTE[0]}" stroke-width="{sw}"><title>{escape(items[0][0])}: {_fmt(items[0][1])}</title></circle>')
    else:
        circ = 2 * math.pi * r
        off = 0.0
        for i, (l, v) in enumerate(items):
            seg = circ * v / total
            parts.append(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{PALETTE[i % len(PALETTE)]}" stroke-width="{sw}" stroke-dasharray="{seg:.2f} {circ-seg:.2f}" stroke-dashoffset="{-off:.2f}" transform="rotate(-90 {cx} {cy})"><title>{escape(l)}: {_fmt(v)} ({v*100/total:.0f}%)</title></circle>')
            off += seg
    parts.append(f'<text x="{cx}" y="{cy-2}" text-anchor="middle" font-size="20" font-weight="700">{_fmt(int(total) if total == int(total) else round(total,1))}</text>')
    parts.append(f'<text x="{cx}" y="{cy+14}" text-anchor="middle" font-size="10" fill="#555" class="chart-axis">{escape(center_label)}</text>')
    for i, t in enumerate(rows):
        y = 24 + i * 20
        parts.append(f'<rect x="190" y="{y-10}" width="11" height="11" rx="2" fill="{PALETTE[i % len(PALETTE)]}"/>')
        parts.append(f'<text x="208" y="{y}" font-size="11">{escape(t)}</text>')
    return _wrap_svg(parts, width, height, title, cls="chart chart-donut")


def empty(title):
    return Markup(f'<p class="muted chart-empty">No data yet for “{escape(title)}”.</p>')

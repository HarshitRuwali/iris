"""Inline SVG charts, no scripts and no external files. Colours are CSS custom properties
(`--series-1` to `--series-4`) that the page defines for light and dark; a series name always
maps to the same slot, so a series keeps its colour in every chart. Every mark carries a
<title> for hover, and every chart comes with a legend and a table view.
"""

from html import escape

SERIES_SLOT = {
    "name": 1,
    "weak": 2,
    "other": 3,
    "local": 1,
    "fast": 2,
    "lookup": 3,
    "hermes": 4,
    "background": 1,
    "heard": 2,
    "clips": 1,
    "failures": 1,
    "p50": 1,
    "p95": 2,
    "count": 1,
}
WIDTH, HEIGHT = 640, 230
LEFT, RIGHT, TOP, BOTTOM = 46, 12, 12, 52


def slot(name):
    return SERIES_SLOT.get(name, 1)


def fmt(value, decimals=0):
    if value is None:
        return "-"
    return f"{value:.{decimals}f}" if decimals else f"{value:.0f}"


def nice_max(top):
    """A round axis maximum at or above `top` (at least 1)."""
    if top <= 1:
        return 1
    step = 10 ** (len(str(int(top))) - 1)
    for mult in (1, 2, 5, 10):
        if step * mult >= top:
            return step * mult
    return step * 10


def _axes(ymax, ylabel, xlabel, labels, plot_w, plot_h, slot_w):
    out = []
    for tick in (0, ymax / 2, ymax):
        y = TOP + plot_h - plot_h * tick / ymax
        out.append(
            f'<line class="grid" x1="{LEFT}" x2="{WIDTH - RIGHT}" y1="{y:.1f}" y2="{y:.1f}"/>'
        )
        out.append(
            f'<text class="tick" x="{LEFT - 6}" y="{y + 4:.1f}" text-anchor="end">{escape(fmt(tick, 1 if ymax < 5 and tick % 1 else 0))}</text>'
        )
    every = max(1, -(-len(labels) // 8))
    for i, lab in enumerate(labels):
        if i % every == 0:
            x = LEFT + slot_w * (i + 0.5)
            out.append(
                f'<text class="tick" x="{x:.1f}" y="{TOP + plot_h + 16}" text-anchor="middle">{escape(lab)}</text>'
            )
    out.append(
        f'<text class="axis" x="{LEFT + plot_w / 2:.0f}" y="{HEIGHT - 6}" text-anchor="middle">{escape(xlabel)}</text>'
    )
    out.append(
        f'<text class="axis" transform="translate(12 {TOP + plot_h / 2:.0f}) rotate(-90)" text-anchor="middle">{escape(ylabel)}</text>'
    )
    return "".join(out)


def _legend(names):
    if len(names) < 2:
        return ""
    items = "".join(f'<li><i class="sw s{slot(n)}"></i>{escape(n)}</li>' for n in names)
    return f'<ul class="legend">{items}</ul>'


def _table(labels, series):
    head = "".join(f"<th>{escape(n)}</th>" for n, _ in series)
    rows = "".join(
        f"<tr><th>{escape(lab)}</th>"
        + "".join(
            f"<td>{escape(fmt(v[i], 2 if isinstance(v[i], float) else 0))}</td>"
            for _, v in series
        )
        + "</tr>"
        for i, lab in enumerate(labels)
    )
    return f'<details><summary>Table</summary><div class="scroll"><table><thead><tr><th></th>{head}</tr></thead><tbody>{rows}</tbody></table></div></details>'


def _wrap(title, svg, legend, table):
    return f'<figure class="chart"><figcaption>{escape(title)}</figcaption>{svg}{legend}{table}</figure>'


def _empty(title, note="No data in this window"):
    svg = f'<svg viewBox="0 0 {WIDTH} 90" role="img" aria-label="{escape(title)}: {escape(note)}"><text class="axis" x="{WIDTH / 2}" y="48" text-anchor="middle">{escape(note)}</text></svg>'
    return _wrap(title, svg, "", "")


class Plot:
    """The geometry of a time chart and the marks drawn on it."""

    def __init__(self, titles, series, n, ymax):
        self.titles = titles
        self.series = series
        self.n = n
        self.ymax = ymax
        self.plot_w = WIDTH - LEFT - RIGHT
        self.plot_h = HEIGHT - TOP - BOTTOM
        self.slot_w = self.plot_w / n
        self.base = TOP + self.plot_h

    def hit(self, i):
        """The hover target of bucket i: a title with every series' value and a wide rect."""
        tip = f"{self.titles[i]}: " + ", ".join(
            f"{name} {fmt(v[i])}" for name, v in self.series
        )
        x0 = LEFT + self.slot_w * i
        return (
            f"<title>{escape(tip)}</title>"
            f'<rect class="hit" x="{x0:.1f}" y="{TOP}" width="{self.slot_w:.1f}" height="{self.plot_h}"/>'
        )

    def stack(self, i):
        """The stacked bar of bucket i, a 1.5 px gap between segments."""
        bar_w = max(2.0, self.slot_w * 0.66)
        x = LEFT + self.slot_w * i + (self.slot_w - bar_w) / 2
        y, out = self.base, []
        for name, v in self.series:
            h = self.plot_h * v[i] / self.ymax
            y -= h
            if v[i]:
                out.append(
                    f'<rect class="bar s{slot(name)}" x="{x:.1f}" y="{y:.1f}" '
                    f'width="{bar_w:.1f}" height="{max(h - 1.5, 0.5):.1f}" rx="2"/>'
                )
        return "".join(out)

    def lines(self):
        """One polyline per series, with a titled dot on every point."""
        out = []
        for name, v in self.series:
            xy = [
                (
                    LEFT + self.slot_w * (i + 0.5),
                    self.base - self.plot_h * v[i] / self.ymax,
                )
                for i in range(self.n)
            ]
            out.append(
                f'<polyline class="line s{slot(name)}" points="{" ".join(f"{x:.1f},{y:.1f}" for x, y in xy)}"/>'
            )
            for i, (x, y) in enumerate(xy):
                tip = f"{self.titles[i]}: {name} {fmt(v[i])}"
                out.append(
                    f'<circle class="dot s{slot(name)}" cx="{x:.1f}" cy="{y:.1f}" r="3.5"><title>{escape(tip)}</title></circle>'
                )
        return "".join(out)


def _top(series, n, stacked):
    pick = sum if stacked else max
    return max(pick(v[i] for _, v in series) for i in range(n))


def time_chart(title, labels, titles, series, ylabel, xlabel, kind="bar"):
    """Bars (stacked when several series) or lines over time. `series` is [(name, values)]."""
    if not series or not any(any(v) for _, v in series):
        return _empty(title)
    n, stacked = len(labels), kind == "bar"
    plot = Plot(titles, series, n, nice_max(_top(series, n, stacked)))
    parts = [
        _axes(plot.ymax, ylabel, xlabel, labels, plot.plot_w, plot.plot_h, plot.slot_w)
    ]
    for i in range(n):
        parts.append(f"<g>{plot.hit(i)}{plot.stack(i) if stacked else ''}</g>")
    if not stacked:
        parts.append(plot.lines())
    svg = f'<svg viewBox="0 0 {WIDTH} {HEIGHT}" role="img" aria-label="{escape(title)}">{"".join(parts)}</svg>'
    return _wrap(
        title, svg, _legend([name for name, _ in series]), _table(labels, series)
    )


def _hbar_row(r, row_h, lab, vals, names, geo):
    """One row of horizontal bars: label, one bar per series, a hover title."""
    left, plot_w, xmax, decimals, unit = geo
    y0 = TOP + row_h * r
    tip = f"{lab}: " + ", ".join(
        f"{n} {fmt(v, decimals)}{unit}" for n, v in zip(names, vals, strict=True)
    )
    parts = [
        f'<g><title>{escape(tip)}</title><rect class="hit" x="0" y="{y0}" width="{WIDTH}" height="{row_h}"/>',
        f'<text class="tick" x="{left - 8}" y="{y0 + row_h / 2 + 4:.1f}" text-anchor="end">{escape(lab[:14])}</text>',
    ]
    for k, (n, v) in enumerate(zip(names, vals, strict=True)):
        if v:
            parts.append(
                f'<rect class="bar s{slot(n)}" x="{left}" y="{y0 + 4 + 14 * k}" '
                f'width="{max(plot_w * v / xmax, 2):.1f}" height="11" rx="2"/>'
            )
    parts.append("</g>")
    return "".join(parts)


def bars_chart(title, rows, series_names, xlabel, decimals=0, unit=""):
    """Horizontal bars. `rows` is [(label, [value per series name])]; rows with no value are skipped."""
    rows = [(lab, vals) for lab, vals in rows if any(v for v in vals)]
    if not rows:
        return _empty(title)
    row_h = 14 * len(series_names) + 12
    height = TOP + row_h * len(rows) + 40
    left = 92
    plot_w = WIDTH - left - 16
    xmax = nice_max(max(v for _, vals in rows for v in vals if v is not None))
    parts = []
    for tick in (0, xmax / 2, xmax):
        x = left + plot_w * tick / xmax
        parts.append(
            f'<line class="grid" x1="{x:.1f}" x2="{x:.1f}" y1="{TOP}" y2="{height - 34}"/>'
        )
        parts.append(
            f'<text class="tick" x="{x:.1f}" y="{height - 20}" text-anchor="middle">{escape(fmt(tick, 1 if xmax < 5 else 0))}</text>'
        )
    parts.append(
        f'<text class="axis" x="{left + plot_w / 2:.0f}" y="{height - 4}" text-anchor="middle">{escape(xlabel)}</text>'
    )
    geo = (left, plot_w, xmax, decimals, unit)
    parts += [
        _hbar_row(r, row_h, lab, vals, series_names, geo)
        for r, (lab, vals) in enumerate(rows)
    ]
    svg = f'<svg viewBox="0 0 {WIDTH} {height}" role="img" aria-label="{escape(title)}">{"".join(parts)}</svg>'
    table = _table(
        [lab for lab, _ in rows],
        [(n, [vals[k] for _, vals in rows]) for k, n in enumerate(series_names)],
    )
    return _wrap(title, svg, _legend(list(series_names)), table)


CSS = """
.chart{margin:0 0 20px}.chart figcaption{font-weight:600;margin:0 0 6px}
.chart svg{width:100%;height:auto;display:block}
.chart .grid{stroke:var(--grid);stroke-width:1}.chart .tick{fill:var(--text-2);font-size:11px}
.chart .axis{fill:var(--text-2);font-size:11px}.chart .hit{fill:transparent}
.chart g:hover .hit{fill:var(--hover)}
.s1{--c:var(--series-1)}.s2{--c:var(--series-2)}.s3{--c:var(--series-3)}.s4{--c:var(--series-4)}
.chart .bar,.chart .dot{fill:var(--c);stroke:var(--surface);stroke-width:1}
.chart .line{fill:none;stroke:var(--c);stroke-width:2}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;list-style:none;padding:0;margin:6px 0 0;font-size:13px}
.sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;background:var(--c)}
.chart details{margin-top:6px;font-size:13px}.chart table{border-collapse:collapse;font-size:12px}
.chart td,.chart th{padding:2px 8px;text-align:right;border-bottom:1px solid var(--grid)}
.chart th:first-child{text-align:left}.scroll{overflow-x:auto}
"""

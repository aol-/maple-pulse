"""Shared Cairo + PangoCairo 14-day daily Maple Leaf price chart renderer."""

from __future__ import annotations

import functools
import math

from .models import DailyPricePoint

_PANGO_MODS = None


def _get_pango():
    global _PANGO_MODS
    if _PANGO_MODS is None:
        import gi

        gi.require_version("Pango", "1.0")
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import Pango, PangoCairo

        _PANGO_MODS = (Pango, PangoCairo)
    return _PANGO_MODS


@functools.lru_cache(maxsize=64)
def _font_desc(family: str, weight: str, px_int: int):
    Pango, _ = _get_pango()
    return Pango.FontDescription.from_string(f"{family} {weight} {px_int}px")


def _rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2.0, h / 2.0)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3.0 * math.pi / 2.0)
    cr.close_path()


def _measure_text(cr, text: str, px_size: float, weight: str = "Regular", family: str = "Sans") -> tuple[int, int]:
    _, PangoCairo = _get_pango()
    layout = PangoCairo.create_layout(cr)
    layout.set_font_description(_font_desc(family, weight, max(8, int(round(px_size)))))
    layout.set_text(text, -1)
    return layout.get_pixel_size()


def _draw_text(
    cr,
    text: str,
    x: float,
    y: float,
    px_size: float,
    rgba: tuple[float, float, float, float],
    weight: str = "Regular",
    family: str = "Sans",
    align: str = "left",
) -> tuple[int, int]:
    _, PangoCairo = _get_pango()
    layout = PangoCairo.create_layout(cr)
    layout.set_font_description(_font_desc(family, weight, max(8, int(round(px_size)))))
    layout.set_text(text, -1)
    tw, th = layout.get_pixel_size()
    if align == "right":
        draw_x = x - tw
    elif align == "center":
        draw_x = x - tw / 2.0
    else:
        draw_x = x
    cr.save()
    cr.set_source_rgba(*rgba)
    cr.move_to(draw_x, y)
    PangoCairo.show_layout(cr, layout)
    cr.restore()
    return tw, th


def draw_14d_price_chart(
    cr,
    x: float,
    y: float,
    w: float,
    h: float,
    points: list[DailyPricePoint],
    u: float = 1.0,
    title: str = "14-DAY MAPLE DAILY PRICE",
    compact: bool = False,
) -> None:
    """Render a crisp 14-day daily coin price chart showing daily up/down moves."""
    import cairo

    if not (math.isfinite(w) and math.isfinite(h) and math.isfinite(u)) or w <= 0 or h <= 0 or u <= 0:
        return

    cr.save()

    # Header row: title + 14-day net change badge
    _draw_text(
        cr,
        title,
        x,
        y + 1.0 * u,
        (8.6 if compact else 9.4) * u,
        (0.54, 0.70, 0.61, 0.96),
        weight="Bold",
    )

    valid_pts = [
        (idx, pt)
        for idx, pt in enumerate(points)
        if pt.price is not None and math.isfinite(pt.price) and pt.price > 0
    ]
    if len(valid_pts) < 2:
        _draw_text(
            cr,
            "Collecting 14-day daily Maple price history…",
            x + w / 2.0,
            y + h * 0.50,
            10.5 * u,
            (0.58, 0.70, 0.63, 0.85),
            align="center",
        )
        cr.restore()
        return

    first_p = valid_pts[0][1].price or 0.0
    last_p = valid_pts[-1][1].price or 0.0
    net_delta = round(last_p - first_p, 2)
    net_pct = round((net_delta / first_p) * 100.0, 2) if first_p > 0 else 0.0

    if net_delta < -0.005:
        badge_txt = f"14D: ▼ -${abs(net_delta):,.0f} (-{abs(net_pct):.2f}%)"
        b_bg = (0.02, 0.31, 0.23, 0.95)
        b_bd = (0.06, 0.73, 0.51, 1.0)
        b_fg = (0.43, 0.91, 0.72, 1.0)
    elif net_delta > 0.005:
        badge_txt = f"14D: ▲ +${abs(net_delta):,.0f} (+{abs(net_pct):.2f}%)"
        b_bg = (0.28, 0.15, 0.03, 0.95)
        b_bd = (0.96, 0.62, 0.04, 1.0)
        b_fg = (0.99, 0.83, 0.30, 1.0)
    else:
        badge_txt = "14D: ● $0 (0.00%)"
        b_bg = (0.14, 0.18, 0.22, 0.92)
        b_bd = (0.45, 0.50, 0.55, 0.9)
        b_fg = (0.86, 0.90, 0.92, 1.0)

    tw, th = _measure_text(cr, badge_txt, 9.2 * u, weight="Bold", family="Monospace")
    px_pad, py_pad = 7.0 * u, 2.0 * u
    bw, bh = tw + 2.0 * px_pad, th + 2.0 * py_pad
    _rounded_rect(cr, x + w - bw, y - 1.0 * u, bw, bh, 5.0 * u)
    cr.set_source_rgba(*b_bg)
    cr.fill_preserve()
    cr.set_source_rgba(*b_bd)
    cr.set_line_width(1.0 * u)
    cr.stroke()
    _draw_text(
        cr,
        badge_txt,
        x + w - bw + px_pad,
        y - 1.0 * u + py_pad,
        9.2 * u,
        b_fg,
        weight="Bold",
        family="Monospace",
    )

    # Plot rectangle
    axis_w = 50.0 * u
    plot_x = x + axis_w
    plot_y = y + 21.0 * u
    plot_w = max(40.0 * u, w - axis_w - 6.0 * u)
    legend_h = 15.0 * u
    xaxis_h = 15.0 * u
    plot_h = max(36.0 * u, h - (21.0 * u) - xaxis_h - legend_h)

    # Plot background panel
    _rounded_rect(cr, plot_x, plot_y, plot_w, plot_h, 7.0 * u)
    cr.set_source_rgba(0.05, 0.08, 0.07, 0.80)
    cr.fill_preserve()
    cr.set_source_rgba(0.13, 0.22, 0.17, 0.85)
    cr.set_line_width(1.0 * u)
    cr.stroke()

    # Compute Y-axis bounds tightly around Maple daily prices
    all_vals: list[float] = []
    for _, pt in valid_pts:
        if pt.price is not None:
            all_vals.append(pt.price)
        if pt.high_price is not None:
            all_vals.append(pt.high_price)
        if pt.low_price is not None:
            all_vals.append(pt.low_price)
    raw_min = min(all_vals)
    raw_max = max(all_vals)
    span = raw_max - raw_min
    pad_y_val = max(25.0, span * 0.22)
    y_min = math.floor((raw_min - pad_y_val) / 10.0) * 10.0
    y_max = math.ceil((raw_max + pad_y_val) / 10.0) * 10.0
    if y_max <= y_min:
        y_max = y_min + 40.0

    inner_pad_x = 10.0 * u
    inner_pad_y = 8.0 * u
    usable_w = max(10.0, plot_w - 2.0 * inner_pad_x)
    usable_h = max(10.0, plot_h - 2.0 * inner_pad_y)
    n_pts = len(points)

    def _x_at(i: int) -> float:
        if n_pts <= 1:
            return plot_x + plot_w / 2.0
        return plot_x + inner_pad_x + (i / (n_pts - 1)) * usable_w

    def _y_at(val: float) -> float:
        frac = (val - y_min) / (y_max - y_min)
        frac = max(0.0, min(1.0, frac))
        return plot_y + plot_h - inner_pad_y - frac * usable_h

    # Horizontal gridlines & Y-axis labels (Top, Mid, Bottom)
    y_mid = (y_min + y_max) / 2.0
    for val in (y_max, y_mid, y_min):
        gy = _y_at(val)
        cr.save()
        cr.set_source_rgba(0.20, 0.32, 0.26, 0.45)
        cr.set_line_width(0.9 * u)
        cr.set_dash([3.0 * u, 3.0 * u])
        cr.move_to(plot_x + 2.0 * u, gy)
        cr.line_to(plot_x + plot_w - 2.0 * u, gy)
        cr.stroke()
        cr.restore()

        _draw_text(
            cr,
            f"${val:,.0f}",
            plot_x - 5.0 * u,
            gy - 5.5 * u,
            8.6 * u,
            (0.56, 0.70, 0.62, 0.90),
            family="Monospace",
            align="right",
        )

    # Soft translucent area fill underneath the 14-day price path
    coords = [(_x_at(idx), _y_at(pt.price or 0.0), idx, pt) for idx, pt in valid_pts]
    if len(coords) >= 2:
        cr.save()
        cr.move_to(coords[0][0], plot_y + plot_h - 1.0 * u)
        for cx_p, cy_p, _, _ in coords:
            cr.line_to(cx_p, cy_p)
        cr.line_to(coords[-1][0], plot_y + plot_h - 1.0 * u)
        cr.close_path()
        area_grad = cairo.LinearGradient(0, plot_y, 0, plot_y + plot_h)
        if net_delta < -0.005:
            area_grad.add_color_stop_rgba(0.0, 0.06, 0.73, 0.51, 0.20)
            area_grad.add_color_stop_rgba(1.0, 0.06, 0.73, 0.51, 0.01)
        else:
            area_grad.add_color_stop_rgba(0.0, 0.98, 0.75, 0.14, 0.18)
            area_grad.add_color_stop_rgba(1.0, 0.98, 0.75, 0.14, 0.01)
        cr.set_source(area_grad)
        cr.fill()
        cr.restore()

    def _dir_color(direction: str) -> tuple[float, float, float, float]:
        if direction == "DOWN":
            return (0.13, 0.86, 0.59, 1.0)  # emerald (price dropped)
        if direction == "UP":
            return (0.98, 0.52, 0.30, 1.0)  # coral/amber (price rose)
        return (0.98, 0.76, 0.18, 1.0)  # bullion gold (steady)

    # Segments connecting consecutive days
    for k in range(1, len(coords)):
        x0, y0, _, _ = coords[k - 1]
        x1, y1, _, pt1 = coords[k]
        cr.save()
        if not pt1.observed:
            cr.set_dash([4.0 * u, 3.0 * u])
            cr.set_source_rgba(0.62, 0.72, 0.67, 0.45)
            cr.set_line_width(1.5 * u)
        else:
            cr.set_source_rgba(*_dir_color(pt1.direction))
            cr.set_line_width(2.2 * u)
        cr.move_to(x0, y0)
        cr.line_to(x1, y1)
        cr.stroke()
        cr.restore()

    # Intraday high-low wicks, daily markers & non-overlapping delta callout labels
    last_label_x = -9999.0
    alt_flip = False
    for k, (cx_p, cy_p, idx, pt) in enumerate(coords):
        is_last = k == len(coords) - 1

        # Intraday range wick (e.g., Dec 28 $3,719.99 -> $3,689.99)
        if pt.observed and pt.high_price is not None and pt.low_price is not None and pt.high_price > pt.low_price + 0.01:
            yh = _y_at(pt.high_price)
            yl = _y_at(pt.low_price)
            cr.save()
            cr.set_source_rgba(*_dir_color(pt.direction))
            cr.set_line_width(1.8 * u)
            cr.move_to(cx_p, yh)
            cr.line_to(cx_p, yl)
            cr.stroke()
            cr.restore()

        if not pt.observed:
            cr.arc(cx_p, cy_p, 2.0 * u, 0.0, 2.0 * math.pi)
            cr.set_source_rgba(0.62, 0.72, 0.67, 0.55)
            cr.fill()
            continue

        col = _dir_color(pt.direction)
        if is_last:
            cr.arc(cx_p, cy_p, 6.8 * u, 0.0, 2.0 * math.pi)
            cr.set_source_rgba(col[0], col[1], col[2], 0.28)
            cr.fill()

        cr.arc(cx_p, cy_p, 3.8 * u, 0.0, 2.0 * math.pi)
        cr.set_source_rgba(*col)
        cr.fill_preserve()
        cr.set_source_rgba(0.04, 0.07, 0.05, 1.0)
        cr.set_line_width(1.0 * u)
        cr.stroke()

        # Compact up/down dollar delta callout on price-change days
        if pt.delta_usd is not None and abs(pt.delta_usd) >= 1.0:
            sign = "-" if pt.delta_usd < 0 else "+"
            tag = f"{sign}${abs(pt.delta_usd):,.0f}"
            tw_t, th_t = _measure_text(cr, tag, 8.2 * u, weight="Bold", family="Monospace")

            # Default placement: put DOWN callouts cleanly below the downward-sloping
            # node (away from the incoming diagonal line from above-left), and UP
            # callouts cleanly above; flip if adjacent to previous callout or near edge.
            close_to_prev = (cx_p - last_label_x) < (tw_t + 12.0 * u)
            if close_to_prev:
                place_below = not alt_flip
            else:
                place_below = pt.delta_usd < 0

            if place_below and (cy_p + th_t + 8.0 * u > plot_y + plot_h):
                place_below = False
            elif (not place_below) and (cy_p - th_t - 8.0 * u < plot_y):
                place_below = True
            alt_flip = place_below

            lbl_y = (cy_p + 6.5 * u) if place_below else (cy_p - th_t - 6.5 * u)
            lbl_x = cx_p
            align = "center"
            if is_last or (cx_p + tw_t / 2.0 > plot_x + plot_w - 2.0 * u):
                lbl_x = min(cx_p + 2.0 * u, plot_x + plot_w - 3.0 * u)
                align = "right"
            elif cx_p - tw_t / 2.0 < plot_x + 2.0 * u:
                lbl_x = plot_x + 3.0 * u
                align = "left"

            # Subtle dark backdrop so tags never clash with gridlines or segments
            bg_x = lbl_x - tw_t if align == "right" else (lbl_x - tw_t / 2.0 if align == "center" else lbl_x)
            _rounded_rect(cr, bg_x - 2.5 * u, lbl_y - 1.0 * u, tw_t + 5.0 * u, th_t + 2.0 * u, 3.0 * u)
            cr.set_source_rgba(0.04, 0.07, 0.06, 0.82)
            cr.fill()

            _draw_text(cr, tag, lbl_x, lbl_y, 8.2 * u, col, weight="Bold", family="Monospace", align=align)
            last_label_x = cx_p

    # X-axis date ticks (evenly spaced across 14 days)
    tick_indices = sorted({0, n_pts // 4, n_pts // 2, (3 * n_pts) // 4, n_pts - 1})
    x_lbl_y = plot_y + plot_h + 2.5 * u
    for ti in tick_indices:
        if 0 <= ti < n_pts:
            tx = _x_at(ti)
            al = "left" if ti == 0 else ("right" if ti == n_pts - 1 else "center")
            _draw_text(
                cr,
                points[ti].label,
                tx,
                x_lbl_y,
                8.4 * u,
                (0.54, 0.68, 0.60, 0.88),
                family="Monospace",
                align=al,
            )

    # Compact color legend strip
    leg_y = x_lbl_y + 13.0 * u
    lx = plot_x
    for dot_col, label, is_dash in (
        ((0.13, 0.86, 0.59, 1.0), "Down" if compact else "Price Down", False),
        ((0.98, 0.52, 0.30, 1.0), "Up" if compact else "Price Up", False),
        ((0.98, 0.76, 0.18, 1.0), "Steady" if compact else "Steady Drop", False),
        ((0.62, 0.72, 0.67, 0.70), "OOS" if compact else "OOS Carry", True),
    ):
        if is_dash:
            cr.save()
            cr.set_source_rgba(*dot_col)
            cr.set_line_width(1.5 * u)
            cr.set_dash([3.0 * u, 2.0 * u])
            cr.move_to(lx, leg_y + 5.0 * u)
            cr.line_to(lx + 11.0 * u, leg_y + 5.0 * u)
            cr.stroke()
            cr.restore()
            text_x = lx + 14.0 * u
        else:
            cr.arc(lx + 3.0 * u, leg_y + 5.0 * u, 2.8 * u, 0.0, 2.0 * math.pi)
            cr.set_source_rgba(*dot_col)
            cr.fill()
            text_x = lx + 8.5 * u

        ltw, _ = _draw_text(
            cr,
            label,
            text_x,
            leg_y,
            8.2 * u,
            (0.54, 0.68, 0.60, 0.88),
        )
        lx = text_x + ltw + 12.0 * u

    cr.restore()

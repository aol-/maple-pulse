"""Windowless desktop-background HUD renderer for GNOME Wayland.

Composites a razor-sharp Cairo + PangoCairo bullion HUD directly onto the user's
GNOME desktop wallpaper (preserving exact native resolution and user wallpaper
changes) so no floating window, taskbar icon, or Alt+Tab entry exists.
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import functools
import io
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from .chart import draw_14d_price_chart
from .models import (
    MultiScanSnapshot,
    PulseConfig,
    ScanSnapshot,
    atomic_write_text,
    compute_spread,
    default_config_path,
    format_rewards_label,
)
from .monitor import ET_ZONE, MonitorState, MultiMonitorState, is_in_drip_watch

MANAGED_URI_MARKER = "maple-pulse/wallpaper-"
GNOME_BG_SCHEMA = "org.gnome.desktop.background"
_MAX_BASE_SURFACE_CACHE = 2
_BASE_SURFACE_CACHE: "OrderedDict[tuple[str, int, int, str], Any]" = OrderedDict()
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


def clear_wallpaper_cache() -> None:
    """Explicitly finish() and release all cached base Cairo surfaces."""
    while _BASE_SURFACE_CACHE:
        _, surf = _BASE_SURFACE_CACHE.popitem(last=False)
        try:
            surf.finish()
        except Exception:
            pass


def default_wallpaper_backup_path() -> Path:
    return default_config_path().parent / "original_wallpaper.json"


def default_wallpaper_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "maple-pulse"


def is_managed_wallpaper_uri(uri: str) -> bool:
    return MANAGED_URI_MARKER in (uri or "")


def sync_original_wallpaper_backup(
    get_current_uris: Callable[[], dict[str, str]],
    backup_path: Path | None = None,
) -> dict[str, str]:
    """Persist unmodified user wallpaper URIs, auto-tracking user changes."""
    path = backup_path or default_wallpaper_backup_path()
    stored: dict[str, str] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                stored = {str(k): str(v) for k, v in loaded.items() if isinstance(v, str)}
        except (OSError, ValueError):
            stored = {}

    current = get_current_uris()
    changed = False
    for key in ("picture_uri", "picture_uri_dark"):
        cur_val = current.get(key, "")
        if cur_val and not is_managed_wallpaper_uri(cur_val):
            if stored.get(key) != cur_val:
                stored[key] = cur_val
                changed = True
        elif key not in stored:
            stored[key] = ""
            changed = True

    if changed or not path.exists():
        atomic_write_text(path, json.dumps(stored, indent=2) + "\n")
    return stored


def _gnome_bg_settings():
    from gi.repository import Gio

    return Gio.Settings.new(GNOME_BG_SCHEMA)


def restore_original_wallpaper(backup_path: Path | None = None) -> bool:
    """Restore the user's saved original GNOME wallpaper URIs."""
    path = backup_path or default_wallpaper_backup_path()
    if not path.exists():
        return False
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(stored, dict):
            return False
    except (OSError, ValueError):
        return False

    settings = _gnome_bg_settings()
    restored = False
    for schema_key, dict_key in (("picture-uri", "picture_uri"), ("picture-uri-dark", "picture_uri_dark")):
        cur = settings.get_string(schema_key)
        orig = stored.get(dict_key, "")
        if is_managed_wallpaper_uri(cur) and orig and not is_managed_wallpaper_uri(orig):
            settings.set_string(schema_key, orig)
            restored = True
    return restored


def _parse_hex_rgb(hex_color: str) -> tuple[float, float, float]:
    raw = (hex_color or "#0b1014").strip().lstrip("#")
    if len(raw) == 6:
        try:
            r = int(raw[0:2], 16) / 255.0
            g = int(raw[2:4], 16) / 255.0
            b = int(raw[4:6], 16) / 255.0
            return r, g, b
        except ValueError:
            pass
    return (0.043, 0.063, 0.078)


def _uri_to_local_path(uri: str) -> Path | None:
    if not uri:
        return None
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        return Path(unquote(parsed.path))
    p = Path(uri)
    return p if p.exists() else None


def _get_cached_base_surface(uri: str, fallback_color: str = "#0b1014"):
    """Load and cache the unmodified base wallpaper surface keyed by (path, mtime_ns, size)."""
    import cairo

    src_path = _uri_to_local_path(uri)
    cache_key: tuple[str, int, int, str]
    if src_path is not None and src_path.is_file():
        try:
            st = src_path.stat()
            cache_key = (str(src_path), st.st_mtime_ns, st.st_size, "")
        except OSError:
            cache_key = ("", 0, 0, fallback_color)
    else:
        cache_key = ("", 0, 0, fallback_color)

    cached = _BASE_SURFACE_CACHE.get(cache_key)
    if cached is not None:
        _BASE_SURFACE_CACHE.move_to_end(cache_key)
        return cached

    loaded_surface = None
    if src_path is not None and src_path.is_file():
        if src_path.suffix.lower() == ".png":
            try:
                loaded_surface = cairo.ImageSurface.create_from_png(str(src_path))
            except Exception:
                loaded_surface = None
        if loaded_surface is None:
            try:
                import gi

                gi.require_version("GdkPixbuf", "2.0")
                from gi.repository import GdkPixbuf

                pb = GdkPixbuf.Pixbuf.new_from_file(str(src_path))
                ok, png_bytes = pb.save_to_bufferv("png", [], [])
                if ok and png_bytes:
                    with io.BytesIO(png_bytes) as png_stream:
                        loaded_surface = cairo.ImageSurface.create_from_png(png_stream)
            except Exception:
                loaded_surface = None

    if loaded_surface is not None:
        try:
            w, h = loaded_surface.get_width(), loaded_surface.get_height()
            base = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
            cr = cairo.Context(base)
            cr.set_source_surface(loaded_surface, 0, 0)
            cr.paint()
        finally:
            try:
                loaded_surface.finish()
            except Exception:
                pass
    else:
        # Fallback solid wallpaper matching native 4K 16:9
        base = cairo.ImageSurface(cairo.FORMAT_ARGB32, 3840, 2160)
        cr = cairo.Context(base)
        r, g, b = _parse_hex_rgb(fallback_color)
        cr.set_source_rgb(r, g, b)
        cr.paint()

    _BASE_SURFACE_CACHE[cache_key] = base
    while len(_BASE_SURFACE_CACHE) > _MAX_BASE_SURFACE_CACHE:
        _, evicted = _BASE_SURFACE_CACHE.popitem(last=False)
        try:
            evicted.finish()
        except Exception:
            pass
    return base


def _load_base_surface(uri: str, fallback_color: str = "#0b1014"):
    """Clone the cached base wallpaper into a fresh writable ARGB32 Cairo surface.

    Callers should invoke surface.finish() once finished to release native pixel memory immediately.
    """
    import cairo

    base = _get_cached_base_surface(uri, fallback_color=fallback_color)
    w, h = base.get_width(), base.get_height()
    out = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    cr = cairo.Context(out)
    cr.set_source_surface(base, 0, 0)
    cr.paint()
    return out


def _rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2.0, h / 2.0)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3.0 * math.pi / 2.0)
    cr.close_path()


def _format_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    hrs, rem = divmod(sec, 3600)
    mins = rem // 60
    if hrs > 0:
        return f"{hrs}h {mins}m"
    if mins > 0:
        return f"{mins}m"
    return f"{sec}s"


def _format_et(epoch: float, with_seconds: bool = False) -> str:
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone(ET_ZONE)
    fmt = "%-I:%M:%S %p ET" if with_seconds else "%-I:%M %p ET"
    return dt.strftime(fmt)


def _draw_text(
    cr,
    text: str,
    x: float,
    y: float,
    px_size: float,
    rgba: tuple[float, float, float, float],
    weight: str = "Regular",
    family: str = "Sans",
    align_right: bool = False,
) -> tuple[int, int]:
    _, PangoCairo = _get_pango()
    layout = PangoCairo.create_layout(cr)
    layout.set_font_description(_font_desc(family, weight, max(8, int(round(px_size)))))
    layout.set_text(text, -1)
    tw, th = layout.get_pixel_size()
    draw_x = x - tw if align_right else x
    cr.save()
    cr.set_source_rgba(*rgba)
    cr.move_to(draw_x, y)
    PangoCairo.show_layout(cr, layout)
    cr.restore()
    return tw, th


def _measure_text(cr, text: str, px_size: float, weight: str = "Regular", family: str = "Sans") -> tuple[int, int]:
    _, PangoCairo = _get_pango()
    layout = PangoCairo.create_layout(cr)
    layout.set_font_description(_font_desc(family, weight, max(8, int(round(px_size)))))
    layout.set_text(text, -1)
    return layout.get_pixel_size()


def _draw_pill(
    cr,
    text: str,
    right_x: float,
    y: float,
    px_size: float,
    bg_rgba: tuple[float, float, float, float],
    border_rgba: tuple[float, float, float, float],
    fg_rgba: tuple[float, float, float, float],
    pad_x: float,
    pad_y: float,
    radius: float,
    border_w: float,
    weight: str = "Bold",
    family: str = "Sans",
) -> tuple[float, float]:
    tw, th = _measure_text(cr, text, px_size, weight=weight, family=family)
    pw = tw + 2.0 * pad_x
    ph = th + 2.0 * pad_y
    px = right_x - pw
    _rounded_rect(cr, px, y, pw, ph, radius)
    cr.set_source_rgba(*bg_rgba)
    cr.fill_preserve()
    cr.set_source_rgba(*border_rgba)
    cr.set_line_width(border_w)
    cr.stroke()
    _draw_text(cr, text, px + pad_x, y + pad_y, px_size, fg_rgba, weight=weight, family=family)
    return pw, ph


def render_hud_on_surface(
    surface,
    snap: ScanSnapshot,
    state: MonitorState,
    config: PulseConfig,
    mode_label: str = "STANDARD",
    now_epoch: float | None = None,
) -> tuple[int, int, int, int]:
    """Composite the Maple Pulse bullion HUD directly onto a Cairo surface.

    Returns the rendered card bounding box (x, y, w, h) in surface pixels.
    """
    import cairo

    cr = cairo.Context(surface)
    cr.set_antialias(cairo.ANTIALIAS_BEST)

    sw, sh = surface.get_width(), surface.get_height()
    scale_mul = max(0.6, min(2.0, float(config.bg_scale or 1.0)))
    u = (sh / 1080.0) * scale_mul

    card_w = 460.0 * u
    card_h = 478.0 * u
    margin_x = 28.0 * u
    margin_top = 48.0 * u  # clears GNOME top bar cleanly
    margin_bottom = 32.0 * u

    pos = (config.bg_position or "top-right").strip().lower()
    if pos == "top-left":
        cx, cy = margin_x, margin_top
    elif pos == "bottom-left":
        cx, cy = margin_x, sh - card_h - margin_bottom
    elif pos == "bottom-right":
        cx, cy = sw - card_w - margin_x, sh - card_h - margin_bottom
    else:
        cx, cy = sw - card_w - margin_x, margin_top

    now_ts = now_epoch if now_epoch is not None else time.time()
    drip_active, drip_rem = is_in_drip_watch(now_ts, state, config)

    # Outer ambient shadow (3 soft passes)
    for step, alpha in ((8.0, 0.14), (4.0, 0.20), (2.0, 0.24)):
        _rounded_rect(
            cr,
            cx - step * u * 0.5,
            cy + step * u * 0.6,
            card_w + step * u,
            card_h + step * u,
            15.0 * u,
        )
        cr.set_source_rgba(0.0, 0.0, 0.0, alpha)
        cr.fill()

    # Main frosted obsidian glass card
    if snap.error:
        border_col = (0.94, 0.27, 0.27, 0.90)
        bg_top = (0.11, 0.05, 0.06, 0.88)
        bg_bot = (0.05, 0.04, 0.05, 0.92)
    elif snap.in_stock:
        border_col = (0.06, 0.73, 0.51, 0.92)
        bg_top = (0.04, 0.11, 0.08, 0.88)
        bg_bot = (0.03, 0.06, 0.05, 0.92)
    elif drip_active:
        border_col = (0.96, 0.62, 0.04, 0.92)
        bg_top = (0.12, 0.08, 0.03, 0.88)
        bg_bot = (0.06, 0.05, 0.03, 0.92)
    else:
        border_col = (0.20, 0.34, 0.26, 0.85)
        bg_top = (0.05, 0.08, 0.07, 0.86)
        bg_bot = (0.03, 0.05, 0.04, 0.91)

    grad = cairo.LinearGradient(cx, cy, cx, cy + card_h)
    grad.add_color_stop_rgba(0.0, *bg_top)
    grad.add_color_stop_rgba(1.0, *bg_bot)
    _rounded_rect(cr, cx, cy, card_w, card_h, 14.0 * u)
    cr.set_source(grad)
    cr.fill_preserve()
    cr.set_source_rgba(*border_col)
    cr.set_line_width(1.6 * u)
    cr.stroke()

    pad = 16.0 * u
    ix = cx + pad
    ir = cx + card_w - pad
    iw = card_w - 2.0 * pad

    # 1. Header row: Title + Stock Pill
    y = cy + 13.0 * u
    _draw_text(cr, "MAPLE PULSE", ix, y, 13.5 * u, (0.96, 0.82, 0.38, 1.0), weight="Bold")
    _draw_text(
        cr,
        f"2027 1 oz RCM Gold Maple · #{config.sku}",
        ix,
        y + 17.5 * u,
        10.0 * u,
        (0.55, 0.69, 0.61, 0.95),
    )

    if snap.error:
        pill_txt = "⚠ FEED ERROR"
        p_bg, p_bd, p_fg = (0.55, 0.12, 0.12, 0.95), (0.94, 0.27, 0.27, 1.0), (1.0, 0.92, 0.92, 1.0)
        sub_line = snap.error[:64]
    elif snap.in_stock:
        pill_txt = "● IN STOCK ON COSTCO"
        p_bg, p_bd, p_fg = (0.02, 0.59, 0.41, 0.95), (0.20, 0.83, 0.60, 1.0), (1.0, 1.0, 1.0, 1.0)
        if snap.in_stock_since_epoch:
            dur = _format_duration(now_ts - snap.in_stock_since_epoch)
            sub_line = f"Open {dur} · since {_format_et(snap.in_stock_since_epoch)}  (median sellout 12–13m)"
        else:
            sub_line = "Live stock detected on Costco.com"
    elif drip_active:
        mins_left = max(1, math.ceil(drip_rem / 60))
        pill_txt = f"⚡ DRIP WATCH ({mins_left}m)"
        p_bg, p_bd, p_fg = (0.85, 0.47, 0.02, 0.95), (0.99, 0.75, 0.14, 1.0), (0.06, 0.07, 0.08, 1.0)
        sub_line = "Recently sold out · scanning every 30s for cart-expiration drips"
    else:
        pill_txt = "○ OUT OF STOCK"
        p_bg, p_bd, p_fg = (0.20, 0.25, 0.30, 0.92), (0.38, 0.44, 0.50, 0.9), (0.86, 0.90, 0.92, 1.0)
        sub_line = (
            f"Last restock: {snap.last_drop_summary}"
            if snap.last_drop_summary
            else "Monitoring for next Costco.com drop (peak 11 AM–2 PM ET)"
        )

    _draw_pill(
        cr,
        pill_txt,
        right_x=ir,
        y=y + 1.0 * u,
        px_size=10.5 * u,
        bg_rgba=p_bg,
        border_rgba=p_bd,
        fg_rgba=p_fg,
        pad_x=9.0 * u,
        pad_y=4.0 * u,
        radius=999.0,
        border_w=1.0 * u,
    )

    _draw_text(cr, sub_line, ix, y + 33.0 * u, 10.0 * u, (0.64, 0.78, 0.70, 0.92))

    # 2. Side-by-side Spot & Costco Maple Price subcards
    box_y = cy + 63.0 * u
    box_h = 68.0 * u
    gap = 10.0 * u
    half_w = (iw - gap) / 2.0

    for bx in (ix, ix + half_w + gap):
        _rounded_rect(cr, bx, box_y, half_w, box_h, 9.0 * u)
        cr.set_source_rgba(0.08, 0.12, 0.10, 0.88)
        cr.fill_preserve()
        cr.set_source_rgba(0.14, 0.24, 0.19, 0.92)
        cr.set_line_width(1.0 * u)
        cr.stroke()

    # Left subcard: Gold Spot
    lx = ix + 10.0 * u
    _draw_text(cr, "GOLD SPOT (1 OZ XAU)", lx, box_y + 7.0 * u, 9.0 * u, (0.52, 0.67, 0.59, 0.95), weight="Bold")
    spot_txt = f"${snap.spot_price:,.2f}" if snap.spot_price is not None else "—"
    _draw_text(cr, spot_txt, lx, box_y + 20.0 * u, 21.0 * u, (0.95, 0.98, 0.96, 1.0), weight="Bold", family="Monospace")
    if snap.spot_change_pct is not None:
        arrow = "▲" if snap.spot_change_pct >= 0 else "▼"
        chg_col = (0.20, 0.83, 0.60, 1.0) if snap.spot_change_pct >= 0 else (0.97, 0.44, 0.44, 1.0)
        _draw_text(
            cr,
            f"{arrow} {abs(snap.spot_change_pct):.2f}% today",
            lx,
            box_y + 49.0 * u,
            10.0 * u,
            chg_col,
            weight="Bold",
        )
    else:
        _draw_text(cr, snap.spot_source or "Live Spot", lx, box_y + 49.0 * u, 10.0 * u, (0.56, 0.69, 0.62, 0.9))

    # Right subcard: Costco Maple Price
    rx = ix + half_w + gap + 10.0 * u
    m_hdr = "COSTCO PRICE (LIVE)" if snap.price_is_live else "LAST LISTED PRICE"
    _draw_text(cr, m_hdr, rx, box_y + 7.0 * u, 9.0 * u, (0.52, 0.67, 0.59, 0.95), weight="Bold")
    maple_txt = f"${snap.maple_price:,.2f}" if snap.maple_price is not None else "—"
    _draw_text(cr, maple_txt, rx, box_y + 20.0 * u, 21.0 * u, (0.98, 0.75, 0.14, 1.0), weight="Bold", family="Monospace")
    rew_lbl = format_rewards_label(config.rewards_pct)
    net_sub = (
        f"Net ({rew_lbl}): ${snap.spread.net_price:,.2f}"
        if snap.spread is not None
        else "Net after rewards: —"
    )
    _draw_text(cr, net_sub, rx, box_y + 49.0 * u, 10.0 * u, (0.64, 0.78, 0.70, 0.95))

    # 3. ABOVE vs. BELOW SPOT Verdict rows
    def _verdict_colors(status: str):
        if status == "BELOW SPOT":
            return (0.02, 0.31, 0.23, 0.96), (0.06, 0.73, 0.51, 1.0), (0.43, 0.91, 0.72, 1.0)
        if status == "ABOVE SPOT":
            return (0.28, 0.15, 0.03, 0.96), (0.96, 0.62, 0.04, 1.0), (0.99, 0.83, 0.30, 1.0)
        return (0.14, 0.18, 0.22, 0.95), (0.45, 0.50, 0.55, 1.0), (0.90, 0.92, 0.94, 1.0)

    v1_y = cy + 141.0 * u
    v2_y = cy + 170.0 * u
    _draw_text(cr, "Sticker vs. Spot", ix, v1_y + 4.0 * u, 11.0 * u, (0.76, 0.86, 0.80, 0.95), weight="Bold")
    tax_part = f" +{config.tax_pct:g}% tax" if config.tax_pct > 0 else ""
    _draw_text(
        cr,
        f"Net ({rew_lbl}{tax_part}) vs. Spot",
        ix,
        v2_y + 4.0 * u,
        11.0 * u,
        (0.76, 0.86, 0.80, 0.95),
        weight="Bold",
    )

    if snap.spread is not None:
        sp = snap.spread
        s_arr = "▲" if sp.sticker_delta > 0.005 else ("▼" if sp.sticker_delta < -0.005 else "●")
        s_sgn = "+" if sp.sticker_delta >= 0 else "-"
        s_txt = f"{s_arr} {sp.sticker_status}  {s_sgn}${abs(sp.sticker_delta):,.2f} ({s_sgn}{abs(sp.sticker_pct):.2f}%)"
        _draw_pill(
            cr, s_txt, ir, v1_y, 10.5 * u, *_verdict_colors(sp.sticker_status),
            pad_x=9.0 * u, pad_y=3.5 * u, radius=6.0 * u, border_w=1.0 * u, family="Monospace",
        )

        n_arr = "▲" if sp.net_delta > 0.005 else ("▼" if sp.net_delta < -0.005 else "●")
        n_sgn = "+" if sp.net_delta >= 0 else "-"
        n_txt = f"{n_arr} {sp.net_status}  {n_sgn}${abs(sp.net_delta):,.2f} ({n_sgn}{abs(sp.net_pct):.2f}%)"
        _draw_pill(
            cr, n_txt, ir, v2_y, 10.5 * u, *_verdict_colors(sp.net_status),
            pad_x=9.0 * u, pad_y=3.5 * u, radius=6.0 * u, border_w=1.0 * u, family="Monospace",
        )

    # 3b. Price Movement & Spot Proximity vs. Previous Data Match
    div_y = cy + 201.0 * u
    cr.set_source_rgba(0.16, 0.28, 0.22, 0.85)
    cr.set_line_width(1.0 * u)
    cr.move_to(ix, div_y)
    cr.line_to(ir, div_y)
    cr.stroke()

    t1_y = cy + 208.0 * u
    t2_y = cy + 236.0 * u
    tr = snap.trend

    if tr is not None and tr.prev_maple_price is not None:
        p_lbl = f"Price vs. Prev (${tr.prev_maple_price:,.2f})"
    else:
        p_lbl = "Price vs. Previous Match"
    _draw_text(cr, p_lbl, ix, t1_y + 4.0 * u, 10.6 * u, (0.76, 0.86, 0.80, 0.95), weight="Bold")
    _draw_text(cr, "Spot Gap vs. Prev Match", ix, t2_y + 4.0 * u, 10.6 * u, (0.76, 0.86, 0.80, 0.95), weight="Bold")

    if tr is not None and tr.price_delta is not None and tr.price_pct is not None:
        if tr.price_direction == "DECREASED":
            p_colors = _verdict_colors("BELOW SPOT")
            p_pill = f"▼ DECREASED  -${abs(tr.price_delta):,.2f} (-{abs(tr.price_pct):.2f}%)"
        elif tr.price_direction == "INCREASED":
            p_colors = _verdict_colors("ABOVE SPOT")
            p_pill = f"▲ INCREASED  +${abs(tr.price_delta):,.2f} (+{abs(tr.price_pct):.2f}%)"
        else:
            p_colors = _verdict_colors("AT SPOT")
            p_pill = "● UNCHANGED  $0.00 (0.00%)"
        _draw_pill(
            cr, p_pill, ir, t1_y, 10.2 * u, *p_colors,
            pad_x=9.0 * u, pad_y=3.2 * u, radius=6.0 * u, border_w=1.0 * u, family="Monospace",
        )
    else:
        _draw_pill(
            cr, "● BASELINE RECORDED", ir, t1_y, 10.2 * u, *_verdict_colors("AT SPOT"),
            pad_x=9.0 * u, pad_y=3.2 * u, radius=6.0 * u, border_w=1.0 * u, family="Monospace",
        )

    if tr is not None and tr.gap_delta_usd is not None and tr.gap_delta_pct_pts is not None:
        g_sgn = "+" if tr.gap_delta_usd >= 0 else "-"
        gp_sgn = "+" if tr.gap_delta_pct_pts >= 0 else "-"
        if tr.spot_convergence in ("CLOSER TO SPOT", "DEEPER BELOW SPOT"):
            g_colors = _verdict_colors("BELOW SPOT")
            g_label = "CLOSER TO SPOT" if tr.spot_convergence == "CLOSER TO SPOT" else "DEEPER BELOW"
            g_pill = f"▼ {g_label}  {g_sgn}${abs(tr.gap_delta_usd):,.2f} ({gp_sgn}{abs(tr.gap_delta_pct_pts):.2f}%)"
        elif tr.spot_convergence == "FURTHER FROM SPOT":
            g_colors = _verdict_colors("ABOVE SPOT")
            g_pill = f"▲ FURTHER  {g_sgn}${abs(tr.gap_delta_usd):,.2f} ({gp_sgn}{abs(tr.gap_delta_pct_pts):.2f}%)"
        else:
            g_colors = _verdict_colors("AT SPOT")
            g_pill = "● GAP STEADY  $0.00 (0.00%)"
        _draw_pill(
            cr, g_pill, ir, t2_y, 10.2 * u, *g_colors,
            pad_x=9.0 * u, pad_y=3.2 * u, radius=6.0 * u, border_w=1.0 * u, family="Monospace",
        )
    else:
        _draw_pill(
            cr, "● AWAITING NEXT MATCH", ir, t2_y, 10.2 * u, *_verdict_colors("AT SPOT"),
            pad_x=9.0 * u, pad_y=3.2 * u, radius=6.0 * u, border_w=1.0 * u, family="Monospace",
        )

    # 4. Center-zero Spot Spread Gauge
    g_label_y = cy + 267.0 * u
    bar_y = cy + 282.0 * u
    bar_h = 9.0 * u
    mid_x = ix + iw / 2.0

    _draw_text(cr, "BELOW SPOT (-5%)", ix, g_label_y, 8.8 * u, (0.43, 0.90, 0.72, 0.90), weight="Bold")
    _draw_text(cr, "SPOT", mid_x - 12.0 * u, g_label_y, 8.8 * u, (0.90, 0.95, 0.92, 0.85), weight="Bold")
    _draw_text(cr, "ABOVE SPOT (+5%)", ir, g_label_y, 8.8 * u, (0.98, 0.80, 0.35, 0.90), weight="Bold", align_right=True)

    cr.set_source_rgba(0.05, 0.27, 0.19, 0.90)
    cr.rectangle(ix, bar_y, iw / 2.0, bar_h)
    cr.fill()
    cr.set_source_rgba(0.32, 0.18, 0.05, 0.90)
    cr.rectangle(mid_x, bar_y, iw / 2.0, bar_h)
    cr.fill()
    cr.set_source_rgba(0.22, 0.35, 0.28, 0.95)
    cr.set_line_width(1.0 * u)
    cr.rectangle(ix, bar_y, iw, bar_h)
    cr.stroke()

    # Center hairline
    cr.set_source_rgba(0.95, 0.98, 0.96, 0.95)
    cr.set_line_width(1.6 * u)
    cr.move_to(mid_x, bar_y - 3.5 * u)
    cr.line_to(mid_x, bar_y + bar_h + 3.5 * u)
    cr.stroke()

    if snap.spread is not None:
        span = 5.0

        def _px(pct: float) -> float:
            clamped = max(-span, min(span, pct))
            return ix + ((clamped + span) / (2.0 * span)) * iw

        sx = _px(snap.spread.sticker_pct)
        show_net = config.rewards_pct > 0 or config.tax_pct > 0
        nx = _px(snap.spread.net_pct) if show_net else None

        # Previous match ghost marker on sticker spread
        if tr is not None and tr.prev_sticker_pct is not None and abs(tr.prev_sticker_pct - snap.spread.sticker_pct) >= 0.01:
            px_prev = _px(tr.prev_sticker_pct)
            cr.set_source_rgba(0.85, 0.90, 0.87, 0.40)
            cr.set_line_width(1.4 * u)
            cr.move_to(px_prev, bar_y + bar_h / 2.0)
            cr.line_to(sx, bar_y + bar_h / 2.0)
            cr.stroke()
            cr.arc(px_prev, bar_y + bar_h / 2.0, 4.0 * u, 0.0, 2.0 * math.pi)
            cr.set_source_rgba(0.92, 0.95, 0.93, 0.55)
            cr.set_line_width(1.3 * u)
            cr.stroke()

        if nx is not None:
            cr.set_source_rgba(0.45, 0.85, 0.70, 0.65)
            cr.set_line_width(3.0 * u)
            cr.move_to(nx, bar_y + bar_h / 2.0)
            cr.line_to(sx, bar_y + bar_h / 2.0)
            cr.stroke()

        # Sticker dot
        cr.set_source_rgba(
            *(
                (0.98, 0.75, 0.14, 1.0)
                if snap.spread.sticker_pct > 0.005
                else (0.06, 0.73, 0.51, 1.0)
            )
        )
        cr.arc(sx, bar_y + bar_h / 2.0, 5.2 * u, 0.0, 2.0 * math.pi)
        cr.fill()

        # Net dot
        if nx is not None:
            cr.set_source_rgba(
                *(
                    (0.20, 0.90, 0.62, 1.0)
                    if snap.spread.net_pct <= 0.005
                    else (0.96, 0.62, 0.05, 1.0)
                )
            )
            cr.arc(nx, bar_y + bar_h / 2.0, 5.2 * u, 0.0, 2.0 * math.pi)
            cr.fill_preserve()
            cr.set_source_rgba(0.03, 0.07, 0.05, 1.0)
            cr.set_line_width(1.2 * u)
            cr.stroke()

    # 4b. 14-Day Daily Maple Price Chart
    chart_div_y = cy + 303.0 * u
    cr.set_source_rgba(0.16, 0.28, 0.22, 0.85)
    cr.set_line_width(1.0 * u)
    cr.move_to(ix, chart_div_y)
    cr.line_to(ir, chart_div_y)
    cr.stroke()

    single_chart_title = (
        f"14-DAY MAPLE PRICE · {rew_lbl.upper()} NET"
        if (config.rewards_pct > 0 or config.tax_pct > 0)
        else "14-DAY MAPLE DAILY PRICE"
    )
    draw_14d_price_chart(
        cr,
        ix,
        cy + 311.0 * u,
        iw,
        135.0 * u,
        snap.daily_history_14d,
        u=u,
        title=single_chart_title,
        rewards_pct=config.rewards_pct,
        tax_pct=config.tax_pct,
    )

    # 5. Footer telemetry bar
    fy = cy + card_h - 23.0 * u
    cgi_s = "ERR" if not snap.cgi.ok else ("IN" if snap.cgi.in_stock else "OUT")
    bra_s = "ERR" if not snap.bra.ok else ("IN" if snap.bra.in_stock else "OUT")
    _draw_text(
        cr,
        f"CGI 30s: {cgi_s} · BRA: {bra_s}  |  {mode_label}",
        ix,
        fy,
        9.5 * u,
        (0.50, 0.66, 0.57, 0.95),
        family="Monospace",
    )
    _draw_text(
        cr,
        f"Updated {_format_et(snap.timestamp_epoch)}",
        ir,
        fy,
        9.5 * u,
        (0.50, 0.66, 0.57, 0.95),
        family="Monospace",
        align_right=True,
    )

    return (int(round(cx)), int(round(cy)), int(round(card_w)), int(round(card_h)))


def _write_surface_png_atomic(surface, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with io.BytesIO() as buf:
        surface.write_to_png(buf)
        png_bytes = buf.getvalue()

    try:
        from gi.repository import Gio

        # Gio.File.replace_contents atomically replaces and emits CHANGES_DONE_HINT
        # so GNOME Shell's BackgroundCache file monitor live-reloads cleanly.
        gfile = Gio.File.new_for_path(str(out_path))
        gfile.replace_contents(
            png_bytes,
            None,
            False,
            Gio.FileCreateFlags.REPLACE_DESTINATION,
            None,
        )
        return
    except Exception:
        pass

    fd, tmp_name = tempfile.mkstemp(prefix=f".{out_path.name}.", suffix=".tmp", dir=str(out_path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(png_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, out_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _verdict_colors(status: str):
    if status == "BELOW SPOT":
        return (0.02, 0.31, 0.23, 0.96), (0.06, 0.73, 0.51, 1.0), (0.43, 0.91, 0.72, 1.0)
    if status == "ABOVE SPOT":
        return (0.28, 0.15, 0.03, 0.96), (0.96, 0.62, 0.04, 1.0), (0.99, 0.83, 0.30, 1.0)
    return (0.14, 0.18, 0.22, 0.95), (0.45, 0.50, 0.55, 1.0), (0.90, 0.92, 0.94, 1.0)


def _render_coin_column(
    cr,
    col_x: float,
    col_y: float,
    col_w: float,
    col_h: float,
    snap: ScanSnapshot,
    state: MonitorState,
    config: PulseConfig,
    now_ts: float,
    u: float,
) -> None:
    """Render one coin column (Maple or Buffalo) inside the dual-coin 4K desktop HUD."""
    import cairo

    drip_active, drip_rem = is_in_drip_watch(now_ts, state, config)

    if snap.error:
        border_col = (0.94, 0.27, 0.27, 0.88)
        bg_top = (0.11, 0.05, 0.06, 0.84)
        bg_bot = (0.06, 0.04, 0.05, 0.88)
    elif snap.in_stock:
        border_col = (0.06, 0.73, 0.51, 0.92)
        bg_top = (0.04, 0.12, 0.09, 0.82)
        bg_bot = (0.03, 0.07, 0.05, 0.88)
    elif drip_active:
        border_col = (0.96, 0.62, 0.04, 0.92)
        bg_top = (0.12, 0.08, 0.03, 0.84)
        bg_bot = (0.06, 0.05, 0.03, 0.88)
    else:
        border_col = (0.20, 0.34, 0.26, 0.82)
        bg_top = (0.06, 0.09, 0.08, 0.80)
        bg_bot = (0.04, 0.06, 0.05, 0.86)

    sub_grad = cairo.LinearGradient(col_x, col_y, col_x, col_y + col_h)
    sub_grad.add_color_stop_rgba(0.0, *bg_top)
    sub_grad.add_color_stop_rgba(1.0, *bg_bot)
    _rounded_rect(cr, col_x, col_y, col_w, col_h, 11.0 * u)
    cr.set_source(sub_grad)
    cr.fill_preserve()
    cr.set_source_rgba(*border_col)
    cr.set_line_width(1.3 * u)
    cr.stroke()

    pad = 12.0 * u
    ix = col_x + pad
    ir = col_x + col_w - pad
    iw = col_w - 2.0 * pad

    # 1. Coin Title & Stock Pill
    y = col_y + 10.0 * u
    header_title = snap.short_name.upper()
    _draw_text(cr, header_title, ix, y, 11.5 * u, (0.96, 0.82, 0.38, 1.0), weight="Bold")
    _draw_text(cr, f"SKU #{snap.sku} · Item {snap.item_id}", ix, y + 15.0 * u, 9.0 * u, (0.55, 0.69, 0.61, 0.94))

    if snap.error:
        pill_txt = "⚠ ERROR"
        p_bg, p_bd, p_fg = (0.55, 0.12, 0.12, 0.95), (0.94, 0.27, 0.27, 1.0), (1.0, 0.92, 0.92, 1.0)
        sub_line = snap.error[:46]
    elif snap.in_stock:
        pill_txt = "● IN STOCK"
        p_bg, p_bd, p_fg = (0.02, 0.59, 0.41, 0.96), (0.20, 0.83, 0.60, 1.0), (1.0, 1.0, 1.0, 1.0)
        if snap.in_stock_since_epoch:
            dur = _format_duration(now_ts - snap.in_stock_since_epoch)
            sub_line = f"Open {dur} · since {_format_et(snap.in_stock_since_epoch)}"
        else:
            sub_line = "Live stock detected on Costco.com"
    elif drip_active:
        mins_left = max(1, math.ceil(drip_rem / 60))
        pill_txt = f"⚡ DRIP ({mins_left}m)"
        p_bg, p_bd, p_fg = (0.85, 0.47, 0.02, 0.96), (0.99, 0.75, 0.14, 1.0), (0.06, 0.07, 0.08, 1.0)
        sub_line = "Sold out · 30s cart-timeout watch"
    else:
        pill_txt = "○ OUT OF STOCK"
        p_bg, p_bd, p_fg = (0.20, 0.25, 0.30, 0.92), (0.38, 0.44, 0.50, 0.9), (0.86, 0.90, 0.92, 1.0)
        sub_line = (
            snap.last_drop_summary[:48]
            if snap.last_drop_summary
            else "Monitoring Costco.com restocks"
        )

    _draw_pill(
        cr,
        pill_txt,
        right_x=ir,
        y=y + 0.5 * u,
        px_size=9.2 * u,
        bg_rgba=p_bg,
        border_rgba=p_bd,
        fg_rgba=p_fg,
        pad_x=7.5 * u,
        pad_y=3.0 * u,
        radius=999.0,
        border_w=1.0 * u,
    )
    _draw_text(cr, sub_line, ix, y + 29.0 * u, 9.0 * u, (0.64, 0.78, 0.70, 0.92))

    # 2. Price Strip
    rew_lbl = format_rewards_label(config.rewards_pct)
    p_box_y = col_y + 53.0 * u
    p_box_h = 58.0 * u
    _rounded_rect(cr, ix, p_box_y, iw, p_box_h, 8.0 * u)
    cr.set_source_rgba(0.08, 0.12, 0.10, 0.90)
    cr.fill_preserve()
    cr.set_source_rgba(0.14, 0.24, 0.19, 0.92)
    cr.set_line_width(1.0 * u)
    cr.stroke()

    m_hdr = "COSTCO PRICE (LIVE)" if snap.price_is_live else "LAST LISTED PRICE"
    _draw_text(cr, m_hdr, ix + 9.0 * u, p_box_y + 5.5 * u, 8.2 * u, (0.52, 0.67, 0.59, 0.95), weight="Bold")
    price_txt = f"${snap.maple_price:,.2f}" if snap.maple_price is not None else "—"
    _draw_text(cr, price_txt, ix + 9.0 * u, p_box_y + 16.5 * u, 18.5 * u, (0.98, 0.75, 0.14, 1.0), weight="Bold", family="Monospace")

    if snap.spread is not None:
        _draw_text(
            cr,
            f"NET ({rew_lbl.upper()})",
            ir - 9.0 * u,
            p_box_y + 5.5 * u,
            8.2 * u,
            (0.52, 0.67, 0.59, 0.95),
            weight="Bold",
            align_right=True,
        )
        _draw_text(
            cr,
            f"${snap.spread.net_price:,.2f}",
            ir - 9.0 * u,
            p_box_y + 17.5 * u,
            16.5 * u,
            (0.43, 0.91, 0.72, 1.0) if snap.spread.net_status == "BELOW SPOT" else (0.95, 0.98, 0.96, 1.0),
            weight="Bold",
            family="Monospace",
            align_right=True,
        )

    # Cashback savings + optional +2% Executive stack reference row inside price box
    if snap.maple_price is not None:
        if config.rewards_pct > 0:
            cb_usd = snap.maple_price * (config.rewards_pct / 100.0)
            _draw_text(
                cr,
                f"{config.rewards_pct:g}% Back: -${cb_usd:,.2f}",
                ix + 9.0 * u,
                p_box_y + 42.0 * u,
                8.0 * u,
                (0.56, 0.74, 0.65, 0.95),
                family="Monospace",
            )
        else:
            _draw_text(
                cr,
                "Cashback: $0.00 (0%)",
                ix + 9.0 * u,
                p_box_y + 42.0 * u,
                8.0 * u,
                (0.54, 0.67, 0.60, 0.90),
                family="Monospace",
            )
        if abs(config.rewards_pct - 3.0) < 0.05:
            exec_usd = snap.maple_price * 0.02
            card_usd = snap.maple_price * 0.01
            e_col = (
                (0.43, 0.91, 0.72, 0.96)
                if (snap.spread is not None and snap.spread.net_status == "BELOW SPOT")
                else (0.64, 0.78, 0.70, 0.94)
            )
            _draw_text(
                cr,
                f"2% Exec -${exec_usd:,.2f} · 1% Card -${card_usd:,.2f}",
                ir - 9.0 * u,
                p_box_y + 42.0 * u,
                8.0 * u,
                e_col,
                family="Monospace",
                align_right=True,
            )
        elif abs(config.rewards_pct - 4.0) < 0.05:
            half_usd = snap.maple_price * 0.02
            e_col = (
                (0.43, 0.91, 0.72, 0.96)
                if (snap.spread is not None and snap.spread.net_status == "BELOW SPOT")
                else (0.64, 0.78, 0.70, 0.94)
            )
            _draw_text(
                cr,
                f"2% Exec -${half_usd:,.2f} · 2% Card -${half_usd:,.2f}",
                ir - 9.0 * u,
                p_box_y + 42.0 * u,
                8.0 * u,
                e_col,
                family="Monospace",
                align_right=True,
            )
        elif abs(config.rewards_pct - 1.0) < 0.05 and snap.spot_price is not None:
            exec_sp = compute_spread(
                snap.maple_price,
                snap.spot_price,
                rewards_pct=3.0,
                tax_pct=config.tax_pct,
            )
            es = "+" if exec_sp.net_delta >= 0 else "-"
            e_col = (0.43, 0.91, 0.72, 0.98) if exec_sp.net_status == "BELOW SPOT" else (0.64, 0.78, 0.70, 0.94)
            _draw_text(
                cr,
                f"w/ +2% Exec (3%): ${exec_sp.net_price:,.2f} ({es}${abs(exec_sp.net_delta):,.0f})",
                ir - 9.0 * u,
                p_box_y + 42.0 * u,
                8.0 * u,
                e_col,
                family="Monospace",
                align_right=True,
            )

    # 3. Compact 4 Verdict Rows
    r_y = col_y + 119.0 * u
    row_step = 23.5 * u
    lbl_px = 9.2 * u
    pill_px = 8.9 * u

    _draw_text(cr, "Sticker vs Spot", ix, r_y + 3.0 * u, lbl_px, (0.76, 0.86, 0.80, 0.95), weight="Bold")
    _draw_text(cr, f"Net ({rew_lbl}) vs Spot", ix, r_y + row_step + 3.0 * u, lbl_px, (0.76, 0.86, 0.80, 0.95), weight="Bold")

    if snap.spread is not None:
        sp = snap.spread
        sa = "▲" if sp.sticker_delta > 0.005 else ("▼" if sp.sticker_delta < -0.005 else "●")
        ss = "+" if sp.sticker_delta >= 0 else "-"
        _draw_pill(
            cr, f"{sa} {sp.sticker_status.replace(' SPOT','')} {ss}${abs(sp.sticker_delta):,.0f} ({ss}{abs(sp.sticker_pct):.2f}%)",
            ir, r_y, pill_px, *_verdict_colors(sp.sticker_status),
            pad_x=6.5 * u, pad_y=2.5 * u, radius=5.0 * u, border_w=1.0 * u, family="Monospace",
        )
        na = "▲" if sp.net_delta > 0.005 else ("▼" if sp.net_delta < -0.005 else "●")
        ns = "+" if sp.net_delta >= 0 else "-"
        _draw_pill(
            cr, f"{na} {sp.net_status.replace(' SPOT','')} {ns}${abs(sp.net_delta):,.0f} ({ns}{abs(sp.net_pct):.2f}%)",
            ir, r_y + row_step, pill_px, *_verdict_colors(sp.net_status),
            pad_x=6.5 * u, pad_y=2.5 * u, radius=5.0 * u, border_w=1.0 * u, family="Monospace",
        )

    tr = snap.trend
    r3_y = r_y + 2 * row_step + 2.0 * u
    r4_y = r3_y + row_step
    p_lbl = f"vs Prev (${tr.prev_maple_price:,.0f})" if (tr and tr.prev_maple_price) else "Price vs Prev"
    _draw_text(cr, p_lbl, ix, r3_y + 3.0 * u, lbl_px, (0.76, 0.86, 0.80, 0.95), weight="Bold")
    _draw_text(cr, "Spot Gap Δ", ix, r4_y + 3.0 * u, lbl_px, (0.76, 0.86, 0.80, 0.95), weight="Bold")

    if tr is not None and tr.price_delta is not None and tr.price_pct is not None:
        if tr.price_direction == "DECREASED":
            pc, pt = _verdict_colors("BELOW SPOT"), f"▼ DOWN -${abs(tr.price_delta):,.0f} (-{abs(tr.price_pct):.2f}%)"
        elif tr.price_direction == "INCREASED":
            pc, pt = _verdict_colors("ABOVE SPOT"), f"▲ UP +${abs(tr.price_delta):,.0f} (+{abs(tr.price_pct):.2f}%)"
        else:
            pc, pt = _verdict_colors("AT SPOT"), "● STEADY $0 (0.00%)"
    else:
        pc, pt = _verdict_colors("AT SPOT"), "● BASELINE"
    _draw_pill(
        cr, pt, ir, r3_y, pill_px, *pc,
        pad_x=6.5 * u, pad_y=2.5 * u, radius=5.0 * u, border_w=1.0 * u, family="Monospace",
    )

    if tr is not None and tr.gap_delta_usd is not None and tr.gap_delta_pct_pts is not None:
        gs = "+" if tr.gap_delta_usd >= 0 else "-"
        gps = "+" if tr.gap_delta_pct_pts >= 0 else "-"
        if tr.spot_convergence in ("CLOSER TO SPOT", "DEEPER BELOW SPOT"):
            gl = "CLOSER" if tr.spot_convergence == "CLOSER TO SPOT" else "DEEPER"
            gc, gt = _verdict_colors("BELOW SPOT"), f"▼ {gl} {gs}${abs(tr.gap_delta_usd):,.0f} ({gps}{abs(tr.gap_delta_pct_pts):.2f}%)"
        elif tr.spot_convergence == "FURTHER FROM SPOT":
            gc, gt = _verdict_colors("ABOVE SPOT"), f"▲ FURTHER {gs}${abs(tr.gap_delta_usd):,.0f} ({gps}{abs(tr.gap_delta_pct_pts):.2f}%)"
        else:
            gc, gt = _verdict_colors("AT SPOT"), "● STEADY $0 (0.00%)"
    else:
        gc, gt = _verdict_colors("AT SPOT"), "● AWAITING NEXT"
    _draw_pill(
        cr, gt, ir, r4_y, pill_px, *gc,
        pad_x=6.5 * u, pad_y=2.5 * u, radius=5.0 * u, border_w=1.0 * u, family="Monospace",
    )

    # 4. Compact Center-Zero Spot Spread Gauge
    g_lbl_y = col_y + 219.0 * u
    bar_y = col_y + 232.0 * u
    bar_h = 8.0 * u
    mid_x = ix + iw / 2.0

    _draw_text(cr, "BELOW (-5%)", ix, g_lbl_y, 7.9 * u, (0.43, 0.90, 0.72, 0.90), weight="Bold")
    _draw_text(cr, "SPOT", mid_x - 10.5 * u, g_lbl_y, 7.9 * u, (0.90, 0.95, 0.92, 0.85), weight="Bold")
    _draw_text(cr, "ABOVE (+5%)", ir, g_lbl_y, 7.9 * u, (0.98, 0.80, 0.35, 0.90), weight="Bold", align_right=True)

    cr.set_source_rgba(0.05, 0.27, 0.19, 0.90)
    cr.rectangle(ix, bar_y, iw / 2.0, bar_h)
    cr.fill()
    cr.set_source_rgba(0.32, 0.18, 0.05, 0.90)
    cr.rectangle(mid_x, bar_y, iw / 2.0, bar_h)
    cr.fill()
    cr.set_source_rgba(0.22, 0.35, 0.28, 0.95)
    cr.set_line_width(1.0 * u)
    cr.rectangle(ix, bar_y, iw, bar_h)
    cr.stroke()

    cr.set_source_rgba(0.95, 0.98, 0.96, 0.95)
    cr.set_line_width(1.4 * u)
    cr.move_to(mid_x, bar_y - 3.0 * u)
    cr.line_to(mid_x, bar_y + bar_h + 3.0 * u)
    cr.stroke()

    if snap.spread is not None:
        span = 5.0

        def _px(pct: float) -> float:
            clamped = max(-span, min(span, pct))
            return ix + ((clamped + span) / (2.0 * span)) * iw

        sx = _px(snap.spread.sticker_pct)
        show_net = config.rewards_pct > 0 or config.tax_pct > 0
        nx = _px(snap.spread.net_pct) if show_net else None

        if tr is not None and tr.prev_sticker_pct is not None and abs(tr.prev_sticker_pct - snap.spread.sticker_pct) >= 0.01:
            px_prev = _px(tr.prev_sticker_pct)
            cr.set_source_rgba(0.85, 0.90, 0.87, 0.40)
            cr.set_line_width(1.2 * u)
            cr.move_to(px_prev, bar_y + bar_h / 2.0)
            cr.line_to(sx, bar_y + bar_h / 2.0)
            cr.stroke()
            cr.arc(px_prev, bar_y + bar_h / 2.0, 3.6 * u, 0.0, 2.0 * math.pi)
            cr.set_source_rgba(0.92, 0.95, 0.93, 0.55)
            cr.set_line_width(1.2 * u)
            cr.stroke()

        if nx is not None:
            cr.set_source_rgba(0.45, 0.85, 0.70, 0.65)
            cr.set_line_width(2.6 * u)
            cr.move_to(nx, bar_y + bar_h / 2.0)
            cr.line_to(sx, bar_y + bar_h / 2.0)
            cr.stroke()

        cr.set_source_rgba(
            *((0.98, 0.75, 0.14, 1.0) if snap.spread.sticker_pct > 0.005 else (0.06, 0.73, 0.51, 1.0))
        )
        cr.arc(sx, bar_y + bar_h / 2.0, 4.6 * u, 0.0, 2.0 * math.pi)
        cr.fill()

        if nx is not None:
            cr.set_source_rgba(
                *((0.20, 0.90, 0.62, 1.0) if snap.spread.net_pct <= 0.005 else (0.96, 0.62, 0.05, 1.0))
            )
            cr.arc(nx, bar_y + bar_h / 2.0, 4.6 * u, 0.0, 2.0 * math.pi)
            cr.fill_preserve()
            cr.set_source_rgba(0.03, 0.07, 0.05, 1.0)
            cr.set_line_width(1.1 * u)
            cr.stroke()

    # 5. Per-Coin 14-Day Daily Price Graph
    coin_short = "MAPLE" if snap.coin_key == "maple" else "BUFFALO"
    chart_title = (
        f"14D {coin_short} · {config.rewards_pct:g}% NET"
        if (config.rewards_pct > 0 or config.tax_pct > 0)
        else f"14D {coin_short} DAILY"
    )
    chart_y = col_y + 251.0 * u
    chart_h = col_y + col_h - chart_y - 8.0 * u
    draw_14d_price_chart(
        cr,
        ix,
        chart_y,
        iw,
        max(105.0 * u, chart_h),
        snap.daily_history_14d,
        u=u,
        title=chart_title,
        compact=True,
        rewards_pct=config.rewards_pct,
        tax_pct=config.tax_pct,
    )


def render_multi_hud_on_surface(
    surface,
    multi: MultiScanSnapshot,
    mstate: MultiMonitorState,
    config: PulseConfig,
    mode_label: str = "STANDARD",
    now_epoch: float | None = None,
) -> tuple[int, int, int, int]:
    """Composite the side-by-side Maple & Buffalo bullion HUD onto a Cairo surface."""
    import cairo

    cr = cairo.Context(surface)
    cr.set_antialias(cairo.ANTIALIAS_BEST)

    sw, sh = surface.get_width(), surface.get_height()
    scale_mul = max(0.6, min(2.0, float(config.bg_scale or 1.0)))
    u = (sh / 1080.0) * scale_mul

    card_w = 740.0 * u
    card_h = 486.0 * u
    margin_x = 28.0 * u
    margin_top = 48.0 * u
    margin_bottom = 32.0 * u

    pos = (config.bg_position or "top-right").strip().lower()
    if pos == "top-left":
        cx, cy = margin_x, margin_top
    elif pos == "bottom-left":
        cx, cy = margin_x, sh - card_h - margin_bottom
    elif pos == "bottom-right":
        cx, cy = sw - card_w - margin_x, sh - card_h - margin_bottom
    else:
        cx, cy = sw - card_w - margin_x, margin_top

    now_ts = now_epoch if now_epoch is not None else time.time()
    any_in_stock = any(s.in_stock for s in multi.coins.values())
    any_drip = any(is_in_drip_watch(now_ts, mstate.get(k), config)[0] for k in multi.coins)

    for step, alpha in ((8.0, 0.14), (4.0, 0.20), (2.0, 0.24)):
        _rounded_rect(
            cr,
            cx - step * u * 0.5,
            cy + step * u * 0.6,
            card_w + step * u,
            card_h + step * u,
            16.0 * u,
        )
        cr.set_source_rgba(0.0, 0.0, 0.0, alpha)
        cr.fill()

    if any_in_stock:
        outer_bd = (0.06, 0.73, 0.51, 0.85)
    elif any_drip:
        outer_bd = (0.96, 0.62, 0.04, 0.88)
    else:
        outer_bd = (0.22, 0.36, 0.28, 0.85)

    bg_grad = cairo.LinearGradient(cx, cy, cx, cy + card_h)
    bg_grad.add_color_stop_rgba(0.0, 0.04, 0.07, 0.06, 0.90)
    bg_grad.add_color_stop_rgba(1.0, 0.02, 0.04, 0.04, 0.93)
    _rounded_rect(cr, cx, cy, card_w, card_h, 14.0 * u)
    cr.set_source(bg_grad)
    cr.fill_preserve()
    cr.set_source_rgba(*outer_bd)
    cr.set_line_width(1.6 * u)
    cr.stroke()

    pad = 14.0 * u
    ix = cx + pad
    ir = cx + card_w - pad
    iw = card_w - 2.0 * pad

    # Shared Header: Title + Live XAU/USD Gold Spot badge
    _draw_text(cr, "MAPLE & BUFFALO PULSE", ix, cy + 12.0 * u, 13.5 * u, (0.96, 0.82, 0.38, 1.0), weight="Bold")
    tax_suffix = f" + {config.tax_pct:g}% Tax" if config.tax_pct > 0 else ""
    _draw_text(
        cr,
        f"Costco 1 oz .9999 Sovereign Gold · RCM Maple & US Buffalo · {format_rewards_label(config.rewards_pct)} Cashback{tax_suffix}",
        ix,
        cy + 29.0 * u,
        9.4 * u,
        (0.56, 0.70, 0.62, 0.95),
    )

    if multi.spot_price is not None:
        chg_str = ""
        if multi.spot_change_pct is not None:
            arr = "▲" if multi.spot_change_pct >= 0 else "▼"
            chg_str = f"  {arr}{abs(multi.spot_change_pct):.2f}%"
        spot_pill = f"GOLD SPOT: ${multi.spot_price:,.2f}/oz{chg_str}"
        s_bg = (0.08, 0.14, 0.11, 0.95)
        s_bd = (0.20, 0.83, 0.60, 0.75) if (multi.spot_change_pct or 0) >= 0 else (0.97, 0.44, 0.44, 0.75)
        s_fg = (0.95, 0.98, 0.96, 1.0)
        _draw_pill(
            cr, spot_pill, ir, cy + 14.0 * u, 10.2 * u, s_bg, s_bd, s_fg,
            pad_x=10.0 * u, pad_y=4.5 * u, radius=7.0 * u, border_w=1.1 * u, family="Monospace",
        )

    # Two Equal Side-by-Side Coin Columns
    col_gap = 12.0 * u
    col_w = (iw - col_gap) / 2.0
    col_y = cy + 52.0 * u
    col_h = card_h - 52.0 * u - 30.0 * u
    ordered = [multi.coins[k] for k in ("maple", "buffalo") if k in multi.coins]
    if not ordered:
        ordered = list(multi.coins.values())[:2]

    for idx, snap in enumerate(ordered[:2]):
        _render_coin_column(
            cr,
            col_x=ix + idx * (col_w + col_gap),
            col_y=col_y,
            col_w=col_w,
            col_h=col_h,
            snap=snap,
            state=mstate.get(snap.coin_key),
            config=config,
            now_ts=now_ts,
            u=u,
        )

    # Unified Footer Strip
    fy = cy + card_h - 21.0 * u
    parts = []
    for snap in ordered[:2]:
        cgi_s = "ERR" if not snap.cgi.ok else ("IN" if snap.cgi.in_stock else "OUT")
        bra_s = "ERR" if not snap.bra.ok else ("IN" if snap.bra.in_stock else "OUT")
        lbl = "Maple" if snap.coin_key == "maple" else "Buffalo"
        parts.append(f"{lbl}[CGI:{cgi_s} BRA:{bra_s}]")
    _draw_text(
        cr,
        " · ".join(parts) + f"  |  {mode_label}",
        ix,
        fy,
        9.0 * u,
        (0.50, 0.66, 0.57, 0.95),
        family="Monospace",
    )
    _draw_text(
        cr,
        f"Updated {_format_et(multi.timestamp_epoch)}",
        ir,
        fy,
        9.0 * u,
        (0.50, 0.66, 0.57, 0.95),
        family="Monospace",
        align_right=True,
    )

    return (int(round(cx)), int(round(cy)), int(round(card_w)), int(round(card_h)))


def update_desktop_background(
    snap: ScanSnapshot | MultiScanSnapshot,
    state: MonitorState | MultiMonitorState,
    config: PulseConfig,
    mode_label: str = "STANDARD",
    backup_path: Path | None = None,
    output_dir: Path | None = None,
) -> dict[str, Path]:
    """Composite single- or dual-coin HUD onto the user's wallpaper(s) and update GNOME background."""
    settings = _gnome_bg_settings()
    fallback_color = settings.get_string("primary-color") or "#0b1014"

    orig = sync_original_wallpaper_backup(
        get_current_uris=lambda: {
            "picture_uri": settings.get_string("picture-uri"),
            "picture_uri_dark": settings.get_string("picture-uri-dark"),
        },
        backup_path=backup_path,
    )

    out_root = output_dir or default_wallpaper_dir()
    dark_out = out_root / "wallpaper-dark.png"
    light_out = out_root / "wallpaper-light.png"
    written: dict[str, Path] = {}

    dark_src = orig.get("picture_uri_dark") or orig.get("picture_uri") or ""
    light_src = orig.get("picture_uri") or orig.get("picture_uri_dark") or ""

    def _draw_on(surf) -> None:
        if isinstance(snap, MultiScanSnapshot) and isinstance(state, MultiMonitorState):
            render_multi_hud_on_surface(surf, snap, state, config, mode_label=mode_label)
        else:
            assert isinstance(snap, ScanSnapshot) and isinstance(state, MonitorState)
            render_hud_on_surface(surf, snap, state, config, mode_label=mode_label)

    dark_surf = _load_base_surface(dark_src, fallback_color=fallback_color)
    try:
        _draw_on(dark_surf)
        _write_surface_png_atomic(dark_surf, dark_out)
    finally:
        try:
            dark_surf.finish()
        except Exception:
            pass
    written["dark"] = dark_out

    if light_src == dark_src:
        light_target_uri = dark_out.as_uri()
    else:
        light_surf = _load_base_surface(light_src, fallback_color=fallback_color)
        try:
            _draw_on(light_surf)
            _write_surface_png_atomic(light_surf, light_out)
        finally:
            try:
                light_surf.finish()
            except Exception:
                pass
        written["light"] = light_out
        light_target_uri = light_out.as_uri()

    dark_target_uri = dark_out.as_uri()
    if settings.get_string("picture-uri-dark") != dark_target_uri:
        settings.set_string("picture-uri-dark", dark_target_uri)
    if settings.get_string("picture-uri") != light_target_uri:
        settings.set_string("picture-uri", light_target_uri)

    return written

"""Native GTK4 + Libadwaita floating desktop widget for Maple Pulse."""

from __future__ import annotations

from datetime import datetime, timezone
import math
import threading
import time
from zoneinfo import ZoneInfo

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from . import APP_ID, __version__
from .chart import draw_14d_price_chart
from .models import AlertEvent, DailyPricePoint, PulseConfig, ScanSnapshot, compute_spread
from .monitor import (
    ET_ZONE,
    MonitorState,
    evaluate_transition,
    format_spread_summary,
    is_in_drip_watch,
    recommended_interval,
)
from .notifier import Notifier
from .scanner import scan_once

WIDGET_CSS = """
window.maple-window {
    background-color: #090c0b;
    color: #e6f2ec;
}
headerbar.maple-header {
    background-color: #0d1310;
    border-bottom: 1px solid #1c2c23;
    min-height: 44px;
}
.maple-title {
    font-weight: 800;
    font-size: 14px;
    color: #f5d061;
    letter-spacing: 0.4px;
}
.maple-subtitle {
    font-size: 11px;
    color: #7d9b8b;
}
.card-box {
    background-color: #101714;
    border: 1px solid #1e3127;
    border-radius: 12px;
    padding: 12px 14px;
}
.hero-instock {
    background-color: #0b2418;
    border: 1px solid #10b981;
    border-radius: 12px;
    padding: 12px 14px;
}
.hero-oos {
    background-color: #161510;
    border: 1px solid #3c341d;
    border-radius: 12px;
    padding: 12px 14px;
}
.hero-drip {
    background-color: #24190a;
    border: 1px solid #f59e0b;
    border-radius: 12px;
    padding: 12px 14px;
}
.hero-error {
    background-color: #241013;
    border: 1px solid #ef4444;
    border-radius: 12px;
    padding: 12px 14px;
}
.status-pill-in {
    background-color: #059669;
    color: #ffffff;
    font-weight: 800;
    font-size: 12px;
    border-radius: 999px;
    padding: 4px 10px;
}
.status-pill-oos {
    background-color: #374151;
    color: #d1d5db;
    font-weight: 700;
    font-size: 12px;
    border-radius: 999px;
    padding: 4px 10px;
}
.status-pill-drip {
    background-color: #d97706;
    color: #111827;
    font-weight: 800;
    font-size: 12px;
    border-radius: 999px;
    padding: 4px 10px;
}
.metric-label {
    font-size: 10px;
    font-weight: 700;
    color: #7ea08e;
    letter-spacing: 0.7px;
}
.metric-value {
    font-size: 23px;
    font-weight: 800;
    color: #f3faf6;
    font-variant-numeric: tabular-nums;
}
.metric-value-gold {
    font-size: 23px;
    font-weight: 800;
    color: #fbbf24;
    font-variant-numeric: tabular-nums;
}
.metric-sub {
    font-size: 11px;
    color: #88a797;
    font-variant-numeric: tabular-nums;
}
.change-up {
    font-size: 11px;
    font-weight: 700;
    color: #34d399;
    font-variant-numeric: tabular-nums;
}
.change-down {
    font-size: 11px;
    font-weight: 700;
    color: #f87171;
    font-variant-numeric: tabular-nums;
}
.verdict-row-label {
    font-size: 12px;
    font-weight: 600;
    color: #b7d1c3;
}
.verdict-below {
    background-color: #064e3b;
    border: 1px solid #10b981;
    color: #6ee7b7;
    font-weight: 800;
    font-size: 12px;
    border-radius: 8px;
    padding: 4px 10px;
    font-variant-numeric: tabular-nums;
}
.verdict-above {
    background-color: #452707;
    border: 1px solid #f59e0b;
    color: #fcd34d;
    font-weight: 800;
    font-size: 12px;
    border-radius: 8px;
    padding: 4px 10px;
    font-variant-numeric: tabular-nums;
}
.verdict-at {
    background-color: #1f2937;
    border: 1px solid #6b7280;
    color: #e5e7eb;
    font-weight: 800;
    font-size: 12px;
    border-radius: 8px;
    padding: 4px 10px;
    font-variant-numeric: tabular-nums;
}
.tier-btn {
    font-size: 11px;
    font-weight: 700;
    padding: 2px 9px;
    min-height: 24px;
    border-radius: 6px;
}
.cta-primary {
    background-color: #d97706;
    color: #0b0f0d;
    font-weight: 800;
    border-radius: 8px;
}
.cta-primary-live {
    background-color: #10b981;
    color: #052e16;
    font-weight: 800;
    border-radius: 8px;
}
.footer-text {
    font-size: 11px;
    color: #6d8c7c;
    font-variant-numeric: tabular-nums;
}
.cadence-pill {
    background-color: #13211b;
    border: 1px solid #233f31;
    color: #8fd3b3;
    font-size: 10px;
    font-weight: 700;
    border-radius: 6px;
    padding: 2px 7px;
}
"""


def _format_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    hrs, rem = divmod(sec, 3600)
    mins = rem // 60
    if hrs > 0:
        return f"{hrs}h {mins}m"
    if mins > 0:
        return f"{mins}m"
    return f"{sec}s"


def _format_et_time(epoch: float, with_seconds: bool = False) -> str:
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone(ET_ZONE)
    fmt = "%-I:%M:%S %p ET" if with_seconds else "%-I:%M %p ET"
    return dt.strftime(fmt)


class SpreadGauge(Gtk.DrawingArea):
    """Center-zero visual bar comparing Sticker and Net cost against 1 oz Gold Spot."""

    def __init__(self) -> None:
        super().__init__()
        self.set_content_height(38)
        self.set_hexpand(True)
        self._sticker_pct: float | None = None
        self._net_pct: float | None = None
        self._prev_sticker_pct: float | None = None
        self._show_net: bool = True
        self.set_draw_func(self._on_draw)

    def set_values(
        self,
        sticker_pct: float | None,
        net_pct: float | None,
        show_net: bool = True,
        prev_sticker_pct: float | None = None,
    ) -> None:
        self._sticker_pct = sticker_pct
        self._net_pct = net_pct
        self._prev_sticker_pct = prev_sticker_pct
        self._show_net = show_net
        self.queue_draw()

    def _pct_to_x(self, pct: float, left: float, width: float, span: float = 5.0) -> float:
        clamped = max(-span, min(span, pct))
        return left + ((clamped + span) / (2.0 * span)) * width

    def _on_draw(self, _area, cr, width: int, height: int) -> None:
        pad_x = 10.0
        track_w = max(20.0, width - 2 * pad_x)
        bar_y = 14.0
        bar_h = 10.0
        mid_x = pad_x + track_w / 2.0

        # Background halves: left = BELOW SPOT (emerald tint), right = ABOVE SPOT (amber tint)
        cr.set_source_rgba(0.06, 0.25, 0.17, 0.85)
        cr.rectangle(pad_x, bar_y, track_w / 2.0, bar_h)
        cr.fill()

        cr.set_source_rgba(0.30, 0.18, 0.05, 0.85)
        cr.rectangle(mid_x, bar_y, track_w / 2.0, bar_h)
        cr.fill()

        # Subtle outline
        cr.set_source_rgba(0.18, 0.30, 0.24, 0.9)
        cr.set_line_width(1.0)
        cr.rectangle(pad_x, bar_y, track_w, bar_h)
        cr.stroke()

        # Center SPOT hairline
        cr.set_source_rgba(0.95, 0.97, 0.96, 0.9)
        cr.set_line_width(1.5)
        cr.move_to(mid_x, bar_y - 4.0)
        cr.line_to(mid_x, bar_y + bar_h + 4.0)
        cr.stroke()

        # Axis labels
        cr.select_font_face("Sans", 0, 1)
        cr.set_font_size(9.5)
        cr.set_source_rgba(0.43, 0.90, 0.72, 0.85)
        cr.move_to(pad_x, 10.0)
        cr.show_text("BELOW SPOT (-5%)")

        cr.set_source_rgba(0.90, 0.94, 0.92, 0.75)
        cr.move_to(mid_x - 13.0, 10.0)
        cr.show_text("SPOT")

        cr.set_source_rgba(0.98, 0.80, 0.35, 0.85)
        cr.move_to(pad_x + track_w - 92.0, 10.0)
        cr.show_text("ABOVE SPOT (+5%)")

        if self._sticker_pct is not None:
            sx = self._pct_to_x(self._sticker_pct, pad_x, track_w)
            nx = (
                self._pct_to_x(self._net_pct, pad_x, track_w)
                if (self._show_net and self._net_pct is not None)
                else None
            )

            # Previous match ghost marker on sticker spread
            if self._prev_sticker_pct is not None and abs(self._prev_sticker_pct - self._sticker_pct) >= 0.01:
                px_prev = self._pct_to_x(self._prev_sticker_pct, pad_x, track_w)
                cr.set_source_rgba(0.85, 0.90, 0.87, 0.40)
                cr.set_line_width(1.4)
                cr.move_to(px_prev, bar_y + bar_h / 2.0)
                cr.line_to(sx, bar_y + bar_h / 2.0)
                cr.stroke()
                cr.arc(px_prev, bar_y + bar_h / 2.0, 4.0, 0, 2 * math.pi)
                cr.set_source_rgba(0.92, 0.95, 0.93, 0.55)
                cr.set_line_width(1.3)
                cr.stroke()

            # Connecting bar between Net and Sticker to visualize reward shift
            if nx is not None:
                cr.set_source_rgba(0.45, 0.85, 0.70, 0.55)
                cr.set_line_width(3.0)
                cr.move_to(nx, bar_y + bar_h / 2.0)
                cr.line_to(sx, bar_y + bar_h / 2.0)
                cr.stroke()

            # Sticker marker (amber if >0 else emerald)
            if self._sticker_pct > 0.005:
                cr.set_source_rgba(0.98, 0.75, 0.14, 1.0)
            else:
                cr.set_source_rgba(0.06, 0.73, 0.51, 1.0)
            cr.arc(sx, bar_y + bar_h / 2.0, 5.5, 0, 2 * math.pi)
            cr.fill()

            # Net marker
            if nx is not None:
                if self._net_pct is not None and self._net_pct <= 0.005:
                    cr.set_source_rgba(0.20, 0.90, 0.62, 1.0)
                else:
                    cr.set_source_rgba(0.96, 0.62, 0.05, 1.0)
                cr.arc(nx, bar_y + bar_h / 2.0, 5.5, 0, 2 * math.pi)
                cr.fill()
                cr.set_source_rgba(0.04, 0.08, 0.06, 1.0)
                cr.set_line_width(1.2)
                cr.arc(nx, bar_y + bar_h / 2.0, 5.5, 0, 2 * math.pi)
                cr.stroke()


class DailyPriceChart(Gtk.DrawingArea):
    """GTK4 Cairo drawing area rendering the 14-day daily Maple Leaf price chart."""

    def __init__(self) -> None:
        super().__init__()
        self.set_content_height(152)
        self.set_hexpand(True)
        self._points: list[DailyPricePoint] = []
        self.set_draw_func(self._on_draw)

    def set_points(self, points: list[DailyPricePoint]) -> None:
        self._points = list(points)
        self.queue_draw()

    def _on_draw(self, _area, cr, width: int, height: int) -> None:
        draw_14d_price_chart(cr, 2.0, 2.0, max(40.0, width - 4.0), max(60.0, height - 4.0), self._points, u=1.0)


class MaplePulseWindow(Adw.ApplicationWindow):
    """Compact dark bullion HUD window for Maple Pulse."""

    def __init__(self, app: "MaplePulseApp") -> None:
        super().__init__(application=app, title="Maple Pulse")
        self._app = app
        self.add_css_class("maple-window")
        self.set_default_size(465, 725)
        self.set_resizable(True)
        if app.background:
            self.set_hide_on_close(True)

        self._build_ui()

    def _build_ui(self) -> None:
        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        # HeaderBar
        header = Adw.HeaderBar()
        header.add_css_class("maple-header")

        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        title_box.set_valign(Gtk.Align.CENTER)
        title_lbl = Gtk.Label(label="MAPLE PULSE")
        title_lbl.add_css_class("maple-title")
        sub_lbl = Gtk.Label(label=f"2027 1 oz Gold Maple · #{self._app.config.sku}")
        sub_lbl.add_css_class("maple-subtitle")
        title_box.append(title_lbl)
        title_box.append(sub_lbl)
        header.set_title_widget(title_box)

        # Left header button: Sound toggle
        self._sound_btn = Gtk.ToggleButton()
        self._sound_btn.set_active(self._app.config.sound_enabled)
        self._sound_btn.set_tooltip_text("Toggle alert chime")
        self._sync_sound_icon()
        self._sound_btn.connect("toggled", self._on_sound_toggled)
        header.pack_start(self._sound_btn)

        # Right header buttons: Scan Now, Menu popover
        self._scan_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        self._scan_btn.set_tooltip_text("Scan stock & spot price now")
        self._scan_btn.connect("clicked", lambda _b: self._app.trigger_scan())
        header.pack_end(self._scan_btn)

        self._spinner = Gtk.Spinner()
        self._spinner.set_visible(False)
        header.pack_end(self._spinner)

        # Settings & Actions Popover
        menu_btn = Gtk.MenuButton()
        menu_btn.set_icon_name("open-menu-symbolic")
        menu_btn.set_tooltip_text("Settings & Alerts")
        menu_btn.set_popover(self._build_settings_popover())
        header.pack_end(menu_btn)

        toolbar_view.add_top_bar(header)

        # Scrollable main content for small screens
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        toolbar_view.set_content(scroll)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.set_margin_top(12)
        root.set_margin_bottom(12)
        root.set_margin_start(14)
        root.set_margin_end(14)
        scroll.set_child(root)

        # 1. Hero Stock Status Card
        self._hero_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._hero_card.add_css_class("hero-oos")
        root.append(self._hero_card)

        hero_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._status_pill = Gtk.Label(label="● SCANNING...")
        self._status_pill.add_css_class("status-pill-oos")
        self._status_pill.set_halign(Gtk.Align.START)
        hero_top.append(self._status_pill)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        hero_top.append(spacer)

        self._cadence_pill = Gtk.Label(label="STANDARD")
        self._cadence_pill.add_css_class("cadence-pill")
        hero_top.append(self._cadence_pill)
        self._hero_card.append(hero_top)

        self._hero_detail = Gtk.Label(label="Checking Costco stock & XAU/USD gold spot…")
        self._hero_detail.set_xalign(0.0)
        self._hero_detail.set_wrap(True)
        self._hero_detail.add_css_class("metric-sub")
        self._hero_card.append(self._hero_detail)

        cta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._open_costco_btn = Gtk.Button(label="Open Costco 4201073060 ↗")
        self._open_costco_btn.set_hexpand(True)
        self._open_costco_btn.add_css_class("cta-primary")
        self._open_costco_btn.connect(
            "clicked", lambda _b: self._app.open_url(self._app.config.product_url)
        )
        cta_row.append(self._open_costco_btn)

        search_btn = Gtk.Button(label="Search ↗")
        search_btn.set_tooltip_text("Fallback Costco search (if SKU temporarily delisted)")
        search_btn.connect("clicked", lambda _b: self._app.open_url(self._app.config.search_url))
        cta_row.append(search_btn)
        self._hero_card.append(cta_row)

        # 2. Side-by-Side Spot & Maple Price Cards
        price_grid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        price_grid.set_homogeneous(True)
        root.append(price_grid)

        spot_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        spot_card.add_css_class("card-box")
        spot_lbl = Gtk.Label(label="GOLD SPOT (1 OZ XAU)")
        spot_lbl.set_xalign(0.0)
        spot_lbl.add_css_class("metric-label")
        self._spot_price_lbl = Gtk.Label(label="—")
        self._spot_price_lbl.set_xalign(0.0)
        self._spot_price_lbl.add_css_class("metric-value")
        self._spot_sub_lbl = Gtk.Label(label="Waiting for feed")
        self._spot_sub_lbl.set_xalign(0.0)
        self._spot_sub_lbl.add_css_class("metric-sub")
        spot_card.append(spot_lbl)
        spot_card.append(self._spot_price_lbl)
        spot_card.append(self._spot_sub_lbl)
        price_grid.append(spot_card)

        maple_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        maple_card.add_css_class("card-box")
        self._maple_card_title = Gtk.Label(label="COSTCO MAPLE PRICE")
        self._maple_card_title.set_xalign(0.0)
        self._maple_card_title.add_css_class("metric-label")
        self._maple_price_lbl = Gtk.Label(label="—")
        self._maple_price_lbl.set_xalign(0.0)
        self._maple_price_lbl.add_css_class("metric-value-gold")
        self._maple_net_sub_lbl = Gtk.Label(label="Net after rewards: —")
        self._maple_net_sub_lbl.set_xalign(0.0)
        self._maple_net_sub_lbl.add_css_class("metric-sub")
        maple_card.append(self._maple_card_title)
        maple_card.append(self._maple_price_lbl)
        maple_card.append(self._maple_net_sub_lbl)
        price_grid.append(maple_card)

        # 3. Dedicated ABOVE vs. BELOW SPOT Verdict Card
        verdict_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        verdict_card.add_css_class("card-box")
        root.append(verdict_card)

        verdict_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        v_title = Gtk.Label(label="MAPLE VS. GOLD SPOT")
        v_title.set_xalign(0.0)
        v_title.set_hexpand(True)
        v_title.add_css_class("metric-label")
        verdict_hdr.append(v_title)

        # Rewards preset selector pills (0% | 2% | 4%)
        tier_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._tier_buttons: dict[float, Gtk.ToggleButton] = {}
        first_btn: Gtk.ToggleButton | None = None
        for pct, label in [(0.0, "0%"), (2.0, "2%"), (4.0, "4% Exec+Card")]:
            btn = Gtk.ToggleButton(label=label)
            btn.add_css_class("tier-btn")
            if first_btn is not None:
                btn.set_group(first_btn)
            else:
                first_btn = btn
            if abs(self._app.config.rewards_pct - pct) < 0.05:
                btn.set_active(True)
            btn.connect("toggled", self._on_tier_toggled, pct)
            tier_box.append(btn)
            self._tier_buttons[pct] = btn
        verdict_hdr.append(tier_box)
        verdict_card.append(verdict_hdr)

        # Row 1: Sticker Price vs. Spot
        sticker_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        s_lbl = Gtk.Label(label="Sticker vs. Spot")
        s_lbl.set_xalign(0.0)
        s_lbl.set_hexpand(True)
        s_lbl.add_css_class("verdict-row-label")
        self._sticker_verdict_lbl = Gtk.Label(label="—")
        self._sticker_verdict_lbl.add_css_class("verdict-at")
        sticker_row.append(s_lbl)
        sticker_row.append(self._sticker_verdict_lbl)
        verdict_card.append(sticker_row)

        # Row 2: Net Price vs. Spot
        net_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._net_row_lbl = Gtk.Label(label=f"Net ({self._app.config.rewards_pct:g}% rewards) vs. Spot")
        self._net_row_lbl.set_xalign(0.0)
        self._net_row_lbl.set_hexpand(True)
        self._net_row_lbl.add_css_class("verdict-row-label")
        self._net_verdict_lbl = Gtk.Label(label="—")
        self._net_verdict_lbl.add_css_class("verdict-at")
        net_row.append(self._net_row_lbl)
        net_row.append(self._net_verdict_lbl)
        verdict_card.append(net_row)

        verdict_card.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        # Row 3: Maple Price Change vs. Previous Data Match / Drop
        price_trend_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._price_trend_row_lbl = Gtk.Label(label="Price vs. Prev Match")
        self._price_trend_row_lbl.set_xalign(0.0)
        self._price_trend_row_lbl.set_hexpand(True)
        self._price_trend_row_lbl.add_css_class("verdict-row-label")
        self._price_trend_verdict_lbl = Gtk.Label(label="—")
        self._price_trend_verdict_lbl.add_css_class("verdict-at")
        price_trend_row.append(self._price_trend_row_lbl)
        price_trend_row.append(self._price_trend_verdict_lbl)
        verdict_card.append(price_trend_row)

        # Row 4: Distance to Spot vs. Previous Data Match
        spot_gap_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._spot_gap_row_lbl = Gtk.Label(label="Spot Gap vs. Prev Match")
        self._spot_gap_row_lbl.set_xalign(0.0)
        self._spot_gap_row_lbl.set_hexpand(True)
        self._spot_gap_row_lbl.add_css_class("verdict-row-label")
        self._spot_gap_verdict_lbl = Gtk.Label(label="—")
        self._spot_gap_verdict_lbl.add_css_class("verdict-at")
        spot_gap_row.append(self._spot_gap_row_lbl)
        spot_gap_row.append(self._spot_gap_verdict_lbl)
        verdict_card.append(spot_gap_row)

        # Visual spread gauge
        self._gauge = SpreadGauge()
        verdict_card.append(self._gauge)

        # 3b. 14-Day Daily Maple Price Graph Card
        chart_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        chart_card.add_css_class("card-box")
        self._daily_chart = DailyPriceChart()
        chart_card.append(self._daily_chart)
        root.append(chart_card)

        # 4. Footer telemetry strip
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._sources_lbl = Gtk.Label(label="Sources: CGI · BRA")
        self._sources_lbl.set_xalign(0.0)
        self._sources_lbl.set_hexpand(True)
        self._sources_lbl.add_css_class("footer-text")
        footer.append(self._sources_lbl)

        self._countdown_lbl = Gtk.Label(label="Next scan: —")
        self._countdown_lbl.set_xalign(1.0)
        self._countdown_lbl.add_css_class("footer-text")
        footer.append(self._countdown_lbl)
        root.append(footer)

    def _build_settings_popover(self) -> Gtk.Popover:
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        pop.set_child(box)

        # Sales Tax % spinner
        tax_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        tax_lbl = Gtk.Label(label="State Sales Tax (%)")
        tax_lbl.set_xalign(0.0)
        tax_lbl.set_hexpand(True)
        tax_adj = Gtk.Adjustment(
            value=self._app.config.tax_pct,
            lower=0.0,
            upper=15.0,
            step_increment=0.25,
            page_increment=1.0,
        )
        tax_spin = Gtk.SpinButton(adjustment=tax_adj, climb_rate=0.25, digits=2)
        tax_spin.connect("value-changed", self._on_tax_changed)
        tax_row.append(tax_lbl)
        tax_row.append(tax_spin)
        box.append(tax_row)

        # Below-spot notification switch
        bs_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        bs_lbl = Gtk.Label(label="Notify when Net flips Below Spot")
        bs_lbl.set_xalign(0.0)
        bs_lbl.set_hexpand(True)
        bs_sw = Gtk.Switch()
        bs_sw.set_active(self._app.config.notify_below_spot)
        bs_sw.set_valign(Gtk.Align.CENTER)
        bs_sw.connect("notify::active", self._on_notify_below_toggled)
        bs_row.append(bs_lbl)
        bs_row.append(bs_sw)
        box.append(bs_row)

        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        test_btn = Gtk.Button(label="Send Test Restock Notification")
        test_btn.connect("clicked", lambda _b: (pop.popdown(), self._app.send_test_alert()))
        box.append(test_btn)

        quit_label = "Quit Background Scanner" if self._app.background else "Quit Maple Pulse"
        quit_btn = Gtk.Button(label=quit_label)
        quit_btn.add_css_class("destructive-action")
        quit_btn.connect("clicked", lambda _b: (pop.popdown(), self._app.quit()))
        box.append(quit_btn)

        return pop

    def _sync_sound_icon(self) -> None:
        icon = (
            "audio-volume-high-symbolic"
            if self._app.config.sound_enabled
            else "audio-volume-muted-symbolic"
        )
        self._sound_btn.set_icon_name(icon)

    def _on_sound_toggled(self, btn: Gtk.ToggleButton) -> None:
        self._app.config.sound_enabled = btn.get_active()
        self._sync_sound_icon()
        self._app.config.save()

    def _on_tier_toggled(self, btn: Gtk.ToggleButton, pct: float) -> None:
        if not btn.get_active():
            return
        self._app.config.rewards_pct = pct
        self._app.config.save()
        self._app.refresh_spread_view()

    def _on_tax_changed(self, spin: Gtk.SpinButton) -> None:
        self._app.config.tax_pct = round(spin.get_value(), 2)
        self._app.config.save()
        self._app.refresh_spread_view()

    def _on_notify_below_toggled(self, sw: Gtk.Switch, _pspec) -> None:
        self._app.config.notify_below_spot = sw.get_active()
        self._app.config.save()

    def set_scanning(self, scanning: bool) -> None:
        self._scan_btn.set_sensitive(not scanning)
        self._spinner.set_visible(scanning)
        if scanning:
            self._spinner.start()
        else:
            self._spinner.stop()

    def set_countdown(self, remaining_sec: int, mode_label: str, last_checked_epoch: float | None) -> None:
        self._cadence_pill.set_label(mode_label)
        if last_checked_epoch is not None:
            ts = _format_et_time(last_checked_epoch, with_seconds=True)
            self._countdown_lbl.set_label(f"{ts} · Next {max(0, remaining_sec)}s")
        else:
            self._countdown_lbl.set_label(f"Next scan in {max(0, remaining_sec)}s")

    @staticmethod
    def _set_verdict_style(lbl: Gtk.Label, status: str) -> None:
        for cls in ("verdict-below", "verdict-above", "verdict-at"):
            lbl.remove_css_class(cls)
        if status == "BELOW SPOT":
            lbl.add_css_class("verdict-below")
        elif status == "ABOVE SPOT":
            lbl.add_css_class("verdict-above")
        else:
            lbl.add_css_class("verdict-at")

    def render_snapshot(self, snap: ScanSnapshot, state: MonitorState, config: PulseConfig) -> None:
        # Hero status card styling
        for cls in ("hero-instock", "hero-oos", "hero-drip", "hero-error"):
            self._hero_card.remove_css_class(cls)
        for cls in ("status-pill-in", "status-pill-oos", "status-pill-drip"):
            self._status_pill.remove_css_class(cls)
        for cls in ("cta-primary", "cta-primary-live"):
            self._open_costco_btn.remove_css_class(cls)

        drip_active, drip_rem = is_in_drip_watch(time.time(), state, config)

        if snap.error:
            self._hero_card.add_css_class("hero-error")
            self._status_pill.add_css_class("status-pill-oos")
            self._status_pill.set_label("⚠ FEED ERROR")
            self._hero_detail.set_label(snap.error)
            self._open_costco_btn.add_css_class("cta-primary")
        elif snap.in_stock:
            self._hero_card.add_css_class("hero-instock")
            self._status_pill.add_css_class("status-pill-in")
            self._status_pill.set_label("● IN STOCK ON COSTCO.COM")
            self._open_costco_btn.add_css_class("cta-primary-live")
            if snap.in_stock_since_epoch:
                dur = _format_duration(time.time() - snap.in_stock_since_epoch)
                since_str = _format_et_time(snap.in_stock_since_epoch)
                self._hero_detail.set_label(f"Open for {dur} · since {since_str} (median sellout 12–13m)")
            else:
                self._hero_detail.set_label("Live inventory detected on Costco.com — act quickly!")
        elif drip_active:
            mins_left = max(1, math.ceil(drip_rem / 60))
            self._hero_card.add_css_class("hero-drip")
            self._status_pill.add_css_class("status-pill-drip")
            self._status_pill.set_label(f"⚡ DRIP WATCH ({mins_left}m LEFT)")
            self._open_costco_btn.add_css_class("cta-primary")
            self._hero_detail.set_label(
                "Recently sold out — scanning every 30s for 10–20 min cart-expiration drips."
            )
        else:
            self._hero_card.add_css_class("hero-oos")
            self._status_pill.add_css_class("status-pill-oos")
            self._status_pill.set_label("○ OUT OF STOCK")
            self._open_costco_btn.add_css_class("cta-primary")
            if snap.last_drop_summary:
                self._hero_detail.set_label(f"Last restock: {snap.last_drop_summary}")
            else:
                self._hero_detail.set_label("Waiting for next Costco.com drop (peak 11 AM–2 PM ET).")

        # Spot price card
        if snap.spot_price is not None:
            self._spot_price_lbl.set_label(f"${snap.spot_price:,.2f}")
            for cls in ("metric-sub", "change-up", "change-down"):
                self._spot_sub_lbl.remove_css_class(cls)
            if snap.spot_change_pct is not None:
                arrow = "▲" if snap.spot_change_pct >= 0 else "▼"
                self._spot_sub_lbl.add_css_class(
                    "change-up" if snap.spot_change_pct >= 0 else "change-down"
                )
                self._spot_sub_lbl.set_label(
                    f"{arrow} {abs(snap.spot_change_pct):.2f}% today · {snap.spot_source.split()[0]}"
                )
            else:
                self._spot_sub_lbl.add_css_class("metric-sub")
                self._spot_sub_lbl.set_label(snap.spot_source or "Live Spot")
        else:
            self._spot_price_lbl.set_label("—")
            self._spot_sub_lbl.set_label("Spot unavailable")

        # Maple price card
        self._maple_card_title.set_label(
            "COSTCO PRICE (LIVE)" if snap.price_is_live else "LAST LISTED PRICE"
        )
        if snap.maple_price is not None:
            self._maple_price_lbl.set_label(f"${snap.maple_price:,.2f}")
        else:
            self._maple_price_lbl.set_label("—")

        # Spread verdicts (Sticker & Net)
        tax_suffix = f" + {config.tax_pct:g}% tax" if config.tax_pct > 0 else ""
        self._net_row_lbl.set_label(f"Net ({config.rewards_pct:g}% back{tax_suffix}) vs. Spot")

        if snap.spread is not None:
            sp = snap.spread
            self._maple_net_sub_lbl.set_label(
                f"Net ({config.rewards_pct:g}%): ${sp.net_price:,.2f}"
            )
            s_arrow = "▲" if sp.sticker_delta > 0.005 else ("▼" if sp.sticker_delta < -0.005 else "●")
            s_sign = "+" if sp.sticker_delta >= 0 else "-"
            self._sticker_verdict_lbl.set_label(
                f"{s_arrow} {sp.sticker_status}  {s_sign}${abs(sp.sticker_delta):,.2f} ({s_sign}{abs(sp.sticker_pct):.2f}%)"
            )
            self._set_verdict_style(self._sticker_verdict_lbl, sp.sticker_status)

            n_arrow = "▲" if sp.net_delta > 0.005 else ("▼" if sp.net_delta < -0.005 else "●")
            n_sign = "+" if sp.net_delta >= 0 else "-"
            self._net_verdict_lbl.set_label(
                f"{n_arrow} {sp.net_status}  {n_sign}${abs(sp.net_delta):,.2f} ({n_sign}{abs(sp.net_pct):.2f}%)"
            )
            self._set_verdict_style(self._net_verdict_lbl, sp.net_status)
            prev_sp = snap.trend.prev_sticker_pct if snap.trend else None
            self._gauge.set_values(
                sticker_pct=sp.sticker_pct,
                net_pct=sp.net_pct,
                show_net=(config.rewards_pct > 0 or config.tax_pct > 0),
                prev_sticker_pct=prev_sp,
            )
        else:
            self._maple_net_sub_lbl.set_label("Net after rewards: —")
            self._sticker_verdict_lbl.set_label("—")
            self._net_verdict_lbl.set_label("—")
            self._set_verdict_style(self._sticker_verdict_lbl, "AT SPOT")
            self._set_verdict_style(self._net_verdict_lbl, "AT SPOT")
            self._gauge.set_values(None, None, False, None)

        # Price movement & Spot proximity rows
        tr = snap.trend
        if tr is not None and tr.prev_maple_price is not None:
            self._price_trend_row_lbl.set_label(f"Price vs. Prev (${tr.prev_maple_price:,.2f})")
        else:
            self._price_trend_row_lbl.set_label("Price vs. Prev Match")

        if tr is not None and tr.price_delta is not None and tr.price_pct is not None:
            if tr.price_direction == "DECREASED":
                self._price_trend_verdict_lbl.set_label(
                    f"▼ DECREASED  -${abs(tr.price_delta):,.2f} (-{abs(tr.price_pct):.2f}%)"
                )
                self._set_verdict_style(self._price_trend_verdict_lbl, "BELOW SPOT")
            elif tr.price_direction == "INCREASED":
                self._price_trend_verdict_lbl.set_label(
                    f"▲ INCREASED  +${abs(tr.price_delta):,.2f} (+{abs(tr.price_pct):.2f}%)"
                )
                self._set_verdict_style(self._price_trend_verdict_lbl, "ABOVE SPOT")
            else:
                self._price_trend_verdict_lbl.set_label("● UNCHANGED  $0.00 (0.00%)")
                self._set_verdict_style(self._price_trend_verdict_lbl, "AT SPOT")
        else:
            self._price_trend_verdict_lbl.set_label("● BASELINE RECORDED")
            self._set_verdict_style(self._price_trend_verdict_lbl, "AT SPOT")

        if tr is not None and tr.gap_delta_usd is not None and tr.gap_delta_pct_pts is not None:
            g_sgn = "+" if tr.gap_delta_usd >= 0 else "-"
            gp_sgn = "+" if tr.gap_delta_pct_pts >= 0 else "-"
            if tr.spot_convergence in ("CLOSER TO SPOT", "DEEPER BELOW SPOT"):
                lbl = "CLOSER TO SPOT" if tr.spot_convergence == "CLOSER TO SPOT" else "DEEPER BELOW"
                self._spot_gap_verdict_lbl.set_label(
                    f"▼ {lbl}  {g_sgn}${abs(tr.gap_delta_usd):,.2f} ({gp_sgn}{abs(tr.gap_delta_pct_pts):.2f}%)"
                )
                self._set_verdict_style(self._spot_gap_verdict_lbl, "BELOW SPOT")
            elif tr.spot_convergence == "FURTHER FROM SPOT":
                self._spot_gap_verdict_lbl.set_label(
                    f"▲ FURTHER  {g_sgn}${abs(tr.gap_delta_usd):,.2f} ({gp_sgn}{abs(tr.gap_delta_pct_pts):.2f}%)"
                )
                self._set_verdict_style(self._spot_gap_verdict_lbl, "ABOVE SPOT")
            else:
                self._spot_gap_verdict_lbl.set_label("● GAP STEADY  $0.00 (0.00%)")
                self._set_verdict_style(self._spot_gap_verdict_lbl, "AT SPOT")
        else:
            self._spot_gap_verdict_lbl.set_label("● AWAITING NEXT MATCH")
            self._set_verdict_style(self._spot_gap_verdict_lbl, "AT SPOT")

        # 14-Day Daily Maple Price Chart
        self._daily_chart.set_points(snap.daily_history_14d)

        # Sources telemetry footer
        cgi_tag = "ERR" if not snap.cgi.ok else ("IN" if snap.cgi.in_stock else "OUT")
        bra_tag = "ERR" if not snap.bra.ok else ("IN" if snap.bra.in_stock else "OUT")
        self._sources_lbl.set_label(f"CGI 30s: {cgi_tag} · BRA: {bra_tag}")


class MaplePulseApp(Adw.Application):
    """Single-instance GTK4/Libadwaita application with background polling support."""

    def __init__(
        self,
        config: PulseConfig,
        background: bool = False,
        start_hidden: bool = False,
    ) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.config = config
        self.background = background
        self._start_hidden = start_hidden
        self.state = MonitorState.load()
        self.notifier = Notifier(on_open_url=self.open_url)

        self._window: MaplePulseWindow | None = None
        self._latest_snapshot: ScanSnapshot | None = None
        self._scanning = False
        self._next_scan_epoch = 0.0
        self._mode_label = "STANDARD"
        self._tick_source_id: int | None = None
        self._first_activate = True

    def open_url(self, url: str) -> None:
        try:
            Gio.AppInfo.launch_default_for_uri(url, None)
        except Exception:
            pass

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)

        provider = Gtk.CssProvider()
        provider.load_from_string(WIDGET_CSS)
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display,
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

        quit_action = Gio.SimpleAction.new("quit-app", None)
        quit_action.connect("activate", lambda _a, _p: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit-app", ["<Control>q"])

        if self.background:
            self.hold()

        self._tick_source_id = GLib.timeout_add_seconds(1, self._on_second_tick)
        self.trigger_scan()

    def do_activate(self) -> None:
        if self._window is None:
            self._window = MaplePulseWindow(self)
            if self._latest_snapshot is not None:
                self._window.render_snapshot(self._latest_snapshot, self.state, self.config)

        if self._first_activate and self._start_hidden:
            self._first_activate = False
            return
        self._first_activate = False
        self._window.present()

    def do_shutdown(self) -> None:
        if self._tick_source_id is not None:
            GLib.source_remove(self._tick_source_id)
            self._tick_source_id = None
        Adw.Application.do_shutdown(self)

    def refresh_spread_view(self) -> None:
        if self._latest_snapshot is None:
            return
        snap = self._latest_snapshot
        if snap.maple_price is not None and snap.spot_price is not None:
            snap.spread = compute_spread(
                maple_price=snap.maple_price,
                spot_price=snap.spot_price,
                rewards_pct=self.config.rewards_pct,
                tax_pct=self.config.tax_pct,
            )
        if self._window is not None:
            self._window.render_snapshot(snap, self.state, self.config)

    def send_test_alert(self) -> None:
        body = (
            format_spread_summary(self._latest_snapshot, self.config)
            if self._latest_snapshot
            else "Desktop notification pipeline verified — ready for Costco restocks."
        )
        ev = AlertEvent(
            kind="test",
            title="🔔 Maple Pulse Test Alert (SKU 4201073060)",
            body=body,
            url=self.config.product_url,
        )
        self.notifier.send(ev, self.config, prefer_gi=True)

    def trigger_scan(self) -> None:
        if self._scanning:
            return
        self._scanning = True
        if self._window is not None:
            self._window.set_scanning(True)

        cfg_copy = PulseConfig(**self.config.__dict__)

        def _worker() -> None:
            snap = scan_once(cfg_copy)
            GLib.idle_add(self._on_scan_complete, snap)

        threading.Thread(target=_worker, daemon=True, name="maple-pulse-scan").start()

    def _on_scan_complete(self, snap: ScanSnapshot) -> bool:
        self._scanning = False
        self._latest_snapshot = snap

        events = evaluate_transition(snap, self.state, self.config)
        self.state.save()

        for ev in events:
            self.notifier.send(ev, self.config, prefer_gi=True)

        interval_sec, mode_label = recommended_interval(
            datetime.now(timezone.utc),
            self.state,
            self.config,
        )
        self._mode_label = mode_label
        self._next_scan_epoch = time.time() + interval_sec

        if self._window is not None:
            self._window.set_scanning(False)
            self._window.render_snapshot(snap, self.state, self.config)
            self._window.set_countdown(interval_sec, mode_label, snap.timestamp_epoch)

        return False

    def _on_second_tick(self) -> bool:
        now = time.time()
        if not self._scanning and self._next_scan_epoch > 0 and now >= self._next_scan_epoch:
            self.trigger_scan()
            return True
        if self._window is not None and self._next_scan_epoch > 0:
            rem = max(0, int(round(self._next_scan_epoch - now)))
            last_ts = self._latest_snapshot.timestamp_epoch if self._latest_snapshot else None
            self._window.set_countdown(rem, self._mode_label, last_ts)
        return True


def run_widget(
    config: PulseConfig,
    background: bool = False,
    start_hidden: bool = False,
) -> int:
    app = MaplePulseApp(config=config, background=background, start_hidden=start_hidden)
    return app.run(None)

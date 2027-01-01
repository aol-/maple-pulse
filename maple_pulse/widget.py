"""Native GTK4 + Libadwaita dual-coin desktop widget for Maple Leaf & American Buffalo."""

from __future__ import annotations

from datetime import datetime, timezone
import math
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from . import APP_ID, __version__
from .chart import draw_14d_price_chart
from .models import (
    COIN_TARGETS,
    AlertEvent,
    DailyPricePoint,
    MultiScanSnapshot,
    PulseConfig,
    ScanSnapshot,
    compute_spread,
    format_rewards_label,
)
from .monitor import (
    ET_ZONE,
    MonitorState,
    MultiMonitorState,
    evaluate_multi_transition,
    format_spread_summary,
    is_in_drip_watch,
    recommended_multi_interval,
)
from .notifier import Notifier
from .scanner import scan_all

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
.coin-col-instock {
    background-color: #0b1c14;
    border: 1px solid #10b981;
    border-radius: 12px;
    padding: 12px;
}
.coin-col-oos {
    background-color: #101714;
    border: 1px solid #1e3127;
    border-radius: 12px;
    padding: 12px;
}
.coin-col-drip {
    background-color: #1f1609;
    border: 1px solid #f59e0b;
    border-radius: 12px;
    padding: 12px;
}
.coin-col-error {
    background-color: #200f12;
    border: 1px solid #ef4444;
    border-radius: 12px;
    padding: 12px;
}
.status-pill-in {
    background-color: #059669;
    color: #ffffff;
    font-weight: 800;
    font-size: 11px;
    border-radius: 999px;
    padding: 3px 9px;
}
.status-pill-oos {
    background-color: #374151;
    color: #d1d5db;
    font-weight: 700;
    font-size: 11px;
    border-radius: 999px;
    padding: 3px 9px;
}
.status-pill-drip {
    background-color: #d97706;
    color: #111827;
    font-weight: 800;
    font-size: 11px;
    border-radius: 999px;
    padding: 3px 9px;
}
.metric-label {
    font-size: 10px;
    font-weight: 700;
    color: #7ea08e;
    letter-spacing: 0.6px;
}
.metric-value {
    font-size: 21px;
    font-weight: 800;
    color: #f3faf6;
    font-variant-numeric: tabular-nums;
}
.metric-value-gold {
    font-size: 22px;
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
    font-size: 11px;
    font-weight: 600;
    color: #b7d1c3;
}
.verdict-below {
    background-color: #064e3b;
    border: 1px solid #10b981;
    color: #6ee7b7;
    font-weight: 800;
    font-size: 11px;
    border-radius: 7px;
    padding: 3px 8px;
    font-variant-numeric: tabular-nums;
}
.verdict-above {
    background-color: #452707;
    border: 1px solid #f59e0b;
    color: #fcd34d;
    font-weight: 800;
    font-size: 11px;
    border-radius: 7px;
    padding: 3px 8px;
    font-variant-numeric: tabular-nums;
}
.verdict-at {
    background-color: #1f2937;
    border: 1px solid #6b7280;
    color: #e5e7eb;
    font-weight: 800;
    font-size: 11px;
    border-radius: 7px;
    padding: 3px 8px;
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
    def __init__(self) -> None:
        super().__init__()
        self.set_content_height(34)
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

    def _on_draw(self, _area, cr, width: int, _height: int) -> None:
        pad_x = 6.0
        track_w = max(20.0, width - 2 * pad_x)
        bar_y = 14.0
        bar_h = 9.0
        mid_x = pad_x + track_w / 2.0

        cr.set_source_rgba(0.06, 0.25, 0.17, 0.85)
        cr.rectangle(pad_x, bar_y, track_w / 2.0, bar_h)
        cr.fill()
        cr.set_source_rgba(0.30, 0.18, 0.05, 0.85)
        cr.rectangle(mid_x, bar_y, track_w / 2.0, bar_h)
        cr.fill()
        cr.set_source_rgba(0.18, 0.30, 0.24, 0.9)
        cr.set_line_width(1.0)
        cr.rectangle(pad_x, bar_y, track_w, bar_h)
        cr.stroke()

        cr.set_source_rgba(0.95, 0.97, 0.96, 0.9)
        cr.set_line_width(1.4)
        cr.move_to(mid_x, bar_y - 3.5)
        cr.line_to(mid_x, bar_y + bar_h + 3.5)
        cr.stroke()

        cr.select_font_face("Sans", 0, 1)
        cr.set_font_size(9.0)
        cr.set_source_rgba(0.43, 0.90, 0.72, 0.85)
        cr.move_to(pad_x, 10.0)
        cr.show_text("BELOW (-5%)")
        cr.set_source_rgba(0.90, 0.94, 0.92, 0.75)
        cr.move_to(mid_x - 12.0, 10.0)
        cr.show_text("SPOT")
        cr.set_source_rgba(0.98, 0.80, 0.35, 0.85)
        cr.move_to(pad_x + track_w - 62.0, 10.0)
        cr.show_text("ABOVE (+5%)")

        if self._sticker_pct is not None:
            sx = self._pct_to_x(self._sticker_pct, pad_x, track_w)
            nx = (
                self._pct_to_x(self._net_pct, pad_x, track_w)
                if (self._show_net and self._net_pct is not None)
                else None
            )
            if self._prev_sticker_pct is not None and abs(self._prev_sticker_pct - self._sticker_pct) >= 0.01:
                px_prev = self._pct_to_x(self._prev_sticker_pct, pad_x, track_w)
                cr.set_source_rgba(0.85, 0.90, 0.87, 0.40)
                cr.set_line_width(1.3)
                cr.move_to(px_prev, bar_y + bar_h / 2.0)
                cr.line_to(sx, bar_y + bar_h / 2.0)
                cr.stroke()
                cr.arc(px_prev, bar_y + bar_h / 2.0, 3.8, 0, 2 * math.pi)
                cr.set_source_rgba(0.92, 0.95, 0.93, 0.55)
                cr.stroke()
            if nx is not None:
                cr.set_source_rgba(0.45, 0.85, 0.70, 0.55)
                cr.set_line_width(2.6)
                cr.move_to(nx, bar_y + bar_h / 2.0)
                cr.line_to(sx, bar_y + bar_h / 2.0)
                cr.stroke()
            cr.set_source_rgba(*((0.98, 0.75, 0.14, 1.0) if self._sticker_pct > 0.005 else (0.06, 0.73, 0.51, 1.0)))
            cr.arc(sx, bar_y + bar_h / 2.0, 5.0, 0, 2 * math.pi)
            cr.fill()
            if nx is not None:
                cr.set_source_rgba(*((0.20, 0.90, 0.62, 1.0) if (self._net_pct or 0) <= 0.005 else (0.96, 0.62, 0.05, 1.0)))
                cr.arc(nx, bar_y + bar_h / 2.0, 5.0, 0, 2 * math.pi)
                cr.fill_preserve()
                cr.set_source_rgba(0.04, 0.08, 0.06, 1.0)
                cr.set_line_width(1.1)
                cr.stroke()


class DailyPriceChart(Gtk.DrawingArea):
    def __init__(self, title: str) -> None:
        super().__init__()
        self.set_content_height(152)
        self.set_hexpand(True)
        self._title = title
        self._points: list[DailyPricePoint] = []
        self._rewards_pct: float = 3.0
        self._tax_pct: float = 0.0
        self.set_draw_func(self._on_draw)

    def set_points(self, points: list[DailyPricePoint]) -> None:
        self._points = list(points)
        self.queue_draw()

    def set_series(
        self,
        points: list[DailyPricePoint],
        rewards_pct: float = 3.0,
        tax_pct: float = 0.0,
        title: str | None = None,
    ) -> None:
        self._points = list(points)
        self._rewards_pct = rewards_pct
        self._tax_pct = tax_pct
        if title is not None:
            self._title = title
        self.queue_draw()

    def _on_draw(self, _area, cr, width: int, height: int) -> None:
        draw_14d_price_chart(
            cr,
            2.0,
            2.0,
            max(40.0, width - 4.0),
            max(60.0, height - 4.0),
            self._points,
            u=1.0,
            title=self._title,
            compact=True,
            rewards_pct=self._rewards_pct,
            tax_pct=self._tax_pct,
        )


class CoinColumnWidget(Gtk.Box):
    """Reusable side-by-side bullion tracker column (Maple Leaf or American Buffalo)."""

    def __init__(self, app: "MaplePulseApp", coin_key: str) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._app = app
        self._coin_key = coin_key
        tgt = COIN_TARGETS[coin_key]
        self._current_url = tgt.product_url
        self._current_search_url = tgt.search_url
        self.add_css_class("coin-col-oos")

        # 1. Header row
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        title_box.set_hexpand(True)
        t_lbl = Gtk.Label(label=tgt.short_name.upper())
        t_lbl.set_xalign(0.0)
        t_lbl.add_css_class("maple-title")
        s_lbl = Gtk.Label(label=f"SKU #{tgt.sku} · Item {tgt.item_id}")
        s_lbl.set_xalign(0.0)
        s_lbl.add_css_class("maple-subtitle")
        title_box.append(t_lbl)
        title_box.append(s_lbl)
        top.append(title_box)

        self._status_pill = Gtk.Label(label="● SCANNING")
        self._status_pill.add_css_class("status-pill-oos")
        self._status_pill.set_valign(Gtk.Align.START)
        top.append(self._status_pill)
        self.append(top)

        self._sub_lbl = Gtk.Label(label="Checking Costco stock…")
        self._sub_lbl.set_xalign(0.0)
        self._sub_lbl.add_css_class("metric-sub")
        self.append(self._sub_lbl)

        # 2. Action buttons
        cta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._open_btn = Gtk.Button(label=f"Open Costco {tgt.sku} ↗")
        self._open_btn.set_hexpand(True)
        self._open_btn.add_css_class("cta-primary")
        self._open_btn.connect("clicked", lambda _b: self._app.open_url(self._current_url))
        cta_row.append(self._open_btn)

        search_btn = Gtk.Button(label="Search ↗")
        search_btn.connect("clicked", lambda _b: self._app.open_url(self._current_search_url))
        cta_row.append(search_btn)
        self.append(cta_row)

        # 3. Price box
        price_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        price_box.add_css_class("card-box")
        p_left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        p_left.set_hexpand(True)
        self._price_hdr = Gtk.Label(label="LAST LISTED PRICE")
        self._price_hdr.set_xalign(0.0)
        self._price_hdr.add_css_class("metric-label")
        self._price_lbl = Gtk.Label(label="—")
        self._price_lbl.set_xalign(0.0)
        self._price_lbl.add_css_class("metric-value-gold")
        p_left.append(self._price_hdr)
        p_left.append(self._price_lbl)
        price_box.append(p_left)

        p_right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._net_hdr = Gtk.Label(label="NET (3% EXEC+1%)")
        self._net_hdr.set_xalign(1.0)
        self._net_hdr.add_css_class("metric-label")
        self._net_lbl = Gtk.Label(label="—")
        self._net_lbl.set_xalign(1.0)
        self._net_lbl.add_css_class("metric-value")
        self._exec_hint_lbl = Gtk.Label(label="")
        self._exec_hint_lbl.set_xalign(1.0)
        self._exec_hint_lbl.add_css_class("metric-sub")
        p_right.append(self._net_hdr)
        p_right.append(self._net_lbl)
        p_right.append(self._exec_hint_lbl)
        price_box.append(p_right)
        self.append(price_box)

        # 4. Four Verdict Rows
        def _row(label_text: str) -> tuple[Gtk.Label, Gtk.Label]:
            r = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            ll = Gtk.Label(label=label_text)
            ll.set_xalign(0.0)
            ll.set_hexpand(True)
            ll.add_css_class("verdict-row-label")
            vl = Gtk.Label(label="—")
            vl.add_css_class("verdict-at")
            r.append(ll)
            r.append(vl)
            self.append(r)
            return ll, vl

        _, self._sticker_lbl = _row("Sticker vs Spot")
        self._net_row_lbl, self._net_verdict_lbl = _row("Net (3% Exec+1%) vs Spot")
        self._price_tr_row_lbl, self._price_tr_lbl = _row("Price vs Prev")
        _, self._gap_tr_lbl = _row("Spot Gap Δ")

        # 5. Spread Gauge & 14-day chart
        self._gauge = SpreadGauge()
        self.append(self._gauge)

        chart_title = "14D MAPLE DAILY" if coin_key == "maple" else "14D BUFFALO DAILY"
        self._chart = DailyPriceChart(chart_title)
        self.append(self._chart)

        self._src_lbl = Gtk.Label(label="CGI: — · BRA: —")
        self._src_lbl.set_xalign(0.0)
        self._src_lbl.add_css_class("footer-text")
        self.append(self._src_lbl)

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

    def render(self, snap: ScanSnapshot, state: MonitorState, config: PulseConfig) -> None:
        self._current_url = snap.product_url
        self._current_search_url = snap.search_url
        self._open_btn.set_label(f"Open Costco {snap.sku} ↗")

        for cls in ("coin-col-instock", "coin-col-oos", "coin-col-drip", "coin-col-error"):
            self.remove_css_class(cls)
        for cls in ("status-pill-in", "status-pill-oos", "status-pill-drip"):
            self._status_pill.remove_css_class(cls)
        for cls in ("cta-primary", "cta-primary-live"):
            self._open_btn.remove_css_class(cls)

        drip_active, drip_rem = is_in_drip_watch(time.time(), state, config)
        if snap.error:
            self.add_css_class("coin-col-error")
            self._status_pill.add_css_class("status-pill-oos")
            self._status_pill.set_label("⚠ ERROR")
            self._sub_lbl.set_label(snap.error[:60])
            self._open_btn.add_css_class("cta-primary")
        elif snap.in_stock:
            self.add_css_class("coin-col-instock")
            self._status_pill.add_css_class("status-pill-in")
            self._status_pill.set_label("● IN STOCK")
            self._open_btn.add_css_class("cta-primary-live")
            if snap.in_stock_since_epoch:
                self._sub_lbl.set_label(
                    f"Open {_format_duration(time.time() - snap.in_stock_since_epoch)} · since {_format_et_time(snap.in_stock_since_epoch)}"
                )
            else:
                self._sub_lbl.set_label("Live inventory detected on Costco.com")
        elif drip_active:
            mins = max(1, math.ceil(drip_rem / 60))
            self.add_css_class("coin-col-drip")
            self._status_pill.add_css_class("status-pill-drip")
            self._status_pill.set_label(f"⚡ DRIP ({mins}m)")
            self._open_btn.add_css_class("cta-primary")
            self._sub_lbl.set_label("Sold out — 30s cart-timeout drip watch")
        else:
            self.add_css_class("coin-col-oos")
            self._status_pill.add_css_class("status-pill-oos")
            self._status_pill.set_label("○ OUT OF STOCK")
            self._open_btn.add_css_class("cta-primary")
            self._sub_lbl.set_label(snap.last_drop_summary or "Monitoring Costco.com restocks")

        rew_lbl = format_rewards_label(config.rewards_pct)
        self._price_hdr.set_label("COSTCO PRICE (LIVE)" if snap.price_is_live else "LAST LISTED PRICE")
        self._price_lbl.set_label(f"${snap.maple_price:,.2f}" if snap.maple_price else "—")
        self._net_hdr.set_label(f"NET ({rew_lbl.upper()})")
        self._net_row_lbl.set_label(f"Net ({rew_lbl}) vs Spot")
        if abs(config.rewards_pct - 3.0) < 0.05 and snap.maple_price is not None:
            self._exec_hint_lbl.set_label(
                f"2% Exec -${snap.maple_price * 0.02:,.2f} + 1% Card -${snap.maple_price * 0.01:,.2f}"
            )
            self._exec_hint_lbl.set_visible(True)
        elif abs(config.rewards_pct - 4.0) < 0.05 and snap.maple_price is not None:
            half_usd = snap.maple_price * 0.02
            self._exec_hint_lbl.set_label(f"2% Exec -${half_usd:,.2f} + 2% Card -${half_usd:,.2f}")
            self._exec_hint_lbl.set_visible(True)
        elif abs(config.rewards_pct - 1.0) < 0.05 and snap.maple_price is not None and snap.spot_price is not None:
            exec_sp = compute_spread(snap.maple_price, snap.spot_price, rewards_pct=3.0, tax_pct=config.tax_pct)
            es = "+" if exec_sp.net_delta >= 0 else "-"
            self._exec_hint_lbl.set_label(f"w/ +2% Exec (3%): ${exec_sp.net_price:,.2f} ({es}${abs(exec_sp.net_delta):,.0f})")
            self._exec_hint_lbl.set_visible(True)
        elif snap.maple_price is not None and config.rewards_pct > 0:
            self._exec_hint_lbl.set_label(f"-${snap.maple_price * (config.rewards_pct / 100.0):,.2f} cashback")
            self._exec_hint_lbl.set_visible(True)
        else:
            self._exec_hint_lbl.set_visible(False)

        if snap.spread is not None:
            sp = snap.spread
            self._net_lbl.set_label(f"${sp.net_price:,.2f}")
            sa = "▲" if sp.sticker_delta > 0.005 else ("▼" if sp.sticker_delta < -0.005 else "●")
            ss = "+" if sp.sticker_delta >= 0 else "-"
            self._sticker_lbl.set_label(f"{sa} {sp.sticker_status.replace(' SPOT','')} {ss}${abs(sp.sticker_delta):,.0f} ({ss}{abs(sp.sticker_pct):.2f}%)")
            self._set_verdict_style(self._sticker_lbl, sp.sticker_status)

            na = "▲" if sp.net_delta > 0.005 else ("▼" if sp.net_delta < -0.005 else "●")
            ns = "+" if sp.net_delta >= 0 else "-"
            self._net_verdict_lbl.set_label(f"{na} {sp.net_status.replace(' SPOT','')} {ns}${abs(sp.net_delta):,.0f} ({ns}{abs(sp.net_pct):.2f}%)")
            self._set_verdict_style(self._net_verdict_lbl, sp.net_status)
            prev_sp = snap.trend.prev_sticker_pct if snap.trend else None
            self._gauge.set_values(sp.sticker_pct, sp.net_pct, config.rewards_pct > 0 or config.tax_pct > 0, prev_sp)
        else:
            self._net_lbl.set_label("—")
            self._sticker_lbl.set_label("—")
            self._net_verdict_lbl.set_label("—")
            self._set_verdict_style(self._sticker_lbl, "AT SPOT")
            self._set_verdict_style(self._net_verdict_lbl, "AT SPOT")
            self._gauge.set_values(None, None, False, None)

        tr = snap.trend
        self._price_tr_row_lbl.set_label(
            f"vs Prev (${tr.prev_maple_price:,.0f})" if (tr and tr.prev_maple_price) else "Price vs Prev"
        )
        if tr is not None and tr.price_delta is not None and tr.price_pct is not None:
            if tr.price_direction == "DECREASED":
                self._price_tr_lbl.set_label(f"▼ DOWN -${abs(tr.price_delta):,.0f} (-{abs(tr.price_pct):.2f}%)")
                self._set_verdict_style(self._price_tr_lbl, "BELOW SPOT")
            elif tr.price_direction == "INCREASED":
                self._price_tr_lbl.set_label(f"▲ UP +${abs(tr.price_delta):,.0f} (+{abs(tr.price_pct):.2f}%)")
                self._set_verdict_style(self._price_tr_lbl, "ABOVE SPOT")
            else:
                self._price_tr_lbl.set_label("● STEADY $0 (0.00%)")
                self._set_verdict_style(self._price_tr_lbl, "AT SPOT")
        else:
            self._price_tr_lbl.set_label("● BASELINE")
            self._set_verdict_style(self._price_tr_lbl, "AT SPOT")

        if tr is not None and tr.gap_delta_usd is not None and tr.gap_delta_pct_pts is not None:
            gs = "+" if tr.gap_delta_usd >= 0 else "-"
            gps = "+" if tr.gap_delta_pct_pts >= 0 else "-"
            if tr.spot_convergence in ("CLOSER TO SPOT", "DEEPER BELOW SPOT"):
                gl = "CLOSER" if tr.spot_convergence == "CLOSER TO SPOT" else "DEEPER"
                self._gap_tr_lbl.set_label(f"▼ {gl} {gs}${abs(tr.gap_delta_usd):,.0f} ({gps}{abs(tr.gap_delta_pct_pts):.2f}%)")
                self._set_verdict_style(self._gap_tr_lbl, "BELOW SPOT")
            elif tr.spot_convergence == "FURTHER FROM SPOT":
                self._gap_tr_lbl.set_label(f"▲ FURTHER {gs}${abs(tr.gap_delta_usd):,.0f} ({gps}{abs(tr.gap_delta_pct_pts):.2f}%)")
                self._set_verdict_style(self._gap_tr_lbl, "ABOVE SPOT")
            else:
                self._gap_tr_lbl.set_label("● STEADY $0 (0.00%)")
                self._set_verdict_style(self._gap_tr_lbl, "AT SPOT")
        else:
            self._gap_tr_lbl.set_label("● AWAITING NEXT")
            self._set_verdict_style(self._gap_tr_lbl, "AT SPOT")

        coin_short = "MAPLE" if self._coin_key == "maple" else "BUFFALO"
        c_title = (
            f"14D {coin_short} · {config.rewards_pct:g}% NET"
            if (config.rewards_pct > 0 or config.tax_pct > 0)
            else f"14D {coin_short} DAILY"
        )
        self._chart.set_series(
            snap.daily_history_14d,
            rewards_pct=config.rewards_pct,
            tax_pct=config.tax_pct,
            title=c_title,
        )
        cgi_tag = "ERR" if not snap.cgi.ok else ("IN" if snap.cgi.in_stock else "OUT")
        bra_tag = "ERR" if not snap.bra.ok else ("IN" if snap.bra.in_stock else "OUT")
        self._src_lbl.set_label(f"CGI 30s: {cgi_tag} · BRA: {bra_tag}")


class MaplePulseWindow(Adw.ApplicationWindow):
    def __init__(self, app: "MaplePulseApp") -> None:
        super().__init__(application=app, title="Maple & Buffalo Pulse")
        self._app = app
        self.add_css_class("maple-window")
        self.set_default_size(890, 690)
        self.set_resizable(True)
        if app.background:
            self.set_hide_on_close(True)
        self._build_ui()

    def _build_ui(self) -> None:
        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        header = Adw.HeaderBar()
        header.add_css_class("maple-header")

        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        title_box.set_valign(Gtk.Align.CENTER)
        title_lbl = Gtk.Label(label="MAPLE & BUFFALO PULSE")
        title_lbl.add_css_class("maple-title")
        sub_lbl = Gtk.Label(label="Costco 1 oz .9999 Sovereign Gold Tracker · RCM Maple & US Buffalo")
        sub_lbl.add_css_class("maple-subtitle")
        title_box.append(title_lbl)
        title_box.append(sub_lbl)
        header.set_title_widget(title_box)

        self._sound_btn = Gtk.ToggleButton()
        self._sound_btn.set_active(self._app.config.sound_enabled)
        self._sync_sound_icon()
        self._sound_btn.connect("toggled", self._on_sound_toggled)
        header.pack_start(self._sound_btn)

        self._scan_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        self._scan_btn.connect("clicked", lambda _b: self._app.trigger_scan())
        header.pack_end(self._scan_btn)

        self._spinner = Gtk.Spinner()
        self._spinner.set_visible(False)
        header.pack_end(self._spinner)

        menu_btn = Gtk.MenuButton()
        menu_btn.set_icon_name("open-menu-symbolic")
        menu_btn.set_popover(self._build_settings_popover())
        header.pack_end(menu_btn)
        toolbar_view.add_top_bar(header)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        toolbar_view.set_content(scroll)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        root.set_margin_top(10)
        root.set_margin_bottom(10)
        root.set_margin_start(12)
        root.set_margin_end(12)
        scroll.set_child(root)

        # Shared Spot + Rewards Bar
        top_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        top_bar.add_css_class("card-box")
        spot_lbl_t = Gtk.Label(label="GOLD SPOT (1 OZ XAU/USD):")
        spot_lbl_t.add_css_class("metric-label")
        top_bar.append(spot_lbl_t)
        self._spot_val_lbl = Gtk.Label(label="—")
        self._spot_val_lbl.add_css_class("metric-value")
        top_bar.append(self._spot_val_lbl)
        self._spot_chg_lbl = Gtk.Label(label="")
        self._spot_chg_lbl.add_css_class("metric-sub")
        self._spot_chg_lbl.set_hexpand(True)
        self._spot_chg_lbl.set_xalign(0.0)
        top_bar.append(self._spot_chg_lbl)

        tier_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        first_btn: Gtk.ToggleButton | None = None
        for pct, label in [
            (0.0, "0%"),
            (1.0, "1% Card"),
            (2.0, "2% Exec"),
            (3.0, "3% Exec+1%"),
            (4.0, "4%"),
        ]:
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
        top_bar.append(tier_box)
        root.append(top_bar)

        # Side-by-side Dual Coin Grid
        grid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        grid.set_homogeneous(True)
        self._columns = {
            "maple": CoinColumnWidget(self._app, "maple"),
            "buffalo": CoinColumnWidget(self._app, "buffalo"),
        }
        grid.append(self._columns["maple"])
        grid.append(self._columns["buffalo"])
        root.append(grid)

        # Footer
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._cadence_pill = Gtk.Label(label="STANDARD")
        self._cadence_pill.add_css_class("cadence-pill")
        footer.append(self._cadence_pill)
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        footer.append(spacer)
        self._countdown_lbl = Gtk.Label(label="Next scan: —")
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

        tax_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        tax_lbl = Gtk.Label(label="State Sales Tax (%)")
        tax_lbl.set_hexpand(True)
        tax_lbl.set_xalign(0.0)
        tax_spin = Gtk.SpinButton(
            adjustment=Gtk.Adjustment(value=self._app.config.tax_pct, lower=0.0, upper=15.0, step_increment=0.25),
            climb_rate=0.25,
            digits=2,
        )
        tax_spin.connect("value-changed", self._on_tax_changed)
        tax_row.append(tax_lbl)
        tax_row.append(tax_spin)
        box.append(tax_row)

        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        test_btn = Gtk.Button(label="Send Test Alert")
        test_btn.connect("clicked", lambda _b: (pop.popdown(), self._app.send_test_alert()))
        box.append(test_btn)
        quit_btn = Gtk.Button(label="Quit Maple & Buffalo Pulse")
        quit_btn.add_css_class("destructive-action")
        quit_btn.connect("clicked", lambda _b: (pop.popdown(), self._app.quit()))
        box.append(quit_btn)
        return pop

    def _sync_sound_icon(self) -> None:
        self._sound_btn.set_icon_name(
            "audio-volume-high-symbolic" if self._app.config.sound_enabled else "audio-volume-muted-symbolic"
        )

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
            self._countdown_lbl.set_label(f"{_format_et_time(last_checked_epoch, True)} · Next {max(0, remaining_sec)}s")
        else:
            self._countdown_lbl.set_label(f"Next scan in {max(0, remaining_sec)}s")

    def render_multi(self, multi: MultiScanSnapshot, mstate: MultiMonitorState, config: PulseConfig) -> None:
        if multi.spot_price is not None:
            self._spot_val_lbl.set_label(f"${multi.spot_price:,.2f}")
            for cls in ("metric-sub", "change-up", "change-down"):
                self._spot_chg_lbl.remove_css_class(cls)
            if multi.spot_change_pct is not None:
                arr = "▲" if multi.spot_change_pct >= 0 else "▼"
                self._spot_chg_lbl.add_css_class("change-up" if multi.spot_change_pct >= 0 else "change-down")
                self._spot_chg_lbl.set_label(f"{arr} {abs(multi.spot_change_pct):.2f}% today")
            else:
                self._spot_chg_lbl.add_css_class("metric-sub")
                self._spot_chg_lbl.set_label(multi.spot_source)
        for key, col in self._columns.items():
            if key in multi.coins:
                col.render(multi.coins[key], mstate.get(key), config)


class MaplePulseApp(Adw.Application):
    def __init__(self, config: PulseConfig, background: bool = False, start_hidden: bool = False) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.config = config
        self.background = background
        self._start_hidden = start_hidden
        self.mstate = MultiMonitorState.load()
        self.notifier = Notifier(on_open_url=self.open_url)
        self._window: MaplePulseWindow | None = None
        self._latest_multi: MultiScanSnapshot | None = None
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
            Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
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
            if self._latest_multi is not None:
                self._window.render_multi(self._latest_multi, self.mstate, self.config)
        if self._first_activate and self._start_hidden:
            self._first_activate = False
            return
        self._first_activate = False
        self._window.present()

    def do_shutdown(self) -> None:
        if self._tick_source_id is not None:
            GLib.source_remove(self._tick_source_id)
            self._tick_source_id = None
        self.notifier.close()
        Adw.Application.do_shutdown(self)

    def refresh_spread_view(self) -> None:
        if self._latest_multi is None:
            return
        for snap in self._latest_multi.coins.values():
            if snap.maple_price is not None and snap.spot_price is not None:
                snap.spread = compute_spread(
                    maple_price=snap.maple_price,
                    spot_price=snap.spot_price,
                    rewards_pct=self.config.rewards_pct,
                    tax_pct=self.config.tax_pct,
                )
        if self._window is not None:
            self._window.render_multi(self._latest_multi, self.mstate, self.config)

    def send_test_alert(self) -> None:
        body = (
            "\n".join(f"{s.short_name}: {format_spread_summary(s, self.config)}" for s in self._latest_multi.coins.values())
            if self._latest_multi
            else "Desktop notification pipeline verified — tracking Maple Leaf & American Buffalo."
        )
        ev = AlertEvent(
            kind="test",
            title="🔔 Maple & Buffalo Pulse Test Alert",
            body=body,
            url=COIN_TARGETS["maple"].product_url,
            action_label="Open Costco Maple",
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
            multi = scan_all(cfg_copy, keys=("maple", "buffalo"))
            GLib.idle_add(self._on_scan_complete, multi)

        threading.Thread(target=_worker, daemon=True, name="maple-pulse-scan").start()

    def _on_scan_complete(self, multi: MultiScanSnapshot) -> bool:
        self._scanning = False
        self._latest_multi = multi
        events = evaluate_multi_transition(multi, self.mstate, self.config)
        self.mstate.save()
        for ev in events:
            self.notifier.send(ev, self.config, prefer_gi=True)
        interval_sec, mode_label = recommended_multi_interval(datetime.now(timezone.utc), self.mstate, self.config)
        self._mode_label = mode_label
        self._next_scan_epoch = time.time() + interval_sec
        if self._window is not None:
            self._window.set_scanning(False)
            self._window.render_multi(multi, self.mstate, self.config)
            self._window.set_countdown(interval_sec, mode_label, multi.timestamp_epoch)
        return False

    def _on_second_tick(self) -> bool:
        now = time.time()
        if not self._scanning and self._next_scan_epoch > 0 and now >= self._next_scan_epoch:
            self.trigger_scan()
            return True
        if self._window is not None and self._next_scan_epoch > 0:
            rem = max(0, int(round(self._next_scan_epoch - now)))
            last_ts = self._latest_multi.timestamp_epoch if self._latest_multi else None
            self._window.set_countdown(rem, self._mode_label, last_ts)
        return True


def run_widget(config: PulseConfig, background: bool = False, start_hidden: bool = False) -> int:
    app = MaplePulseApp(config=config, background=background, start_hidden=start_hidden)
    return app.run(None)

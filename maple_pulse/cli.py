"""Command-line interface for Maple Pulse (desktop-bg, widget, status, daemon, restore-wallpaper)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import signal
import subprocess
import sys
import time
from typing import Sequence

from . import APP_ID, __version__
from .models import AlertEvent, PulseConfig, ScanSnapshot
from .monitor import (
    ET_ZONE,
    MonitorState,
    evaluate_transition,
    format_spread_summary,
    recommended_interval,
    update_and_compute_trend,
)
from .notifier import Notifier
from .scanner import scan_once


def _print_status_table(snap: ScanSnapshot, config: PulseConfig) -> None:
    et_ts = datetime.fromtimestamp(snap.timestamp_epoch, tz=timezone.utc).astimezone(ET_ZONE)
    print(f"Maple Pulse v{__version__} — {config.product_name} (SKU {config.sku} / Item {config.item_id})")
    print(f"Checked : {et_ts.strftime('%Y-%m-%d %I:%M:%S %p ET')}")
    if snap.error:
        print(f"Status  : ERROR — {snap.error}")
        return
    stock_badge = "IN STOCK" if snap.in_stock else "OUT OF STOCK"
    print(f"Stock   : {stock_badge} ({snap.status_headline})")
    if snap.in_stock and snap.in_stock_since_epoch:
        since_dt = datetime.fromtimestamp(snap.in_stock_since_epoch, tz=timezone.utc).astimezone(ET_ZONE)
        print(f"Since   : {since_dt.strftime('%Y-%m-%d %I:%M %p ET')}")
    elif snap.last_drop_summary:
        print(f"Last    : {snap.last_drop_summary}")

    if snap.spot_price is not None:
        chg_part = (
            f" ({snap.spot_change_pct:+.2f}% today)" if snap.spot_change_pct is not None else ""
        )
        print(f"Spot    : ${snap.spot_price:,.2f}/oz{chg_part} [{snap.spot_source}]")
    else:
        print("Spot    : unavailable")

    if snap.maple_price is not None:
        label = "live" if snap.price_is_live else "last listed"
        print(f"Maple   : ${snap.maple_price:,.2f} ({label})")
    else:
        print("Maple   : unavailable")

    if snap.spread is not None:
        sp = snap.spread
        s_sign = "+" if sp.sticker_delta >= 0 else "-"
        n_sign = "+" if sp.net_delta >= 0 else "-"
        print(
            f"Sticker : {sp.sticker_status} ({s_sign}${abs(sp.sticker_delta):,.2f} / {s_sign}{abs(sp.sticker_pct):.2f}%)"
        )
        tax_note = f" + {config.tax_pct:g}% tax" if config.tax_pct > 0 else ""
        print(
            f"Net     : ${sp.net_price:,.2f} ({config.rewards_pct:g}% rewards{tax_note}) -> "
            f"{sp.net_status} ({n_sign}${abs(sp.net_delta):,.2f} / {n_sign}{abs(sp.net_pct):.2f}%)"
        )

    if snap.trend is not None:
        tr = snap.trend
        if tr.price_delta is not None and tr.price_pct is not None and tr.prev_maple_price is not None:
            p_sign = "+" if tr.price_delta >= 0 else "-"
            src_note = f" [{tr.prev_maple_source}: ${tr.prev_maple_price:,.2f}]" if tr.prev_maple_source else ""
            print(
                f"Price Δ : {tr.price_direction} ({p_sign}${abs(tr.price_delta):,.2f} / "
                f"{p_sign}{abs(tr.price_pct):.2f}%){src_note}"
            )
        if tr.gap_delta_usd is not None and tr.gap_delta_pct_pts is not None:
            g_sign = "+" if tr.gap_delta_usd >= 0 else "-"
            gp_sign = "+" if tr.gap_delta_pct_pts >= 0 else "-"
            src_note = f" [{tr.spot_match_source}]" if tr.spot_match_source else ""
            print(
                f"Spot Δ  : {tr.spot_convergence} ({g_sign}${abs(tr.gap_delta_usd):,.2f} / "
                f"{gp_sign}{abs(tr.gap_delta_pct_pts):.2f}%){src_note}"
            )

    cgi_s = "ERR" if not snap.cgi.ok else ("IN" if snap.cgi.in_stock else "OUT")
    bra_s = "ERR" if not snap.bra.ok else ("IN" if snap.bra.in_stock else "OUT")
    print(f"Sources : CGI={cgi_s} | BRA={bra_s}")
    print(f"Costco  : {config.product_url}")


def _run_background_loop(config: PulseConfig, render_wallpaper: bool = False, once: bool = False) -> int:
    state = MonitorState.load()
    notifier = Notifier()
    stop_flag = False

    def _handle_sig(_signum, _frame):
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    update_bg_fn = None
    if render_wallpaper:
        from .background_hud import update_desktop_background

        update_bg_fn = update_desktop_background

    while not stop_flag:
        snap = scan_once(config)
        events = evaluate_transition(snap, state, config)
        state.save()

        now_utc = datetime.now(timezone.utc)
        interval_sec, mode = recommended_interval(now_utc, state, config)

        if update_bg_fn is not None:
            try:
                update_bg_fn(snap, state, config, mode_label=mode)
            except Exception as exc:
                print(f"Wallpaper HUD render error: {exc}", file=sys.stderr, flush=True)

        for ev in events:
            notifier.send(ev, config, prefer_gi=False)

        stock_str = "IN_STOCK" if snap.in_stock else "OUT_OF_STOCK"
        spread_str = format_spread_summary(snap, config)
        tag = "BG-HUD" if render_wallpaper else "DAEMON"
        print(
            f"[{now_utc.astimezone(ET_ZONE).strftime('%H:%M:%S ET')}] [{tag}] "
            f"{stock_str} | {spread_str} | mode={mode} next={interval_sec}s",
            flush=True,
        )
        if once:
            return 0 if snap.error is None else 1

        slept = 0
        while slept < interval_sec and not stop_flag:
            time.sleep(1)
            slept += 1
    return 0


def _quit_running_widget() -> int:
    obj_path = "/" + APP_ID.replace(".", "/")
    try:
        res = subprocess.run(
            [
                "gdbus",
                "call",
                "--session",
                "--dest",
                APP_ID,
                "--object-path",
                obj_path,
                "--method",
                "org.freedesktop.Application.ActivateAction",
                "quit-app",
                "[]",
                "{}",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            print("Stopped running Maple Pulse widget window.")
            return 0
    except Exception:
        pass
    print("No active Maple Pulse floating widget window responded on session D-Bus.")
    return 1


def _apply_common_overrides(cfg: PulseConfig, args: argparse.Namespace) -> PulseConfig:
    if getattr(args, "sku", None):
        cfg.sku = args.sku
    if getattr(args, "item_id", None):
        cfg.item_id = args.item_id
    if getattr(args, "rewards_pct", None) is not None:
        cfg.rewards_pct = args.rewards_pct
    if getattr(args, "tax_pct", None) is not None:
        cfg.tax_pct = args.tax_pct
    if getattr(args, "interval", None) is not None:
        cfg.interval_sec = max(15, args.interval)
    if getattr(args, "peak_interval", None) is not None:
        cfg.peak_interval_sec = max(15, args.peak_interval)
    if getattr(args, "webhook_url", None):
        cfg.webhook_url = args.webhook_url
    if getattr(args, "no_sound", False):
        cfg.sound_enabled = False
    if getattr(args, "position", None):
        cfg.bg_position = args.position
    if getattr(args, "scale", None) is not None:
        cfg.bg_scale = max(0.6, min(2.0, args.scale))
    return cfg


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="maple-pulse",
        description="Costco 2027 1 oz Gold Maple Leaf windowless desktop-background HUD, CLI & restock notifier.",
    )
    parser.add_argument("--version", action="version", version=f"maple-pulse {__version__}")
    sub = parser.add_subparsers(dest="command")

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--sku", help="Costco product SKU (default: 4201073060)")
        p.add_argument("--item-id", help="Tracker item ID (default: 2135824)")
        p.add_argument("--rewards-pct", type=float, help="Rewards cashback %% (default: 4.0)")
        p.add_argument("--tax-pct", type=float, help="State sales tax %% (default: 0.0)")
        p.add_argument("--interval", type=int, help="Standard scan interval in seconds (default: 90)")
        p.add_argument("--peak-interval", type=int, help="Peak 11 AM–2 PM ET scan interval in seconds (default: 45)")
        p.add_argument("--webhook-url", help="Optional Discord/Slack webhook URL (or set MAPLE_PULSE_WEBHOOK_URL)")
        p.add_argument("--no-sound", action="store_true", help="Disable audio chime on notifications")

    p_bg = sub.add_parser(
        "desktop-bg",
        help="Integrate HUD directly into the GNOME desktop background (no window) + restock alerts",
    )
    add_common(p_bg)
    p_bg.add_argument(
        "--position",
        choices=["top-right", "bottom-right", "top-left", "bottom-left"],
        help="Corner placement on the desktop wallpaper (default: top-right)",
    )
    p_bg.add_argument(
        "--scale",
        type=float,
        help="HUD size multiplier relative to wallpaper height (0.6–2.0, default: 1.0)",
    )
    p_bg.add_argument("--once", action="store_true", help="Render once and exit")

    p_widget = sub.add_parser("widget", help="Open optional interactive GTK4 + Libadwaita window")
    add_common(p_widget)
    p_widget.add_argument(
        "--background",
        action="store_true",
        help="Keep scanning & notifying in background when window is closed",
    )
    p_widget.add_argument(
        "--hidden",
        action="store_true",
        help="Start hidden in background (implies --background)",
    )

    p_status = sub.add_parser("status", help="Run a one-shot scan and print stock + spot spread")
    add_common(p_status)
    p_status.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_daemon = sub.add_parser("daemon", help="Run headless background restock scanner & notifier (no wallpaper edit)")
    add_common(p_daemon)
    p_daemon.add_argument("--once", action="store_true", help="Run one scan/alert cycle and exit")

    p_test = sub.add_parser("test-notify", help="Send a test desktop restock notification")
    add_common(p_test)

    sub.add_parser("restore-wallpaper", help="Restore your original unmodified GNOME desktop wallpaper")
    sub.add_parser("quit", help="Quit a running floating Maple Pulse widget window")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    cmd = args.command
    if cmd is None:
        has_display = bool(os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))
        cmd = "desktop-bg" if has_display else "status"

    if cmd == "quit":
        return _quit_running_widget()

    if cmd == "restore-wallpaper":
        from .background_hud import restore_original_wallpaper

        restored = restore_original_wallpaper()
        print(
            "Restored original GNOME desktop wallpaper."
            if restored
            else "Wallpaper is already unmodified (or no backup found)."
        )
        return 0

    cfg = _apply_common_overrides(PulseConfig.load(), args)

    if cmd == "status":
        snap = scan_once(cfg)
        update_and_compute_trend(snap, MonitorState.load(), mutate_state=False)
        if getattr(args, "json", False):
            print(json.dumps(snap.to_dict(), indent=2))
        else:
            _print_status_table(snap, cfg)
        return 0 if snap.error is None else 1

    if cmd == "test-notify":
        snap = scan_once(cfg)
        body = (
            format_spread_summary(snap, cfg)
            if snap.error is None
            else "Test notification from Maple Pulse."
        )
        ev = AlertEvent(
            kind="test",
            title="🔔 Maple Pulse Test Alert (SKU 4201073060)",
            body=body,
            url=cfg.product_url,
        )
        ok = Notifier().send(ev, cfg, prefer_gi=False)
        print("Test notification sent." if ok else "Notification backend unavailable.")
        return 0 if ok else 1

    if cmd == "daemon":
        return _run_background_loop(cfg, render_wallpaper=False, once=bool(getattr(args, "once", False)))

    if cmd == "desktop-bg":
        return _run_background_loop(cfg, render_wallpaper=True, once=bool(getattr(args, "once", False)))

    if cmd == "widget":
        try:
            from .widget import run_widget
        except Exception as exc:
            print(f"Unable to start GTK4/Libadwaita widget: {exc}", file=sys.stderr)
            return 1
        start_hidden = bool(getattr(args, "hidden", False))
        background = bool(getattr(args, "background", False)) or start_hidden
        return run_widget(cfg, background=background, start_hidden=start_hidden)

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

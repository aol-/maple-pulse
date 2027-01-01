"""Command-line interface for Maple Pulse (dual-coin Maple Leaf & American Buffalo tracker)."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Sequence

from . import APP_ID, __version__
from .models import (
    COIN_TARGETS,
    AlertEvent,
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
    compute_backoff_interval,
    compute_diagnostics,
    evaluate_multi_transition,
    evaluate_transition,
    format_spread_summary,
    recommended_multi_interval,
    update_and_compute_trend,
)
from .notifier import Notifier
from .scanner import scan_all, scan_once


def _print_coin_section(snap: ScanSnapshot, config: PulseConfig) -> None:
    print(f"── {snap.short_name} (SKU {snap.sku} / Item {snap.item_id}) ──")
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

    if snap.maple_price is not None:
        label = "live" if snap.price_is_live else "last listed"
        print(f"Price   : ${snap.maple_price:,.2f} ({label})")
    else:
        print("Price   : unavailable")

    if snap.spread is not None:
        sp = snap.spread
        s_sign = "+" if sp.sticker_delta >= 0 else "-"
        n_sign = "+" if sp.net_delta >= 0 else "-"
        print(
            f"Sticker : {sp.sticker_status} ({s_sign}${abs(sp.sticker_delta):,.2f} / {s_sign}{abs(sp.sticker_pct):.2f}%)"
        )
        rew_lbl = format_rewards_label(config.rewards_pct)
        tax_note = f" + {config.tax_pct:g}% tax" if config.tax_pct > 0 else ""
        print(
            f"Net     : ${sp.net_price:,.2f} ({rew_lbl}{tax_note}) -> "
            f"{sp.net_status} ({n_sign}${abs(sp.net_delta):,.2f} / {n_sign}{abs(sp.net_pct):.2f}%)"
        )
        if abs(config.rewards_pct - 3.0) < 0.05 and snap.maple_price is not None:
            ex_usd = snap.maple_price * 0.02
            cd_usd = snap.maple_price * 0.01
            tot_usd = snap.maple_price * 0.03
            print(
                f"Stack   : -${ex_usd:,.2f} (2% Executive) + -${cd_usd:,.2f} (1% Card) = -${tot_usd:,.2f} total cashback"
            )
        elif abs(config.rewards_pct - 1.0) < 0.05 and snap.maple_price is not None and snap.spot_price is not None:
            ex = compute_spread(snap.maple_price, snap.spot_price, rewards_pct=3.0, tax_pct=config.tax_pct)
            e_sign = "+" if ex.net_delta >= 0 else "-"
            print(
                f"Exec+1% : ${ex.net_price:,.2f} (2% Exec + 1% Card = 3%{tax_note}) -> "
                f"{ex.net_status} ({e_sign}${abs(ex.net_delta):,.2f} / {e_sign}{abs(ex.net_pct):.2f}%)"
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
    if snap.diagnostics:
        diag = snap.diagnostics
        t14 = diag.get("trend_14d")
        if isinstance(t14, dict):
            net_part = (
                f", net({config.rewards_pct:g}%) ${t14['net_min_price']:,.2f}–${t14['net_max_price']:,.2f}"
                if "net_min_price" in t14 and "net_max_price" in t14 and config.rewards_pct > 0
                else ""
            )
            print(
                f"14D Stat: ${t14['min_price']:,.2f}–${t14['max_price']:,.2f}{net_part} "
                f"(mean ${t14['mean_price']:,.2f}, z={t14['z_score']:+.2f}, "
                f"slope {t14['slope_usd_per_day']:+.2f}/d {t14['trend_regime']})"
            )
        print(
            f"Health  : {str(diag.get('health', 'ok')).upper()} | Deal={diag.get('deal_rating', 'UNKNOWN')} "
            f"| Sources={diag.get('source_agreement', 'UNKNOWN')}"
        )
    print(f"Costco  : {snap.product_url}")


def _print_status_table(snap: ScanSnapshot, config: PulseConfig) -> None:
    et_ts = datetime.fromtimestamp(snap.timestamp_epoch, tz=timezone.utc).astimezone(ET_ZONE)
    print(f"Maple Pulse v{__version__} — {snap.product_name}")
    print(f"Checked : {et_ts.strftime('%Y-%m-%d %I:%M:%S %p ET')}")
    if snap.spot_price is not None:
        chg_part = (
            f" ({snap.spot_change_pct:+.2f}% today)" if snap.spot_change_pct is not None else ""
        )
        print(f"Spot    : ${snap.spot_price:,.2f}/oz{chg_part} [{snap.spot_source}]")
    _print_coin_section(snap, config)


def _print_multi_status_table(multi: MultiScanSnapshot, config: PulseConfig) -> None:
    et_ts = datetime.fromtimestamp(multi.timestamp_epoch, tz=timezone.utc).astimezone(ET_ZONE)
    print(f"Maple & Buffalo Pulse v{__version__} — Costco 1 oz .9999 Sovereign Gold Tracker")
    print(f"Checked : {et_ts.strftime('%Y-%m-%d %I:%M:%S %p ET')}")
    if multi.spot_price is not None:
        chg_part = (
            f" ({multi.spot_change_pct:+.2f}% today)" if multi.spot_change_pct is not None else ""
        )
        print(f"Spot    : ${multi.spot_price:,.2f}/oz{chg_part} [{multi.spot_source}]")
    else:
        print("Spot    : unavailable")
    for snap in multi.coins.values():
        print()
        _print_coin_section(snap, config)


def _run_background_loop(
    config: PulseConfig,
    render_wallpaper: bool = False,
    once: bool = False,
    state_path: Path | None = None,
) -> int:
    multi_path = (state_path.parent / "multi_state.json") if state_path is not None else None
    cache_dir = state_path.parent if state_path is not None else None
    mstate = MultiMonitorState.load(path=multi_path, legacy_maple_path=state_path)
    notifier = Notifier()
    stop_flag = False

    def _handle_sig(_signum, _frame):
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    update_bg_fn = None
    clear_cache_fn = None
    if render_wallpaper:
        from .background_hud import clear_wallpaper_cache, update_desktop_background

        update_bg_fn = update_desktop_background
        clear_cache_fn = clear_wallpaper_cache

    with ThreadPoolExecutor(max_workers=3) as pool:
        try:
            while not stop_flag:
                try:
                    multi = scan_all(config, keys=("maple", "buffalo"), executor=pool)
                    events = evaluate_multi_transition(multi, mstate, config, cache_dir=cache_dir)
                    try:
                        mstate.save(multi_path)
                    except OSError as save_exc:
                        print(f"State save warning: {save_exc}", file=sys.stderr, flush=True)

                    now_utc = datetime.now(timezone.utc)
                    base_interval, mode = recommended_multi_interval(now_utc, mstate, config)
                    all_err = all(s.error is not None for s in multi.coins.values())
                    max_errs = max((mstate.get(k).consecutive_errors for k in multi.coins), default=0)
                    interval_sec = (
                        compute_backoff_interval(base_interval, max_errs)
                        if all_err
                        else base_interval
                    )

                    if update_bg_fn is not None:
                        try:
                            update_bg_fn(multi, mstate, config, mode_label=mode)
                        except Exception as exc:
                            print(f"Wallpaper HUD render error: {exc}", file=sys.stderr, flush=True)

                    for ev in events:
                        notifier.send(ev, config, prefer_gi=False)

                    tag = "BG-HUD" if render_wallpaper else "DAEMON"
                    summary_parts = []
                    for key, snap in multi.coins.items():
                        st_lbl = "ERR" if snap.error else ("IN" if snap.in_stock else "OUT")
                        pr_lbl = f"${snap.maple_price:,.0f}" if snap.maple_price else "—"
                        summary_parts.append(f"{key}={st_lbl}({pr_lbl})")
                    spot_lbl = f"${multi.spot_price:,.2f}" if multi.spot_price else "—"
                    print(
                        f"[{now_utc.astimezone(ET_ZONE).strftime('%H:%M:%S ET')}] [{tag}] "
                        f"spot={spot_lbl} | {' '.join(summary_parts)} | mode={mode} next={interval_sec}s",
                        flush=True,
                    )
                    if once:
                        return 0 if not all_err else 1
                except Exception as loop_exc:
                    for key in ("maple", "buffalo"):
                        st = mstate.get(key)
                        st.consecutive_errors += 1
                        st.last_error = str(loop_exc)
                        st.last_error_epoch = time.time()
                    try:
                        mstate.save(multi_path)
                    except OSError:
                        pass
                    max_errs = max((mstate.get(k).consecutive_errors for k in ("maple", "buffalo")), default=1)
                    interval_sec = compute_backoff_interval(config.interval_sec, max_errs)
                    print(
                        f"Scan loop recovered from unexpected error ({loop_exc}); retrying in {interval_sec}s",
                        file=sys.stderr,
                        flush=True,
                    )
                    if once:
                        return 1

                slept = 0
                while slept < interval_sec and not stop_flag:
                    time.sleep(1)
                    slept += 1
        finally:
            notifier.close()
            if clear_cache_fn is not None:
                clear_cache_fn()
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
        if not math.isfinite(args.rewards_pct):
            raise ValueError("--rewards-pct must be a finite number")
        cfg.rewards_pct = args.rewards_pct
    if getattr(args, "tax_pct", None) is not None:
        if not math.isfinite(args.tax_pct):
            raise ValueError("--tax-pct must be a finite number")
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
        if not math.isfinite(args.scale):
            raise ValueError("--scale must be a finite number")
        cfg.bg_scale = max(0.6, min(2.0, args.scale))
    return cfg


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="maple-pulse",
        description="Costco 1 oz Gold Maple Leaf & American Buffalo desktop-background HUD, CLI & restock notifier.",
    )
    parser.add_argument("--version", action="version", version=f"maple-pulse {__version__}")
    sub = parser.add_subparsers(dest="command")

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", help="Optional path to config.json override")
        p.add_argument("--state", help="Optional path to state.json override")
        p.add_argument("--sku", help="Costco product SKU override (Maple single-coin mode)")
        p.add_argument("--item-id", help="Tracker item ID override (Maple single-coin mode)")
        p.add_argument("--rewards-pct", type=float, help="Rewards cashback %% (default: 3.0 — 2%% Exec + 1%% Card)")
        p.add_argument("--tax-pct", type=float, help="State sales tax %% (default: 0.0)")
        p.add_argument("--interval", type=int, help="Standard scan interval in seconds (default: 90)")
        p.add_argument("--peak-interval", type=int, help="Peak 11 AM–2 PM ET scan interval in seconds (default: 45)")
        p.add_argument("--webhook-url", help="Optional Discord/Slack webhook URL (or set MAPLE_PULSE_WEBHOOK_URL)")
        p.add_argument("--no-sound", action="store_true", help="Disable audio chime on notifications")

    p_bg = sub.add_parser(
        "desktop-bg",
        help="Integrate dual-coin HUD directly into the GNOME desktop background (no window) + alerts",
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

    p_widget = sub.add_parser("widget", help="Open optional interactive GTK4 + Libadwaita dual-coin window")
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
    p_status.add_argument("--coin", choices=["all", "maple", "buffalo"], default="all", help="Coin(s) to check (default: all)")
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

    cfg_path = Path(args.config) if getattr(args, "config", None) else None
    state_path = Path(args.state) if getattr(args, "state", None) else None
    multi_path = (state_path.parent / "multi_state.json") if state_path is not None else None
    cache_dir = state_path.parent if state_path is not None else None

    try:
        cfg = _apply_common_overrides(PulseConfig.load(cfg_path), args)
    except ValueError as exc:
        print(f"Invalid CLI option: {exc}", file=sys.stderr)
        return 2

    if cmd == "status":
        coin_sel = getattr(args, "coin", "all")
        if coin_sel in ("maple", "buffalo"):
            tgt = COIN_TARGETS[coin_sel]
            snap = scan_once(cfg, target=tgt)
            mstate = MultiMonitorState.load(path=multi_path, legacy_maple_path=state_path)
            st = mstate.get(coin_sel)
            h_path = (
                (cache_dir / ("daily_history.json" if coin_sel == "maple" else f"daily_history_{coin_sel}.json"))
                if cache_dir is not None
                else None
            )
            update_and_compute_trend(snap, st, mutate_state=False, history_cache_path=h_path)
            compute_diagnostics(snap, st, cfg)
            if getattr(args, "json", False):
                print(json.dumps(snap.to_dict(), indent=2))
            else:
                _print_status_table(snap, cfg)
            return 0 if snap.error is None else 1

        multi = scan_all(cfg, keys=("maple", "buffalo"))
        mstate = MultiMonitorState.load(path=multi_path, legacy_maple_path=state_path)
        for key, snap in multi.coins.items():
            st = mstate.get(key)
            h_path = (
                (cache_dir / ("daily_history.json" if key == "maple" else f"daily_history_{key}.json"))
                if cache_dir is not None
                else None
            )
            update_and_compute_trend(snap, st, mutate_state=False, history_cache_path=h_path)
            compute_diagnostics(snap, st, cfg)
        if getattr(args, "json", False):
            print(json.dumps(multi.to_dict(), indent=2))
        else:
            _print_multi_status_table(multi, cfg)
        return 0 if any(s.error is None for s in multi.coins.values()) else 1

    if cmd == "test-notify":
        multi = scan_all(cfg, keys=("maple", "buffalo"))
        body_lines = [
            f"{s.short_name}: {format_spread_summary(s, cfg)}"
            for s in multi.coins.values()
        ]
        ev = AlertEvent(
            kind="test",
            title="🔔 Maple & Buffalo Pulse Test Alert",
            body="\n".join(body_lines),
            url=COIN_TARGETS["maple"].product_url,
            action_label="Open Costco Maple",
        )
        ok = Notifier().send(ev, cfg, prefer_gi=False)
        print("Test notification sent." if ok else "Notification backend unavailable.")
        return 0 if ok else 1

    if cmd == "daemon":
        return _run_background_loop(
            cfg,
            render_wallpaper=False,
            once=bool(getattr(args, "once", False)),
            state_path=state_path,
        )

    if cmd == "desktop-bg":
        return _run_background_loop(
            cfg,
            render_wallpaper=True,
            once=bool(getattr(args, "once", False)),
            state_path=state_path,
        )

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

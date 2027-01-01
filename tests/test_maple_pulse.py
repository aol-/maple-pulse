"""Unit tests for Maple Pulse scanner, spread math, state machine, and CLI."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from maple_pulse.cli import main as cli_main
from maple_pulse.models import PulseConfig, ScanSnapshot, SourceReading, compute_spread, format_rewards_label
from maple_pulse.monitor import (
    MonitorState,
    compute_backoff_interval,
    compute_diagnostics,
    evaluate_transition,
    is_in_drip_watch,
    recommended_interval,
    update_and_compute_trend,
)
from maple_pulse.notifier import Notifier
from maple_pulse.scanner import (
    _http_get_text,
    _to_float,
    extract_14d_daily_history,
    merge_readings,
    parse_bra_payload,
    parse_cgi_html,
)


SAMPLE_CGI_INSTOCK = """
<html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[{"@type":"Product","name":"1 oz Gold Coin 2027 Royal Canadian Mint Maple Leaf","sku":"2135824","offers":{"@type":"Offer","price":"3659.99","priceCurrency":"USD","availability":"https://schema.org/InStock"}}]}
</script></head><body>
<div class="status-line"><span class="stock-status available">In stock on Costco.com</span><time class="timestamp" datetime="2026-12-29T20:14:33Z">Checked Dec 29, 3:14 PM ET</time></div>
<strong class="main-price">$3,659.99</strong>
<div class="best-window-facts"><span><strong>Costco price</strong><small>$118.91 (&#x2B;3.4%) over spot today</small></span></div>
<ol class="restock-event-list dated">
  <li><time class="event-date" datetime="2026-12-29T18:17:01Z">Dec 29, 2026<small>1:17 PM ET</small></time><div class="event-story"><strong>Still available</strong></div><div class="event-price">$3,659.99<small class="event-premium">&#x2B;3.1% over spot</small></div></li>
  <li><time class="event-date" datetime="2026-12-28T18:12:27Z">Dec 28, 2026<small>1:12 PM ET</small></time><div class="event-story"><strong>Available 4h 17m</strong></div><div class="event-price">$3,689.99<small class="event-premium">&#x2B;2.9% over spot</small></div></li>
</ol>
</body></html>
"""

SAMPLE_CGI_OOS = """
<html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[{"@type":"Product","name":"1 oz Gold Coin 2027 Royal Canadian Mint Maple Leaf","sku":"2135824","offers":{"@type":"Offer","price":"3659.99","priceCurrency":"USD","availability":"https://schema.org/OutOfStock"}}]}
</script></head><body>
<div class="status-line"><span class="stock-status unavailable">Out of stock since Dec 29, 2026</span><time class="timestamp" datetime="2026-12-29T21:10:00Z">Checked Dec 29, 4:10 PM ET</time></div>
<strong class="main-price">$3,659.99</strong>
</body></html>
"""

SAMPLE_BRA_INSTOCK = {
    "checked": 1798575257,
    "spot": {"gold": 3541.87, "silver": 41.11, "gold_chg": -1.4, "silver_chg": -1.77},
    "in_stock": [
        {
            "name": "US Silver Maple Leaf Coin",
            "url": "https://www.costco.com/p/-/2133684",
            "metal": "silver",
            "since": 1798567937,
        },
        {
            "name": "1 oz 2027 Royal Canadian Mint Canadian Maple Leaf Silver Coin, 25-count",
            "url": "https://www.costco.com/p/-/1-oz-2027-royal-canadian-mint-canadian-maple-leaf-silver-coin-25-count/4201070859",
            "metal": "silver",
            "since": 1798568051,
        },
        {
            "name": "US 1 oz Gold Maple Leaf 2027 (2)",
            "url": "https://www.costco.com/p/-/2135824",
            "metal": "gold",
            "since": 1798567959,
        },
        {
            "name": "1 oz Gold Coin 2027 Royal Canadian Mint Maple Leaf",
            "url": "https://www.costco.com/p/-/1-oz--gold-coin-2027-royal-canadian-mint-maple-leaf/4201073060",
            "metal": "gold",
            "since": 1798568299,
        },
    ],
    "last_by_name": {
        "1 oz Gold Coin 2027 Royal Canadian Mint Maple Leaf": {
            "name": "1 oz Gold Coin 2027 Royal Canadian Mint Maple Leaf",
            "when": "Dec 28, 1:23 PM",
            "lasted": "4h 8m",
        }
    },
}


class SpreadMathTests(unittest.TestCase):
    def test_sticker_above_and_net_below_spot(self) -> None:
        verdict = compute_spread(maple_price=3659.99, spot_price=3541.87, rewards_pct=4.0, tax_pct=0.0)
        self.assertEqual(verdict.sticker_status, "ABOVE SPOT")
        self.assertAlmostEqual(verdict.sticker_delta, 118.12, places=2)
        self.assertAlmostEqual(verdict.net_price, 3513.59, places=2)
        self.assertEqual(verdict.net_status, "BELOW SPOT")
        self.assertLess(verdict.net_delta, 0.0)

    def test_both_below_spot_when_spot_surges(self) -> None:
        verdict = compute_spread(maple_price=3659.99, spot_price=3700.00, rewards_pct=2.0, tax_pct=0.0)
        self.assertEqual(verdict.sticker_status, "BELOW SPOT")
        self.assertEqual(verdict.net_status, "BELOW SPOT")

    def test_tax_pushes_net_above_spot(self) -> None:
        verdict = compute_spread(maple_price=3659.99, spot_price=3541.87, rewards_pct=4.0, tax_pct=6.5)
        self.assertEqual(verdict.net_status, "ABOVE SPOT")
        self.assertGreater(verdict.net_price, 3700.0)

    def test_at_spot_classification(self) -> None:
        verdict = compute_spread(maple_price=3500.00, spot_price=3500.00, rewards_pct=0.0, tax_pct=0.0)
        self.assertEqual(verdict.sticker_status, "AT SPOT")
        self.assertEqual(verdict.net_status, "AT SPOT")

    def test_default_1pct_card_and_3pct_exec_stack_and_labels(self) -> None:
        cfg = PulseConfig()
        self.assertEqual(cfg.rewards_pct, 3.0)
        v3 = compute_spread(maple_price=3659.99, spot_price=3577.63)
        self.assertEqual(v3.rewards_pct, 3.0)
        self.assertAlmostEqual(v3.net_price, 3550.19, places=2)
        self.assertEqual(v3.net_status, "BELOW SPOT")

        v1 = compute_spread(maple_price=3659.99, spot_price=3577.63, rewards_pct=1.0)
        self.assertAlmostEqual(v1.net_price, 3623.39, places=2)
        self.assertEqual(v1.net_status, "ABOVE SPOT")

        self.assertEqual(format_rewards_label(1.0), "1% Card")
        self.assertEqual(format_rewards_label(1.0, short=True), "1%")
        self.assertEqual(format_rewards_label(2.0), "2% Exec")
        self.assertEqual(format_rewards_label(3.0), "3% Exec+1%")
        self.assertEqual(format_rewards_label(4.0), "4% Exec+2%")
        self.assertEqual(format_rewards_label(1.5), "1.5%")


class ParserAndMergeTests(unittest.TestCase):
    def test_parse_cgi_instock_and_implied_spot(self) -> None:
        rd = parse_cgi_html(SAMPLE_CGI_INSTOCK, item_id="2135824")
        self.assertTrue(rd.ok)
        self.assertTrue(rd.in_stock)
        self.assertAlmostEqual(rd.maple_price or 0, 3659.99, places=2)
        self.assertAlmostEqual(rd.spot_price or 0, 3541.08, places=2)
        self.assertIsNotNone(rd.checked_epoch)
        self.assertAlmostEqual(rd.prev_window_price or 0, 3689.99, places=2)
        self.assertAlmostEqual(rd.prev_window_premium_pct or 0, 2.9, places=2)
        self.assertEqual(rd.prev_window_date_label, "Dec 28 drop")

    def test_parse_cgi_oos(self) -> None:
        rd = parse_cgi_html(SAMPLE_CGI_OOS, item_id="2135824")
        self.assertTrue(rd.ok)
        self.assertFalse(rd.in_stock)
        self.assertAlmostEqual(rd.maple_price or 0, 3659.99, places=2)
        self.assertIn("Out of stock", rd.status_text)

    def test_parse_bra_matches_gold_and_ignores_silver(self) -> None:
        rd = parse_bra_payload(SAMPLE_BRA_INSTOCK)
        self.assertTrue(rd.ok)
        self.assertTrue(rd.in_stock)
        self.assertEqual(rd.in_stock_since_epoch, 1798567959)
        self.assertAlmostEqual(rd.spot_price or 0, 3541.87, places=2)
        self.assertAlmostEqual(rd.spot_change_pct or 0, -1.4, places=2)
        self.assertIn("Dec 28, 1:23 PM ET", rd.last_drop_summary)

        silver_only = dict(SAMPLE_BRA_INSTOCK)
        silver_only["in_stock"] = [
            item for item in SAMPLE_BRA_INSTOCK["in_stock"] if item["metal"] == "silver"
        ]
        rd_oos = parse_bra_payload(silver_only)
        self.assertTrue(rd_oos.ok)
        self.assertFalse(rd_oos.in_stock)

    def test_merge_prefers_newer_timestamp_on_disagreement(self) -> None:
        cfg = PulseConfig()
        # CGI checked later and saw OutOfStock while BRA is older and still says InStock
        cgi_newer_oos = SourceReading(
            source="CGI", ok=True, in_stock=False, maple_price=3659.99, checked_epoch=2000.0
        )
        bra_older_in = SourceReading(
            source="BRA", ok=True, in_stock=True, spot_price=3540.0, checked_epoch=1900.0
        )
        snap = merge_readings(cgi_newer_oos, bra_older_in, cfg, now_epoch=2005.0)
        self.assertFalse(snap.in_stock)

        # Now BRA checked later and saw a brand-new drop
        bra_newer_in = SourceReading(
            source="BRA", ok=True, in_stock=True, spot_price=3540.0, checked_epoch=2100.0
        )
        snap2 = merge_readings(cgi_newer_oos, bra_newer_in, cfg, now_epoch=2105.0)
        self.assertTrue(snap2.in_stock)

    def test_merge_uses_fallback_spot_when_both_missing_spot(self) -> None:
        cfg = PulseConfig()
        cgi = SourceReading(source="CGI", ok=True, in_stock=True, maple_price=3659.99)
        bra = SourceReading(source="BRA", ok=False, error="timeout")
        snap = merge_readings(
            cgi,
            bra,
            cfg,
            fallback_spot_fn=lambda: (3525.50, "Coinbase PAXG-USD (proxy)"),
            now_epoch=3000.0,
        )
        self.assertAlmostEqual(snap.spot_price or 0, 3525.50, places=2)
        self.assertEqual(snap.spot_source, "Coinbase PAXG-USD (proxy)")
        self.assertIsNotNone(snap.spread)
        self.assertAlmostEqual(snap.spread.net_price, 3550.19, places=2)
        self.assertEqual(snap.spread.net_status, "ABOVE SPOT")

        snap_4pct = merge_readings(
            cgi,
            bra,
            PulseConfig(rewards_pct=4.0),
            fallback_spot_fn=lambda: (3525.50, "Coinbase PAXG-USD (proxy)"),
            now_epoch=3000.0,
        )
        self.assertIsNotNone(snap_4pct.spread)
        self.assertEqual(snap_4pct.spread.net_status, "BELOW SPOT")


class MonitorStateMachineTests(unittest.TestCase):
    def _make_snap(
        self,
        in_stock: bool,
        ts: float,
        since: float | None = None,
        maple_price: float = 3659.99,
        spot_price: float = 3541.87,
    ) -> ScanSnapshot:
        cfg = PulseConfig()
        spread = compute_spread(maple_price, spot_price, cfg.rewards_pct, cfg.tax_pct)
        return ScanSnapshot(
            timestamp_epoch=ts,
            in_stock=in_stock,
            status_headline="In stock" if in_stock else "Out of stock",
            in_stock_since_epoch=since,
            last_drop_summary="",
            maple_price=maple_price,
            price_is_live=in_stock,
            spot_price=spot_price,
            spot_change_pct=-1.0,
            spot_source="BRA",
            spread=spread,
            cgi=SourceReading(source="CGI", ok=True, in_stock=in_stock, maple_price=maple_price),
            bra=SourceReading(source="BRA", ok=True, in_stock=in_stock, spot_price=spot_price),
        )

    def test_initial_instock_dedup_sellout_drip_and_redrop(self) -> None:
        cfg = PulseConfig()
        st = MonitorState()

        # 1. Startup while already in stock fires once
        s1 = self._make_snap(True, ts=1000.0, since=900.0)
        ev1 = evaluate_transition(s1, st, cfg)
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0].kind, "restock")
        self.assertFalse(ev1[0].is_drip)

        # 2. Next poll same window does NOT re-fire
        s2 = self._make_snap(True, ts=1045.0, since=900.0)
        self.assertEqual(evaluate_transition(s2, st, cfg), [])

        # 3. Simulated restart in same window does NOT re-fire (window key persisted)
        restarted = MonitorState(last_alerted_window_key=st.last_alerted_window_key)
        self.assertEqual(evaluate_transition(s2, restarted, cfg), [])

        # 4. Sellout activates 20-minute drip watch
        s3 = self._make_snap(False, ts=1200.0)
        self.assertEqual(evaluate_transition(s3, st, cfg), [])
        drip_active, rem = is_in_drip_watch(1300.0, st, cfg)
        self.assertTrue(drip_active)
        self.assertEqual(rem, 1100)

        # 5. Re-stock inside drip window fires DRIP RESTOCK
        s4 = self._make_snap(True, ts=1500.0, since=1495.0)
        ev4 = evaluate_transition(s4, st, cfg)
        self.assertEqual(len(ev4), 1)
        self.assertTrue(ev4[0].is_drip)
        self.assertIn("DRIP RESTOCK", ev4[0].title)

    def test_recommended_interval_peak_and_standard_et(self) -> None:
        cfg = PulseConfig(interval_sec=90, peak_interval_sec=45, drip_interval_sec=30)
        st = MonitorState(was_in_stock=False)
        # 18:30 UTC in December = 1:30 PM EST (inside 11 AM–2 PM ET peak)
        peak_dt = datetime(2026, 12, 29, 18, 30, tzinfo=timezone.utc)
        sec, mode = recommended_interval(peak_dt, st, cfg)
        self.assertEqual(sec, 45)
        self.assertIn("PEAK", mode)

        # 21:30 UTC in December = 4:30 PM EST (outside peak)
        std_dt = datetime(2026, 12, 29, 21, 30, tzinfo=timezone.utc)
        sec2, mode2 = recommended_interval(std_dt, st, cfg)
        self.assertEqual(sec2, 90)
        self.assertEqual(mode2, "STANDARD")

    def test_state_and_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_p = Path(tmp) / "config.json"
            st_p = Path(tmp) / "state.json"
            cfg = PulseConfig(rewards_pct=2.0, tax_pct=5.5, sound_enabled=False)
            cfg.save(cfg_p)
            loaded_cfg = PulseConfig.load(cfg_p)
            self.assertEqual(loaded_cfg.rewards_pct, 2.0)
            self.assertEqual(loaded_cfg.tax_pct, 5.5)
            self.assertFalse(loaded_cfg.sound_enabled)

            st = MonitorState(was_in_stock=True, last_alerted_window_key="since-123")
            st.save(st_p)
            loaded_st = MonitorState.load(st_p)
            self.assertTrue(loaded_st.was_in_stock)
            self.assertEqual(loaded_st.last_alerted_window_key, "since-123")


class CliStatusTests(unittest.TestCase):
    def test_status_json_output(self) -> None:
        cfg = PulseConfig()
        cgi = parse_cgi_html(SAMPLE_CGI_INSTOCK)
        bra = parse_bra_payload(SAMPLE_BRA_INSTOCK)
        snap = merge_readings(cgi, bra, cfg, now_epoch=1798575300.0)
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            iso_state = Path(td) / "state.json"
            with patch("maple_pulse.cli.scan_once", return_value=snap), patch("sys.stdout", buf):
                rc = cli_main(["status", "--coin", "maple", "--json", "--state", str(iso_state)])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["in_stock"])
        self.assertEqual(parsed["spread"]["rewards_pct"], 3.0)
        self.assertAlmostEqual(parsed["spread"]["net_price"], 3550.19, places=2)
        self.assertEqual(parsed["spread"]["sticker_status"], "ABOVE SPOT")
        self.assertEqual(parsed["spread"]["net_status"], "ABOVE SPOT")
        self.assertIn("trend", parsed)
        self.assertEqual(parsed["trend"]["price_direction"], "DECREASED")

        # Verify explicit 1% (1% Card) & 4% overrides via CLI
        snap_1 = merge_readings(cgi, bra, PulseConfig(rewards_pct=1.0), now_epoch=1798575300.0)
        buf1 = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            iso_state = Path(td) / "state.json"
            with patch("maple_pulse.cli.scan_once", return_value=snap_1), patch("sys.stdout", buf1):
                rc1 = cli_main(["status", "--coin", "maple", "--rewards-pct", "1.0", "--json", "--state", str(iso_state)])
        self.assertEqual(rc1, 0)
        parsed1 = json.loads(buf1.getvalue())
        self.assertAlmostEqual(parsed1["spread"]["net_price"], 3623.39, places=2)

        snap_4 = merge_readings(cgi, bra, PulseConfig(rewards_pct=4.0), now_epoch=1798575300.0)
        buf4 = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            iso_state = Path(td) / "state.json"
            with patch("maple_pulse.cli.scan_once", return_value=snap_4), patch("sys.stdout", buf4):
                rc4 = cli_main(["status", "--coin", "maple", "--rewards-pct", "4.0", "--json", "--state", str(iso_state)])
        self.assertEqual(rc4, 0)
        parsed4 = json.loads(buf4.getvalue())
        self.assertEqual(parsed4["spread"]["net_status"], "BELOW SPOT")


class TrendAndPriceDropTests(unittest.TestCase):
    def _make_snap(
        self,
        maple_price: float,
        spot_price: float,
        in_stock: bool = True,
        ts: float = 1000.0,
    ) -> ScanSnapshot:
        cfg = PulseConfig()
        spread = compute_spread(maple_price, spot_price, cfg.rewards_pct, cfg.tax_pct)
        return ScanSnapshot(
            timestamp_epoch=ts,
            in_stock=in_stock,
            status_headline="In stock" if in_stock else "Out of stock",
            in_stock_since_epoch=900.0 if in_stock else None,
            last_drop_summary="",
            maple_price=maple_price,
            price_is_live=in_stock,
            spot_price=spot_price,
            spot_change_pct=0.0,
            spot_source="BRA",
            spread=spread,
            cgi=SourceReading(source="CGI", ok=True, in_stock=in_stock, maple_price=maple_price),
            bra=SourceReading(source="BRA", ok=True, in_stock=in_stock, spot_price=spot_price),
        )

    def test_price_decrease_closer_to_spot_and_duplicate_poll_preservation(self) -> None:
        cfg = PulseConfig()
        st = MonitorState(was_in_stock=True)

        # Baseline scan: $3,689.99 vs $3,550.00 spot (gap $139.99)
        s1 = self._make_snap(3689.99, 3550.00, ts=1000.0)
        evaluate_transition(s1, st, cfg)

        # Price drops -$30.00 to $3,659.99 while spot holds $3,550.00 (gap $109.99 -> -$30 closer!)
        s2 = self._make_snap(3659.99, 3550.00, ts=1090.0)
        ev2 = evaluate_transition(s2, st, cfg)
        self.assertEqual(len(ev2), 1)
        self.assertEqual(ev2[0].kind, "price_drop")
        self.assertIn("CLOSER TO SPOT", ev2[0].title)
        self.assertIsNotNone(s2.trend)
        self.assertEqual(s2.trend.price_direction, "DECREASED")
        self.assertAlmostEqual(s2.trend.price_delta or 0, -30.0, places=2)
        self.assertEqual(s2.trend.spot_convergence, "CLOSER TO SPOT")
        self.assertAlmostEqual(s2.trend.gap_delta_usd or 0, -30.0, places=2)

        # Identical cached poll must NOT wipe out prev_match_*
        s2_dup = self._make_snap(3659.99, 3550.00, ts=1120.0)
        ev_dup = evaluate_transition(s2_dup, st, cfg)
        self.assertEqual(ev_dup, [])
        self.assertEqual(s2_dup.trend.price_direction, "DECREASED")
        self.assertEqual(s2_dup.trend.spot_convergence, "CLOSER TO SPOT")

        # Next distinct match: price increases +$20.00 while spot drops $10 -> FURTHER FROM SPOT (+$30)
        s3 = self._make_snap(3679.99, 3540.00, ts=1200.0)
        ev3 = evaluate_transition(s3, st, cfg)
        self.assertEqual(ev3, [])
        self.assertEqual(s3.trend.price_direction, "INCREASED")
        self.assertAlmostEqual(s3.trend.price_delta or 0, 20.0, places=2)
        self.assertEqual(s3.trend.spot_convergence, "FURTHER FROM SPOT")
        self.assertAlmostEqual(s3.trend.gap_delta_usd or 0, 30.0, places=2)

    def test_spot_rise_moves_steady_maple_closer_to_spot(self) -> None:
        st = MonitorState()
        s1 = self._make_snap(3659.99, 3540.00, ts=1000.0)
        update_and_compute_trend(s1, st, mutate_state=True)
        # Spot rises +$15 -> Maple is $15 closer to spot even though sticker held steady
        s2 = self._make_snap(3659.99, 3555.00, ts=1090.0)
        tr = update_and_compute_trend(s2, st, mutate_state=True)
        self.assertIsNotNone(tr)
        self.assertEqual(tr.price_direction, "UNCHANGED")
        self.assertEqual(tr.spot_convergence, "CLOSER TO SPOT")
        self.assertAlmostEqual(tr.gap_delta_usd or 0, -15.0, places=2)


class BackgroundHudTests(unittest.TestCase):
    def test_managed_wallpaper_backup_and_user_change_tracking(self) -> None:
        from maple_pulse.background_hud import (
            is_managed_wallpaper_uri,
            sync_original_wallpaper_backup,
        )

        self.assertTrue(is_managed_wallpaper_uri("file:///home/user/.local/share/maple-pulse/wallpaper-dark.png"))
        self.assertFalse(is_managed_wallpaper_uri("file:///usr/share/backgrounds/default.png"))

        with tempfile.TemporaryDirectory() as tmp:
            bp = Path(tmp) / "orig.json"
            # 1. Initial unmodified user wallpaper saved
            orig = sync_original_wallpaper_backup(
                lambda: {
                    "picture_uri": "file:///usr/share/bg-light.png",
                    "picture_uri_dark": "file:///usr/share/bg-dark.png",
                },
                backup_path=bp,
            )
            self.assertEqual(orig["picture_uri_dark"], "file:///usr/share/bg-dark.png")

            # 2. Managed maple-pulse URIs must NEVER overwrite the original backup
            after_managed = sync_original_wallpaper_backup(
                lambda: {
                    "picture_uri": "file:///home/u/.local/share/maple-pulse/wallpaper-light.png",
                    "picture_uri_dark": "file:///home/u/.local/share/maple-pulse/wallpaper-dark.png",
                },
                backup_path=bp,
            )
            self.assertEqual(after_managed["picture_uri_dark"], "file:///usr/share/bg-dark.png")

            # 3. User switches wallpaper in GNOME Settings -> automatically adopted!
            after_user_change = sync_original_wallpaper_backup(
                lambda: {
                    "picture_uri": "file:///home/u/Pictures/custom.jpg",
                    "picture_uri_dark": "file:///home/u/Pictures/custom.jpg",
                },
                backup_path=bp,
            )
            self.assertEqual(after_user_change["picture_uri_dark"], "file:///home/u/Pictures/custom.jpg")

    def test_cairo_hud_renders_top_right_and_preserves_rest(self) -> None:
        import cairo
        from maple_pulse.background_hud import render_hud_on_surface

        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1920, 1080)
        cr = cairo.Context(surf)
        cr.set_source_rgb(0.1, 0.2, 0.3)
        cr.paint()

        cfg = PulseConfig(bg_position="top-right", bg_scale=1.0, rewards_pct=4.0)
        cgi = parse_cgi_html(SAMPLE_CGI_INSTOCK)
        bra = parse_bra_payload(SAMPLE_BRA_INSTOCK)
        snap = merge_readings(cgi, bra, cfg, now_epoch=1798575300.0)
        st = MonitorState(was_in_stock=True)

        bx, by, bw, bh = render_hud_on_surface(
            surf, snap, st, cfg, mode_label="PEAK 11A–2P ET", now_epoch=1798575300.0
        )
        self.assertGreater(bx, 1200)
        self.assertLess(by, 120)
        self.assertGreater(bw, 350)
        self.assertGreater(bh, 200)

        surf.flush()
        raw = bytes(surf.get_data())
        stride = surf.get_stride()

        # Bottom-left untouched background pixel (BGRA in little-endian ARGB32)
        bl_off = 1000 * stride + 50 * 4
        hud_off = (by + 40) * stride + (bx + 40) * 4
        self.assertNotEqual(raw[bl_off : bl_off + 4], raw[hud_off : hud_off + 4])


SAMPLE_PRODUCT_DATA_HTML = """
<script type="application/json" id="product-data">
{
  "asOf": "2026-12-29T22:54:19Z",
  "periods": [
    {"start": "2026-12-12T17:13:02Z", "finish": "2026-12-12T17:26:56Z", "price": 3839.99, "isOpen": false},
    {"start": "2026-12-24T18:42:29Z", "finish": "2026-12-25T00:32:44Z", "price": 3719.99, "isOpen": false},
    {"start": "2026-12-25T02:10:49Z", "finish": "2026-12-25T02:19:00Z", "price": 3719.99, "isOpen": false},
    {"start": "2026-12-26T21:19:23Z", "finish": "2026-12-26T21:26:33Z", "price": 3719.99, "isOpen": false},
    {"start": "2026-12-28T14:27:45Z", "finish": "2026-12-28T14:33:55Z", "price": 3719.99, "isOpen": false},
    {"start": "2026-12-28T18:12:27Z", "finish": "2026-12-28T22:30:21Z", "price": 3689.99, "isOpen": false},
    {"start": "2026-12-29T18:17:01Z", "finish": "2026-12-29T22:54:19Z", "price": 3659.99, "isOpen": true}
  ],
  "spotDaily": [
    {"at": "2026-12-28T00:00:27Z", "price": 3598.70},
    {"at": "2026-12-29T00:00:02Z", "price": 3585.81}
  ]
}
</script>
"""


class DailyChart14dTests(unittest.TestCase):
    def test_extract_14d_daily_history_and_up_down_deltas(self) -> None:
        pts = extract_14d_daily_history(SAMPLE_PRODUCT_DATA_HTML, days=14)
        self.assertEqual(len(pts), 14)
        self.assertEqual(pts[0].date_iso, "2026-12-16")
        self.assertEqual(pts[-1].date_iso, "2026-12-29")

        # Dec 16..23 carried forward at $3,839.99 (OOS)
        by_date = {p.date_iso: p for p in pts}
        self.assertFalse(by_date["2026-12-16"].observed)
        self.assertAlmostEqual(by_date["2026-12-16"].price or 0, 3839.99, places=2)
        self.assertFalse(by_date["2026-12-23"].observed)

        # Dec 24 drop -$120.00 to $3,719.99
        d24 = by_date["2026-12-24"]
        self.assertTrue(d24.observed)
        self.assertAlmostEqual(d24.price or 0, 3719.99, places=2)
        self.assertAlmostEqual(d24.delta_usd or 0, -120.0, places=2)
        self.assertEqual(d24.direction, "DOWN")

        # Dec 28 intraday two-step ($3,719.99 -> $3,689.99)
        d28 = by_date["2026-12-28"]
        self.assertTrue(d28.observed)
        self.assertAlmostEqual(d28.open_price or 0, 3719.99, places=2)
        self.assertAlmostEqual(d28.price or 0, 3689.99, places=2)
        self.assertAlmostEqual(d28.delta_usd or 0, -30.0, places=2)
        self.assertEqual(d28.direction, "DOWN")

        # Dec 29 drop -$30.00 to $3,659.99
        d29 = by_date["2026-12-29"]
        self.assertTrue(d29.observed)
        self.assertAlmostEqual(d29.price or 0, 3659.99, places=2)
        self.assertAlmostEqual(d29.delta_usd or 0, -30.0, places=2)
        self.assertEqual(d29.direction, "DOWN")

    def test_draw_14d_price_chart_renders_cleanly(self) -> None:
        import cairo
        from maple_pulse.chart import draw_14d_price_chart

        pts = extract_14d_daily_history(SAMPLE_PRODUCT_DATA_HTML, days=14)
        for compact, rewards in ((False, 3.0), (True, 3.0), (True, 1.0), (True, 0.0)):
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 460, 160)
            cr = cairo.Context(surf)
            cr.set_source_rgb(0.04, 0.06, 0.05)
            cr.paint()
            before = bytes(surf.get_data())

            draw_14d_price_chart(
                cr,
                8.0,
                8.0,
                444.0,
                144.0,
                pts,
                u=1.0,
                compact=compact,
                rewards_pct=rewards,
            )
            surf.flush()
            after = bytes(surf.get_data())
            self.assertNotEqual(before, after)
            surf.finish()


class LongUptimeResilienceAndDiagnosticsTests(unittest.TestCase):
    def test_to_float_rejects_nan_inf_and_booleans(self) -> None:
        self.assertIsNone(_to_float(float("nan")))
        self.assertIsNone(_to_float(float("inf")))
        self.assertIsNone(_to_float("-inf"))
        self.assertIsNone(_to_float("NaN"))
        self.assertIsNone(_to_float(True))
        self.assertAlmostEqual(_to_float("$3,659.99") or 0.0, 3659.99, places=2)

    def test_http_get_enforces_byte_cap_and_transient_retry(self) -> None:
        class FakeResp:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def read(self, n: int = -1) -> bytes:
                return self._data if n < 0 else self._data[:n]

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

        # Oversized payload rejected before OOM
        with patch("urllib.request.urlopen", return_value=FakeResp(b"x" * 2048)):
            with self.assertRaises(ValueError):
                _http_get_text("https://example.invalid/huge", max_bytes=1024, retries=0)

        # Transient TimeoutError recovers on retry
        calls = {"n": 0}

        def flaky_open(_req, timeout=8.0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("transient timeout")
            return FakeResp(b'{"ok":true}')

        with patch("urllib.request.urlopen", side_effect=flaky_open):
            body = _http_get_text("https://example.invalid/ok", retries=1, retry_delay_sec=0.01)
        self.assertEqual(body, '{"ok":true}')
        self.assertEqual(calls["n"], 2)

    def test_backoff_and_error_recovery_state_tracking(self) -> None:
        self.assertEqual(compute_backoff_interval(90, 0), 90)
        self.assertEqual(compute_backoff_interval(90, 1), 90)
        self.assertEqual(compute_backoff_interval(90, 2), 180)
        self.assertEqual(compute_backoff_interval(90, 5, max_interval_sec=300), 300)

        cfg = PulseConfig()
        st = MonitorState()
        err_snap = merge_readings(
            SourceReading(source="CGI", ok=False, error="503"),
            SourceReading(source="BRA", ok=False, error="timeout"),
            cfg,
            now_epoch=1000.0,
        )
        for i in range(3):
            evaluate_transition(err_snap, st, cfg)
        self.assertEqual(st.total_scans, 3)
        self.assertEqual(st.consecutive_errors, 3)
        self.assertIsNotNone(err_snap.diagnostics)
        self.assertEqual(err_snap.diagnostics["health"], "error")
        codes = {a["code"] for a in err_snap.diagnostics["anomalies"]}
        self.assertIn("CONSECUTIVE_SCAN_ERRORS", codes)

        # Recovery resets consecutive_errors to 0
        ok_snap = merge_readings(
            parse_cgi_html(SAMPLE_CGI_INSTOCK),
            parse_bra_payload(SAMPLE_BRA_INSTOCK),
            cfg,
            now_epoch=1798575300.0,
        )
        evaluate_transition(ok_snap, st, cfg)
        self.assertEqual(st.consecutive_errors, 0)
        self.assertEqual(st.last_ok_epoch, 1798575300.0)
        self.assertIsNone(st.last_error)

    def test_diagnostics_14d_trend_and_anomalies(self) -> None:
        cfg = PulseConfig(rewards_pct=4.0)
        st = MonitorState()
        pts = extract_14d_daily_history(SAMPLE_PRODUCT_DATA_HTML, days=14)
        cgi = SourceReading(
            source="CGI",
            ok=True,
            in_stock=True,
            maple_price=3659.99,
            checked_epoch=1798573000.0,
            daily_history_14d=pts,
        )
        # Deliberately disagree with CGI + stale timestamp + sharp spot swing + below-spot sticker
        bra = SourceReading(
            source="BRA",
            ok=True,
            in_stock=False,
            spot_price=3700.00,
            spot_change_pct=-3.2,
            checked_epoch=1798573000.0,
        )
        snap = merge_readings(cgi, bra, cfg, now_epoch=1798575500.0)
        diag = compute_diagnostics(snap, st, cfg, now_epoch=1798575500.0)

        self.assertEqual(diag["source_agreement"], "DISAGREE")
        self.assertEqual(diag["deal_rating"], "STRONG_BUY")
        self.assertIsNotNone(diag["trend_14d"])
        self.assertEqual(diag["trend_14d"]["rewards_pct"], 4.0)
        self.assertAlmostEqual(diag["trend_14d"]["net_min_price"], round(3659.99 * 0.96, 2), places=2)
        self.assertEqual(diag["trend_14d"]["trend_regime"], "FALLING")
        self.assertLess(diag["trend_14d"]["slope_usd_per_day"], 0.0)
        self.assertLess(diag["trend_14d"]["z_score"], -1.5)
        codes = {a["code"] for a in diag["anomalies"]}
        self.assertIn("SOURCE_DISAGREEMENT", codes)
        self.assertIn("STALE_FEED", codes)
        self.assertIn("BELOW_SPOT_STICKER", codes)
        self.assertIn("SPOT_VOLATILITY_SPIKE", codes)
        self.assertIn("PRICE_DROP_OUTLIER", codes)

    def test_status_json_includes_diagnostics_with_isolated_paths(self) -> None:
        cfg = PulseConfig()
        cgi = parse_cgi_html(SAMPLE_CGI_INSTOCK)
        bra = parse_bra_payload(SAMPLE_BRA_INSTOCK)
        snap = merge_readings(cgi, bra, cfg, now_epoch=1798575300.0)
        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / "config.json"
            st_p = Path(td) / "state.json"
            cfg.save(cfg_p)
            MonitorState(total_scans=42, last_ok_epoch=1798575200.0).save(st_p)
            buf = io.StringIO()
            with patch("maple_pulse.cli.scan_once", return_value=snap), patch("sys.stdout", buf):
                rc = cli_main(["status", "--json", "--config", str(cfg_p), "--state", str(st_p)])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertIn("diagnostics", parsed)
            self.assertEqual(parsed["diagnostics"]["state_health"]["total_scans"], 42)
            self.assertEqual(parsed["diagnostics"]["source_agreement"], "AGREE")

    def test_wallpaper_surface_cache_bounds_and_chart_invalid_bounds(self) -> None:
        import cairo
        from maple_pulse.background_hud import (
            _BASE_SURFACE_CACHE,
            _load_base_surface,
            clear_wallpaper_cache,
        )
        from maple_pulse.chart import draw_14d_price_chart
        from maple_pulse.models import DailyPricePoint

        clear_wallpaper_cache()
        try:
            # Populate 3 distinct solid fallback wallpapers -> cache bounded at 2
            for color in ("#111111", "#222222", "#333333"):
                surf = _load_base_surface("", fallback_color=color)
                surf.finish()
            self.assertLessEqual(len(_BASE_SURFACE_CACHE), 2)
        finally:
            clear_wallpaper_cache()
            self.assertEqual(len(_BASE_SURFACE_CACHE), 0)

        # Chart gracefully skips degenerate bounds / NaN values
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 64, 64)
        cr = cairo.Context(surf)
        bad_pts = [DailyPricePoint(date_iso="2026-12-29", label="Dec 29", price=float("nan"), observed=True)]
        draw_14d_price_chart(cr, 0, 0, 0, 0, bad_pts, u=1.0)
        draw_14d_price_chart(cr, 0, 0, 64, 64, bad_pts, u=1.0)
        surf.finish()

    def test_notifier_reaps_helper_subprocesses(self) -> None:
        notifier = Notifier()
        notifier._spawn_helper(["/bin/true"])
        notifier.close()
        self.assertEqual(len(notifier._child_procs), 0)

    def test_cycle2_state_history_isolation_type_guards_and_webhook_send(self) -> None:
        from maple_pulse.models import AlertEvent

        with tempfile.TemporaryDirectory() as td:
            # 1. Corrupt / wrong-typed / non-finite config & state recover cleanly without crashing
            cfg_p = Path(td) / "bad_cfg.json"
            cfg_p.write_text(
                json.dumps(
                    {
                        "interval_sec": "fast",
                        "rewards_pct": True,
                        "bg_scale": float("nan") if False else "NaN",
                        "bg_position": "invalid-corner",
                        "sound_enabled": "yes",
                    }
                ),
                encoding="utf-8",
            )
            loaded_cfg = PulseConfig.load(cfg_p)
            self.assertEqual(loaded_cfg.interval_sec, 90)
            self.assertEqual(loaded_cfg.rewards_pct, 3.0)
            self.assertEqual(loaded_cfg.bg_scale, 1.0)
            self.assertEqual(loaded_cfg.bg_position, "top-right")
            self.assertTrue(loaded_cfg.sound_enabled)

            st_p = Path(td) / "bad_state.json"
            st_p.write_text(
                json.dumps(
                    {
                        "total_scans": None,
                        "consecutive_errors": "oops",
                        "was_in_stock": "true",
                        "last_maple_price": True,
                    }
                ),
                encoding="utf-8",
            )
            loaded_st = MonitorState.load(st_p)
            self.assertEqual(loaded_st.total_scans, 0)
            self.assertEqual(loaded_st.consecutive_errors, 0)
            self.assertIsNone(loaded_st.was_in_stock)
            self.assertIsNone(loaded_st.last_maple_price)

            # 2. compute_spread rejects NaN/Inf/bool and CLI rejects --rewards-pct nan
            with self.assertRaises(ValueError):
                compute_spread(3659.99, 3541.87, rewards_pct=float("nan"))
            with self.assertRaises(ValueError):
                compute_spread(float("inf"), 3541.87)
            rc_nan = cli_main(["status", "--rewards-pct", "nan", "--config", str(cfg_p), "--state", str(st_p)])
            self.assertEqual(rc_nan, 2)

            # 3. --state isolates daily_history.json into state_path.parent (never touching live default cache)
            iso_dir = Path(td) / "isolated"
            iso_state = iso_dir / "state.json"
            iso_hist = iso_dir / "daily_history.json"
            pts = extract_14d_daily_history(SAMPLE_PRODUCT_DATA_HTML, days=14)
            cgi = SourceReading(
                source="CGI", ok=True, in_stock=True, maple_price=3659.99, checked_epoch=1798575200.0, daily_history_14d=pts
            )
            bra = parse_bra_payload(SAMPLE_BRA_INSTOCK)
            snap = merge_readings(cgi, bra, loaded_cfg, now_epoch=1798575300.0)
            evaluate_transition(snap, loaded_st, loaded_cfg, history_cache_path=iso_hist)
            self.assertTrue(iso_hist.exists())

            # 4. Headless webhook-only Notifier.send() returns True when webhook succeeds, rejects file:// URL
            notifier = Notifier()
            ev = AlertEvent(kind="test", title="Test", body="Body", url="https://example.invalid")
            cfg_wh = PulseConfig(sound_enabled=False, webhook_url="https://hooks.example.invalid/abc")

            class OkResp:
                status = 204

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return None

            with patch.object(notifier, "_send_desktop_cli", return_value=False), patch(
                "urllib.request.urlopen", return_value=OkResp()
            ):
                self.assertTrue(notifier.send(ev, cfg_wh, prefer_gi=False))

            self.assertFalse(notifier._send_webhook(ev, "file:///etc/passwd"))


class BuffaloAndMultiCoinTests(unittest.TestCase):
    def test_bra_buffalo_matches_gold_rollover_and_excludes_silver_and_bars(self) -> None:
        from maple_pulse.models import COIN_TARGETS

        payload = {
            "checked": 1798575257,
            "spot": {"gold": 3541.87, "gold_chg": -1.4},
            "in_stock": [
                {
                    "name": "1 oz 2026 America 250 Buffalo Silver Round, Tube of 20",
                    "url": "https://www.costco.com/p/-/1-oz-2026-america-250-buffalo-silver-round/4201090001",
                    "metal": "silver",
                    "since": 1798567900,
                },
                {
                    "name": "10 oz 2026 Sunshine Minting America 250 Buffalo Silver Round",
                    "url": "https://www.costco.com/p/-/10-oz-buffalo-silver/4201090002",
                    "metal": "silver",
                    "since": 1798567905,
                },
                {
                    "name": "1 oz Gold Bar PAMP American Buffalo (New in Assay)",
                    "url": "https://www.costco.com/p/-/1-oz-gold-bar-pamp-american-buffalo/4000284893",
                    "metal": "gold",
                    "since": 1798567910,
                },
            ],
            "last_by_name": {
                "1 oz 2026 America 250 Buffalo Silver Round, Tube of 20": {
                    "when": "Dec 30, 1:00 PM",
                    "lasted": "7h 14m",
                },
                "2026 1 oz American Buffalo Gold Coin": {
                    "when": "Dec 1, 2:32 PM",
                    "lasted": "1h 8m",
                },
            },
        }
        rd_oos = parse_bra_payload(payload, target=COIN_TARGETS["buffalo"])
        self.assertTrue(rd_oos.ok)
        self.assertFalse(rd_oos.in_stock)
        self.assertIn("Dec 1, 2:32 PM ET", rd_oos.last_drop_summary)

        payload["in_stock"].append(
            {
                "name": "2027 1 oz American Buffalo Gold Coin",
                "url": "https://www.costco.com/p/-/2027-1-oz-american-buffalo-gold-coin/4201099999",
                "metal": "gold",
                "since": 1798715000,
            }
        )
        rd_in = parse_bra_payload(payload, target=COIN_TARGETS["buffalo"])
        self.assertTrue(rd_in.in_stock)
        self.assertEqual(
            rd_in.matched_url,
            "https://www.costco.com/p/-/2027-1-oz-american-buffalo-gold-coin/4201099999",
        )

    def test_multi_transition_fires_independent_buffalo_alert(self) -> None:
        from maple_pulse.models import COIN_TARGETS, MultiScanSnapshot
        from maple_pulse.monitor import MultiMonitorState, evaluate_multi_transition

        cfg = PulseConfig(notify_initial_in_stock=False)
        mstate = MultiMonitorState(
            coins={
                "maple": MonitorState(was_in_stock=True, last_alerted_window_key="since-100"),
                "buffalo": MonitorState(was_in_stock=False),
            }
        )
        maple_snap = merge_readings(
            SourceReading(source="CGI", ok=True, in_stock=True, maple_price=3659.99),
            SourceReading(source="BRA", ok=True, in_stock=True, spot_price=3541.87, in_stock_since_epoch=100.0),
            cfg,
            target=COIN_TARGETS["maple"],
            now_epoch=1000.0,
        )
        buffalo_snap = merge_readings(
            SourceReading(source="CGI", ok=True, in_stock=True, maple_price=3899.99),
            SourceReading(
                source="BRA",
                ok=True,
                in_stock=True,
                spot_price=3541.87,
                in_stock_since_epoch=990.0,
                matched_url="https://www.costco.com/p/-/2027-1-oz-american-buffalo-gold-coin/4201099999",
            ),
            cfg,
            target=COIN_TARGETS["buffalo"],
            now_epoch=1000.0,
        )
        multi = MultiScanSnapshot(
            timestamp_epoch=1000.0,
            spot_price=3541.87,
            spot_change_pct=-1.4,
            spot_source="BRA",
            coins={"maple": maple_snap, "buffalo": buffalo_snap},
        )
        with tempfile.TemporaryDirectory() as td:
            events = evaluate_multi_transition(multi, mstate, cfg, cache_dir=Path(td))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].coin_key, "buffalo")
        self.assertIn("Buffalo", events[0].title)
        self.assertIn("4201099999", events[0].url)

    def test_render_multi_hud_on_4k_surface(self) -> None:
        import cairo
        from maple_pulse.background_hud import render_multi_hud_on_surface
        from maple_pulse.models import COIN_TARGETS, MultiScanSnapshot
        from maple_pulse.monitor import MultiMonitorState

        cfg = PulseConfig()
        pts = extract_14d_daily_history(SAMPLE_PRODUCT_DATA_HTML, days=14)
        maple_snap = merge_readings(
            SourceReading(source="CGI", ok=True, in_stock=True, maple_price=3659.99, daily_history_14d=pts),
            SourceReading(source="BRA", ok=True, in_stock=True, spot_price=3541.87, spot_change_pct=-1.4),
            cfg,
            target=COIN_TARGETS["maple"],
        )
        buffalo_snap = merge_readings(
            SourceReading(source="CGI", ok=True, in_stock=False, maple_price=3899.99, daily_history_14d=pts),
            SourceReading(source="BRA", ok=True, in_stock=False, spot_price=3541.87, last_drop_summary="Dec 1, 2:32 PM ET (1h 8m)"),
            cfg,
            target=COIN_TARGETS["buffalo"],
        )
        multi = MultiScanSnapshot(
            timestamp_epoch=1798575300.0,
            spot_price=3541.87,
            spot_change_pct=-1.4,
            spot_source="BRA",
            coins={"maple": maple_snap, "buffalo": buffalo_snap},
        )
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 3840, 2160)
        cr = cairo.Context(surf)
        cr.set_source_rgb(0.05, 0.07, 0.09)
        cr.paint()
        before = bytes(surf.get_data())
        bx, by, bw, bh = render_multi_hud_on_surface(surf, multi, MultiMonitorState(), cfg, "STANDARD")
        surf.flush()
        after = bytes(surf.get_data())
        surf.finish()
        self.assertGreater(bw, 1200)
        self.assertGreater(bh, 800)
        self.assertNotEqual(before, after)


if __name__ == "__main__":
    unittest.main()

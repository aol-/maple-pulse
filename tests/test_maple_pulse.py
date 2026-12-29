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
from maple_pulse.models import PulseConfig, ScanSnapshot, SourceReading, compute_spread
from maple_pulse.monitor import (
    MonitorState,
    evaluate_transition,
    is_in_drip_watch,
    recommended_interval,
    update_and_compute_trend,
)
from maple_pulse.scanner import (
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
        self.assertEqual(snap.spread.net_status, "BELOW SPOT")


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
        with patch("maple_pulse.cli.scan_once", return_value=snap), patch("sys.stdout", buf):
            rc = cli_main(["status", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["in_stock"])
        self.assertEqual(parsed["spread"]["sticker_status"], "ABOVE SPOT")
        self.assertEqual(parsed["spread"]["net_status"], "BELOW SPOT")
        self.assertIn("trend", parsed)
        self.assertEqual(parsed["trend"]["price_direction"], "DECREASED")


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
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 460, 160)
        cr = cairo.Context(surf)
        cr.set_source_rgb(0.04, 0.06, 0.05)
        cr.paint()
        before = bytes(surf.get_data())

        draw_14d_price_chart(cr, 8.0, 8.0, 444.0, 144.0, pts, u=1.0)
        surf.flush()
        after = bytes(surf.get_data())
        self.assertNotEqual(before, after)


if __name__ == "__main__":
    unittest.main()

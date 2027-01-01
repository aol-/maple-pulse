"""Adaptive restock state machine, price/spot trend engine, and cadence scheduler."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .models import (
    AlertEvent,
    DailyPricePoint,
    MultiScanSnapshot,
    PulseConfig,
    ScanSnapshot,
    TrendVerdict,
    atomic_write_text,
    default_multi_state_path,
    default_state_path,
)

ET_ZONE = ZoneInfo("America/New_York")


def default_history_cache_path(coin_key: str = "maple") -> Path:
    parent = default_state_path().parent
    if coin_key == "maple":
        return parent / "daily_history.json"
    return parent / f"daily_history_{coin_key}.json"


def sync_daily_history_cache(
    snapshot: ScanSnapshot,
    write: bool = True,
    cache_path: Path | None = None,
) -> list[DailyPricePoint]:
    """Persist fresh 14-day daily price points or hydrate from cache if CGI hiccuped."""
    path = cache_path or default_history_cache_path(snapshot.coin_key or "maple")
    if snapshot.daily_history_14d:
        if write:
            try:
                payload = [p.to_dict() for p in snapshot.daily_history_14d]
                atomic_write_text(path, json.dumps(payload, indent=2) + "\n")
            except OSError:
                pass
        return snapshot.daily_history_14d

    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                valid = {f for f in DailyPricePoint.__dataclass_fields__}
                loaded = [
                    DailyPricePoint(**{k: v for k, v in item.items() if k in valid})
                    for item in raw
                    if isinstance(item, dict) and "date_iso" in item and "label" in item
                ]
                if loaded:
                    snapshot.daily_history_14d = loaded
                    return loaded
        except (OSError, ValueError, TypeError):
            pass
    return snapshot.daily_history_14d


@dataclass
class MonitorState:
    was_in_stock: bool | None = None
    last_alerted_window_key: str | None = None
    last_in_stock_epoch: float | None = None
    sellout_epoch: float | None = None
    was_net_below_spot: bool | None = None
    last_maple_price: float | None = None
    cur_match_maple_price: float | None = None
    cur_match_spot_price: float | None = None
    cur_match_epoch: float | None = None
    prev_match_maple_price: float | None = None
    prev_match_spot_price: float | None = None
    prev_match_epoch: float | None = None
    prev_distinct_maple_price: float | None = None
    prev_distinct_maple_label: str = ""
    total_scans: int = 0
    consecutive_errors: int = 0
    last_ok_epoch: float | None = None
    last_error: str | None = None
    last_error_epoch: float | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "MonitorState":
        opt_float_fields = {
            "last_in_stock_epoch",
            "sellout_epoch",
            "last_maple_price",
            "cur_match_maple_price",
            "cur_match_spot_price",
            "cur_match_epoch",
            "prev_match_maple_price",
            "prev_match_spot_price",
            "prev_match_epoch",
            "prev_distinct_maple_price",
            "last_ok_epoch",
            "last_error_epoch",
        }
        opt_bool_fields = {"was_in_stock", "was_net_below_spot"}
        opt_str_fields = {"last_alerted_window_key", "last_error"}
        int_fields = {"total_scans", "consecutive_errors"}
        kwargs: dict[str, Any] = {}
        for k, v in raw.items():
            if k in opt_float_fields:
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                    kwargs[k] = float(v)
            elif k in opt_bool_fields:
                if isinstance(v, bool):
                    kwargs[k] = v
            elif k in opt_str_fields:
                if isinstance(v, str):
                    kwargs[k] = v
            elif k == "prev_distinct_maple_label":
                if isinstance(v, str):
                    kwargs[k] = v
            elif k in int_fields:
                if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                    kwargs[k] = v
        return cls(**kwargs)

    @classmethod
    def load(cls, path: Path | None = None) -> "MonitorState":
        st_path = path or default_state_path()
        if not st_path.exists():
            return cls()
        try:
            raw = json.loads(st_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return cls()
            return cls.from_dict(raw)
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self, path: Path | None = None) -> Path:
        st_path = path or default_state_path()
        atomic_write_text(st_path, json.dumps(asdict(self), indent=2) + "\n")
        return st_path


@dataclass
class MultiMonitorState:
    coins: dict[str, MonitorState] = field(default_factory=dict)

    def get(self, coin_key: str) -> MonitorState:
        if coin_key not in self.coins:
            self.coins[coin_key] = MonitorState()
        return self.coins[coin_key]

    @classmethod
    def load(
        cls,
        path: Path | None = None,
        legacy_maple_path: Path | None = None,
    ) -> "MultiMonitorState":
        st_path = path or default_multi_state_path()
        if st_path.exists():
            try:
                raw = json.loads(st_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("coins"), dict):
                    coins = {
                        str(k): MonitorState.from_dict(v)
                        for k, v in raw["coins"].items()
                        if isinstance(v, dict)
                    }
                    return cls(coins=coins)
            except (OSError, ValueError, TypeError):
                pass
        legacy = MonitorState.load(legacy_maple_path or default_state_path())
        return cls(coins={"maple": legacy})

    def save(self, path: Path | None = None) -> Path:
        st_path = path or default_multi_state_path()
        payload = {"coins": {k: asdict(v) for k, v in self.coins.items()}}
        atomic_write_text(st_path, json.dumps(payload, indent=2) + "\n")
        return st_path


def update_and_compute_trend(
    snapshot: ScanSnapshot,
    state: MonitorState,
    mutate_state: bool = True,
    history_cache_path: Path | None = None,
) -> TrendVerdict | None:
    """Compare current (maple_price, spot_price) against the previous distinct data match.

    Never clobbers prev_match_* on duplicate polls where neither price nor spot moved.
    Falls back to CGI's historical restock window on cold start before a second live tick arrives.
    """
    if snapshot.error or snapshot.maple_price is None or snapshot.spot_price is None:
        sync_daily_history_cache(snapshot, write=False, cache_path=history_cache_path)
        return None

    sync_daily_history_cache(snapshot, write=mutate_state, cache_path=history_cache_path)

    maple = round(snapshot.maple_price, 2)
    spot = round(snapshot.spot_price, 2)
    if maple <= 0 or spot <= 0:
        return None

    # Work on a shallow view when read-only (e.g., CLI `status`)
    cur_m = state.cur_match_maple_price
    cur_s = state.cur_match_spot_price
    cur_t = state.cur_match_epoch
    prev_m = state.prev_match_maple_price
    prev_s = state.prev_match_spot_price
    prev_t = state.prev_match_epoch
    prev_dist_m = state.prev_distinct_maple_price
    prev_dist_lbl = state.prev_distinct_maple_label

    # Seed previous distinct Costco price from CGI drop history if not yet recorded
    if (
        prev_dist_m is None
        and snapshot.cgi.ok
        and snapshot.cgi.prev_window_price is not None
        and abs(snapshot.cgi.prev_window_price - maple) >= 0.01
    ):
        prev_dist_m = round(snapshot.cgi.prev_window_price, 2)
        prev_dist_lbl = snapshot.cgi.prev_window_date_label or "prev drop"

    # Only rotate current -> previous when an actual change occurred
    if cur_m is None or cur_s is None:
        cur_m, cur_s, cur_t = maple, spot, snapshot.timestamp_epoch
    elif abs(maple - cur_m) >= 0.01 or abs(spot - cur_s) >= 0.01:
        prev_m, prev_s, prev_t = cur_m, cur_s, cur_t
        if abs(maple - cur_m) >= 0.01:
            prev_dist_m = round(cur_m, 2)
            prev_dist_lbl = "prev match"
        cur_m, cur_s, cur_t = maple, spot, snapshot.timestamp_epoch

    if mutate_state:
        state.cur_match_maple_price = cur_m
        state.cur_match_spot_price = cur_s
        state.cur_match_epoch = cur_t
        state.prev_match_maple_price = prev_m
        state.prev_match_spot_price = prev_s
        state.prev_match_epoch = prev_t
        state.prev_distinct_maple_price = prev_dist_m
        state.prev_distinct_maple_label = prev_dist_lbl

    # 1. Maple Price Change (prioritize live price step, else last distinct drop price)
    ref_maple: float | None = None
    ref_maple_src = ""
    if prev_m is not None and abs(maple - prev_m) >= 0.01:
        ref_maple = round(prev_m, 2)
        ref_maple_src = "prev match"
    elif prev_dist_m is not None and abs(maple - prev_dist_m) >= 0.01:
        ref_maple = round(prev_dist_m, 2)
        ref_maple_src = prev_dist_lbl or "prev drop"
    elif snapshot.cgi.ok and snapshot.cgi.prev_window_price is not None:
        ref_maple = round(snapshot.cgi.prev_window_price, 2)
        ref_maple_src = snapshot.cgi.prev_window_date_label or "prev drop"
    elif prev_m is not None:
        ref_maple = round(prev_m, 2)
        ref_maple_src = "prev match"

    if ref_maple is not None and ref_maple > 0:
        price_delta = round(maple - ref_maple, 2)
        price_pct = round((price_delta / ref_maple) * 100.0, 2)
        if price_delta < -0.005:
            price_dir = "DECREASED"
        elif price_delta > 0.005:
            price_dir = "INCREASED"
        else:
            price_dir = "UNCHANGED"
    else:
        price_delta = None
        price_pct = None
        price_dir = "NO PRIOR DATA"

    # 2. Distance / Convergence to Gold SPOT vs. previous data match
    curr_gap_usd = round(abs(maple - spot), 2)
    curr_sticker_pct = round(((maple - spot) / spot) * 100.0, 2)

    spot_ref_m: float | None = None
    spot_ref_s: float | None = None
    spot_match_src = ""

    if prev_m is not None and prev_s is not None and prev_s > 0:
        spot_ref_m = round(prev_m, 2)
        spot_ref_s = round(prev_s, 2)
        spot_match_src = "prev match"
    elif (
        snapshot.cgi.ok
        and snapshot.cgi.prev_window_price is not None
        and snapshot.cgi.prev_window_premium_pct is not None
    ):
        denom = 1.0 + (snapshot.cgi.prev_window_premium_pct / 100.0)
        if denom > 0:
            spot_ref_m = round(snapshot.cgi.prev_window_price, 2)
            spot_ref_s = round(spot_ref_m / denom, 2)
            spot_match_src = snapshot.cgi.prev_window_date_label or "prev drop"

    if spot_ref_m is not None and spot_ref_s is not None and spot_ref_s > 0:
        prev_gap_usd = round(abs(spot_ref_m - spot_ref_s), 2)
        prev_sticker_pct = round(((spot_ref_m - spot_ref_s) / spot_ref_s) * 100.0, 2)
        gap_delta_usd = round(curr_gap_usd - prev_gap_usd, 2)
        gap_delta_pct_pts = round(abs(curr_sticker_pct) - abs(prev_sticker_pct), 2)

        if maple <= spot and curr_sticker_pct < prev_sticker_pct - 0.005:
            convergence = "DEEPER BELOW SPOT"
        elif gap_delta_usd < -0.005:
            convergence = "CLOSER TO SPOT"
        elif gap_delta_usd > 0.005:
            convergence = "FURTHER FROM SPOT"
        else:
            convergence = "GAP UNCHANGED"
    else:
        prev_gap_usd = None
        prev_sticker_pct = None
        gap_delta_usd = None
        gap_delta_pct_pts = None
        convergence = "NO PRIOR MATCH"

    verdict = TrendVerdict(
        prev_maple_price=ref_maple,
        prev_maple_source=ref_maple_src,
        price_delta=price_delta,
        price_pct=price_pct,
        price_direction=price_dir,
        prev_spot_price=spot_ref_s,
        spot_match_source=spot_match_src,
        curr_gap_usd=curr_gap_usd,
        prev_gap_usd=prev_gap_usd,
        gap_delta_usd=gap_delta_usd,
        curr_sticker_pct=curr_sticker_pct,
        prev_sticker_pct=prev_sticker_pct,
        gap_delta_pct_pts=gap_delta_pct_pts,
        spot_convergence=convergence,
    )
    snapshot.trend = verdict
    return verdict


def format_spread_summary(snapshot: ScanSnapshot, config: PulseConfig) -> str:
    """Build a compact human-readable price, above/below spot, and trend line."""
    if snapshot.spread is None:
        if snapshot.spot_price is not None:
            return f"Spot: ${snapshot.spot_price:,.2f}/oz (Costco price pending)"
        return "Live pricing unavailable"

    sp = snapshot.spread
    s_sign = "+" if sp.sticker_delta >= 0 else "-"
    n_sign = "+" if sp.net_delta >= 0 else "-"
    parts = [
        f"Spot: ${sp.spot_price:,.2f}/oz",
        f"Sticker: ${sp.maple_price:,.2f} ({s_sign}${abs(sp.sticker_delta):,.2f} / {s_sign}{abs(sp.sticker_pct):.2f}% {sp.sticker_status})",
    ]
    if config.rewards_pct > 0 or config.tax_pct > 0:
        parts.append(
            f"Net ({config.rewards_pct:g}%): ${sp.net_price:,.2f} ({n_sign}${abs(sp.net_delta):,.2f} / {n_sign}{abs(sp.net_pct):.2f}% {sp.net_status})"
        )
    if snapshot.trend is not None and snapshot.trend.gap_delta_usd is not None:
        tr = snapshot.trend
        g_sign = "+" if tr.gap_delta_usd >= 0 else "-"
        parts.append(f"Trend: {tr.spot_convergence} ({g_sign}${abs(tr.gap_delta_usd):,.2f})")
    return " | ".join(parts)


def is_in_drip_watch(now_epoch: float, state: MonitorState, config: PulseConfig) -> tuple[bool, int]:
    """Return (active, remaining_seconds) for the 20-minute post-sellout drip window."""
    if state.sellout_epoch is None or state.was_in_stock is True:
        return False, 0
    elapsed = now_epoch - state.sellout_epoch
    if 0 <= elapsed <= config.drip_window_sec:
        return True, max(0, int(round(config.drip_window_sec - elapsed)))
    return False, 0


def recommended_interval(
    now_utc: datetime,
    state: MonitorState,
    config: PulseConfig,
) -> tuple[int, str]:
    """Compute next scan interval (seconds) and human cadence badge."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    now_epoch = now_utc.timestamp()

    drip_active, rem_sec = is_in_drip_watch(now_epoch, state, config)
    if drip_active:
        mins_left = max(1, math.ceil(rem_sec / 60))
        return max(15, int(config.drip_interval_sec)), f"DRIP WATCH ({mins_left}m left)"

    now_et = now_utc.astimezone(ET_ZONE)
    if 11 <= now_et.hour < 14:
        return max(15, int(config.peak_interval_sec)), "PEAK 11A–2P ET"

    return max(15, int(config.interval_sec)), "STANDARD"


def _window_key(snapshot: ScanSnapshot) -> str:
    if snapshot.in_stock_since_epoch is not None:
        return f"since-{int(snapshot.in_stock_since_epoch)}"
    day_bucket = datetime.fromtimestamp(snapshot.timestamp_epoch, tz=timezone.utc).strftime("%Y-%m-%d")
    return f"live-{day_bucket}"


def compute_backoff_interval(
    base_interval_sec: int,
    consecutive_errors: int,
    max_interval_sec: int = 300,
) -> int:
    """Bounded exponential backoff for long-uptime recovery during upstream outages."""
    base = max(15, int(base_interval_sec))
    errs = max(0, int(consecutive_errors))
    if errs <= 0:
        return base
    factor = min(8, 2 ** min(errs - 1, 3))
    return min(max(base, max_interval_sec), base * factor)


def compute_diagnostics(
    snapshot: ScanSnapshot,
    state: MonitorState,
    config: PulseConfig,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Compute structured anomaly, 14-day trend statistics, and source-health diagnostics."""
    now_ts = now_epoch if now_epoch is not None else snapshot.timestamp_epoch
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    base_interval, mode = recommended_interval(now_dt, state, config)
    drip_active, drip_rem = is_in_drip_watch(now_ts, state, config)
    effective_interval = (
        compute_backoff_interval(base_interval, state.consecutive_errors)
        if snapshot.error
        else base_interval
    )

    anomalies: list[dict[str, Any]] = []

    def add_anomaly(code: str, severity: str, message: str, value: Any = None) -> None:
        anomalies.append(
            {
                "code": code,
                "severity": severity,
                "message": message,
                "value": value,
            }
        )

    # 1. Source health & feed staleness / disagreement
    if snapshot.cgi.ok and snapshot.bra.ok:
        source_agreement = (
            "AGREE"
            if snapshot.cgi.in_stock == snapshot.bra.in_stock
            else "DISAGREE"
        )
    elif snapshot.cgi.ok or snapshot.bra.ok:
        source_agreement = "SINGLE_SOURCE"
    else:
        source_agreement = "NONE"

    feed_ages: dict[str, float | None] = {
        "cgi": round(max(0.0, now_ts - snapshot.cgi.checked_epoch), 1)
        if snapshot.cgi.checked_epoch is not None
        else None,
        "bra": round(max(0.0, now_ts - snapshot.bra.checked_epoch), 1)
        if snapshot.bra.checked_epoch is not None
        else None,
    }

    if source_agreement == "DISAGREE":
        add_anomaly(
            "SOURCE_DISAGREEMENT",
            "warn",
            f"CGI (in_stock={snapshot.cgi.in_stock}) disagrees with BRA (in_stock={snapshot.bra.in_stock})",
            {"cgi_in_stock": snapshot.cgi.in_stock, "bra_in_stock": snapshot.bra.in_stock},
        )
    elif source_agreement == "SINGLE_SOURCE":
        failed = "BRA" if snapshot.cgi.ok else "CGI"
        err_txt = snapshot.bra.error if failed == "BRA" else snapshot.cgi.error
        add_anomaly(
            "PARTIAL_FEED_OUTAGE",
            "warn",
            f"{failed} feed unavailable ({err_txt or 'error'}); running on single tracker",
            failed,
        )

    for src_key, age_s in feed_ages.items():
        if age_s is not None and age_s > 900.0:
            add_anomaly(
                "STALE_FEED",
                "warn",
                f"{src_key.upper()} feed timestamp is {age_s / 60.0:.1f} min old",
                age_s,
            )

    if state.consecutive_errors >= 3:
        add_anomaly(
            "CONSECUTIVE_SCAN_ERRORS",
            "error",
            f"{state.consecutive_errors} consecutive scan errors recorded",
            state.consecutive_errors,
        )

    # 2. Spread / Deal rating & premium anomalies
    deal_rating = "UNKNOWN"
    if snapshot.spread is not None:
        sp = snapshot.spread
        if sp.sticker_delta <= -0.005:
            deal_rating = "STRONG_BUY"
            add_anomaly(
                "BELOW_SPOT_STICKER",
                "opportunity",
                f"Costco sticker (${sp.maple_price:,.2f}) is ${abs(sp.sticker_delta):,.2f} below gold spot",
                sp.sticker_pct,
            )
        elif sp.net_pct <= -2.0:
            deal_rating = "STRONG_BUY"
            add_anomaly(
                "DEEP_BELOW_SPOT_NET",
                "opportunity",
                f"Net price (${sp.net_price:,.2f}) is {abs(sp.net_pct):.2f}% below live gold spot",
                sp.net_pct,
            )
        elif sp.net_delta <= -0.005:
            deal_rating = "GOOD_VALUE"
        elif sp.net_pct <= 1.0:
            deal_rating = "FAIR"
        else:
            deal_rating = "EXPENSIVE"

        if sp.sticker_pct >= 6.0:
            add_anomaly(
                "PREMIUM_SPIKE",
                "warn",
                f"Sticker premium is elevated at +{sp.sticker_pct:.2f}% over spot",
                sp.sticker_pct,
            )

    if snapshot.spot_change_pct is not None and abs(snapshot.spot_change_pct) >= 2.5:
        add_anomaly(
            "SPOT_VOLATILITY_SPIKE",
            "info",
            f"Intraday gold spot swing of {snapshot.spot_change_pct:+.2f}%",
            snapshot.spot_change_pct,
        )

    # 3. 14-day Trend & Z-Score Outlier Analytics
    trend_14d: dict[str, Any] | None = None
    valid_series = [
        (idx, p)
        for idx, p in enumerate(snapshot.daily_history_14d)
        if p.price is not None and math.isfinite(p.price) and p.price > 0
    ]
    if valid_series:
        prices = [float(p.price) for _, p in valid_series if p.price is not None]
        n = len(prices)
        min_p = min(prices)
        max_p = max(prices)
        mean_p = sum(prices) / n
        variance = sum((v - mean_p) ** 2 for v in prices) / n if n > 1 else 0.0
        stddev_p = math.sqrt(max(0.0, variance))
        curr_p = (
            float(snapshot.maple_price)
            if (
                snapshot.maple_price is not None
                and isinstance(snapshot.maple_price, (int, float))
                and math.isfinite(float(snapshot.maple_price))
                and snapshot.maple_price > 0
            )
            else prices[-1]
        )
        range_usd = round(max_p - min_p, 2)
        range_pos = round(((curr_p - min_p) / range_usd) * 100.0, 1) if range_usd >= 0.01 else 50.0
        z_score = round((curr_p - mean_p) / stddev_p, 2) if stddev_p >= 0.01 else 0.0

        # OLS linear slope (USD/day) across valid points
        slope = 0.0
        if n >= 2:
            xs = [float(idx) for idx, _ in valid_series]
            x_mean = sum(xs) / n
            denom = sum((x - x_mean) ** 2 for x in xs)
            if denom > 0:
                slope = sum((x - x_mean) * (y - mean_p) for x, y in zip(xs, prices)) / denom
        slope_r = round(slope, 2)
        regime = "FALLING" if slope_r <= -1.0 else ("RISING" if slope_r >= 1.0 else "FLAT")

        net_14d_usd = round(prices[-1] - prices[0], 2)
        net_14d_pct = round((net_14d_usd / prices[0]) * 100.0, 2) if prices[0] > 0 else 0.0
        observed_days = sum(1 for _, p in valid_series if p.observed)
        net_factor = 1.0 - (config.rewards_pct / 100.0) + (config.tax_pct / 100.0)

        trend_14d = {
            "total_days": len(snapshot.daily_history_14d),
            "observed_days": observed_days,
            "rewards_pct": round(config.rewards_pct, 2),
            "min_price": round(min_p, 2),
            "max_price": round(max_p, 2),
            "mean_price": round(mean_p, 2),
            "net_min_price": round(min_p * net_factor, 2),
            "net_max_price": round(max_p * net_factor, 2),
            "net_current_price": round(curr_p * net_factor, 2),
            "stddev_price": round(stddev_p, 2),
            "range_usd": range_usd,
            "range_position_pct": range_pos,
            "z_score": z_score,
            "net_change_usd": net_14d_usd,
            "net_change_pct": net_14d_pct,
            "slope_usd_per_day": slope_r,
            "trend_regime": regime,
        }

        if n >= 3 and z_score <= -1.5:
            add_anomaly(
                "PRICE_DROP_OUTLIER",
                "opportunity",
                f"Maple price (${curr_p:,.2f}) is {abs(z_score):.2f}σ below 14-day mean (${mean_p:,.2f})",
                z_score,
            )
        elif n >= 3 and z_score >= 1.5:
            add_anomaly(
                "PRICE_SURGE_OUTLIER",
                "warn",
                f"Maple price (${curr_p:,.2f}) is +{z_score:.2f}σ above 14-day mean (${mean_p:,.2f})",
                z_score,
            )

    if snapshot.error:
        health = "error"
    elif source_agreement in ("DISAGREE", "SINGLE_SOURCE") or any(
        a["severity"] in ("warn", "error") for a in anomalies
    ):
        health = "degraded"
    else:
        health = "ok"

    diag = {
        "health": health,
        "deal_rating": deal_rating,
        "cadence_mode": mode,
        "recommended_interval_sec": effective_interval,
        "drip_watch_active": drip_active,
        "drip_remaining_sec": drip_rem,
        "source_agreement": source_agreement,
        "feed_ages_sec": feed_ages,
        "state_health": {
            "total_scans": state.total_scans,
            "consecutive_errors": state.consecutive_errors,
            "last_ok_epoch": state.last_ok_epoch,
            "last_error": state.last_error,
        },
        "trend_14d": trend_14d,
        "anomalies": anomalies,
    }
    snapshot.diagnostics = diag
    return diag


def evaluate_transition(
    snapshot: ScanSnapshot,
    state: MonitorState,
    config: PulseConfig,
    history_cache_path: Path | None = None,
) -> list[AlertEvent]:
    """Update MonitorState (including trend history & error health) and return any AlertEvents."""
    state.total_scans += 1
    if snapshot.error:
        state.consecutive_errors += 1
        state.last_error = snapshot.error
        state.last_error_epoch = snapshot.timestamp_epoch
        compute_diagnostics(snapshot, state, config)
        return []

    state.consecutive_errors = 0
    state.last_ok_epoch = snapshot.timestamp_epoch
    state.last_error = None

    events: list[AlertEvent] = []
    drip_was_active, _ = is_in_drip_watch(snapshot.timestamp_epoch, state, config)

    prev_live_maple = state.cur_match_maple_price
    live_price_dropped = bool(
        snapshot.in_stock
        and config.notify_price_drop
        and prev_live_maple is not None
        and snapshot.maple_price is not None
        and snapshot.maple_price < prev_live_maple - 0.01
    )

    trend = update_and_compute_trend(
        snapshot,
        state,
        mutate_state=True,
        history_cache_path=history_cache_path,
    )

    if snapshot.maple_price is not None:
        state.last_maple_price = snapshot.maple_price

    coin_label = snapshot.product_name or snapshot.short_name
    action_label = f"Open Costco {snapshot.sku}" if snapshot.sku else "Open Costco"

    if snapshot.in_stock:
        win_key = _window_key(snapshot)
        restock_triggered = False
        if state.was_in_stock is False:
            restock_triggered = True
        elif (
            state.was_in_stock is None
            and config.notify_initial_in_stock
            and state.last_alerted_window_key != win_key
        ):
            restock_triggered = True

        if restock_triggered:
            state.last_alerted_window_key = win_key
            price_tag = f" (${snapshot.maple_price:,.2f})" if snapshot.maple_price else ""
            prefix = "⚡ DRIP RESTOCK" if drip_was_active else "🟢 IN STOCK"
            title = f"{prefix}: {coin_label}{price_tag}"
            body = format_spread_summary(snapshot, config)
            events.append(
                AlertEvent(
                    kind="restock",
                    title=title,
                    body=body,
                    url=snapshot.product_url or config.product_url,
                    is_drip=drip_was_active,
                    coin_key=snapshot.coin_key,
                    action_label=action_label,
                    meta={"window_key": win_key},
                )
            )
        elif live_price_dropped and snapshot.maple_price is not None and prev_live_maple is not None:
            drop_usd = prev_live_maple - snapshot.maple_price
            closer_tag = (
                " — CLOSER TO SPOT"
                if (trend and trend.spot_convergence in ("CLOSER TO SPOT", "DEEPER BELOW SPOT"))
                else ""
            )
            title = (
                f"📉 PRICE DROPPED -${drop_usd:,.2f}: {snapshot.short_name} "
                f"(${snapshot.maple_price:,.2f}){closer_tag}"
            )
            body = format_spread_summary(snapshot, config)
            events.append(
                AlertEvent(
                    kind="price_drop",
                    title=title,
                    body=body,
                    url=snapshot.product_url or config.product_url,
                    coin_key=snapshot.coin_key,
                    action_label=action_label,
                    meta={"prev_price": prev_live_maple, "new_price": snapshot.maple_price},
                )
            )
        elif (
            config.notify_below_spot
            and snapshot.spread is not None
            and state.was_net_below_spot is False
            and snapshot.spread.net_status == "BELOW SPOT"
        ):
            title = f"📉 BELOW SPOT (Net): {snapshot.short_name} (${snapshot.spread.net_price:,.2f})"
            body = format_spread_summary(snapshot, config)
            events.append(
                AlertEvent(
                    kind="below_spot",
                    title=title,
                    body=body,
                    url=snapshot.product_url or config.product_url,
                    coin_key=snapshot.coin_key,
                    action_label=action_label,
                )
            )

        state.last_in_stock_epoch = snapshot.timestamp_epoch
        state.sellout_epoch = None
        if snapshot.spread is not None:
            state.was_net_below_spot = snapshot.spread.net_status == "BELOW SPOT"
    else:
        if state.was_in_stock is True:
            state.sellout_epoch = snapshot.timestamp_epoch
        state.was_net_below_spot = None

    state.was_in_stock = snapshot.in_stock
    compute_diagnostics(snapshot, state, config)
    return events


def recommended_multi_interval(
    now_utc: datetime,
    mstate: MultiMonitorState,
    config: PulseConfig,
) -> tuple[int, str]:
    """Enter 30s DRIP WATCH whenever ANY tracked coin is inside its post-sellout window."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    now_epoch = now_utc.timestamp()

    best_rem = 0
    for st in mstate.coins.values():
        active, rem = is_in_drip_watch(now_epoch, st, config)
        if active and rem > best_rem:
            best_rem = rem

    if best_rem > 0:
        mins_left = max(1, math.ceil(best_rem / 60))
        return max(15, int(config.drip_interval_sec)), f"DRIP WATCH ({mins_left}m left)"

    now_et = now_utc.astimezone(ET_ZONE)
    if 11 <= now_et.hour < 14:
        return max(15, int(config.peak_interval_sec)), "PEAK 11A–2P ET"

    return max(15, int(config.interval_sec)), "STANDARD"


def evaluate_multi_transition(
    multi: MultiScanSnapshot,
    mstate: MultiMonitorState,
    config: PulseConfig,
    cache_dir: Path | None = None,
) -> list[AlertEvent]:
    all_events: list[AlertEvent] = []
    for key, snap in multi.coins.items():
        h_path = (
            (cache_dir / ("daily_history.json" if key == "maple" else f"daily_history_{key}.json"))
            if cache_dir is not None
            else None
        )
        all_events.extend(evaluate_transition(snap, mstate.get(key), config, history_cache_path=h_path))
    return all_events

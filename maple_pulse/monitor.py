"""Adaptive restock state machine, price/spot trend engine, and cadence scheduler."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from .models import (
    AlertEvent,
    DailyPricePoint,
    PulseConfig,
    ScanSnapshot,
    TrendVerdict,
    default_state_path,
)

ET_ZONE = ZoneInfo("America/New_York")


def default_history_cache_path() -> Path:
    return default_state_path().parent / "daily_history.json"


def sync_daily_history_cache(
    snapshot: ScanSnapshot,
    write: bool = True,
    cache_path: Path | None = None,
) -> list[DailyPricePoint]:
    """Persist fresh 14-day daily price points or hydrate from cache if CGI hiccuped."""
    path = cache_path or default_history_cache_path()
    if snapshot.daily_history_14d:
        if write:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".json.tmp")
                payload = [p.to_dict() for p in snapshot.daily_history_14d]
                tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, path)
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

    @classmethod
    def load(cls, path: Path | None = None) -> "MonitorState":
        st_path = path or default_state_path()
        if not st_path.exists():
            return cls()
        try:
            raw = json.loads(st_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return cls()
            valid = {f for f in cls.__dataclass_fields__}
            return cls(**{k: v for k, v in raw.items() if k in valid})
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self, path: Path | None = None) -> Path:
        st_path = path or default_state_path()
        st_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = st_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, st_path)
        return st_path


def update_and_compute_trend(
    snapshot: ScanSnapshot,
    state: MonitorState,
    mutate_state: bool = True,
) -> TrendVerdict | None:
    """Compare current (maple_price, spot_price) against the previous distinct data match.

    Never clobbers prev_match_* on duplicate polls where neither price nor spot moved.
    Falls back to CGI's historical restock window on cold start before a second live tick arrives.
    """
    if snapshot.error or snapshot.maple_price is None or snapshot.spot_price is None:
        sync_daily_history_cache(snapshot, write=False)
        return None

    sync_daily_history_cache(snapshot, write=mutate_state)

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


def evaluate_transition(
    snapshot: ScanSnapshot,
    state: MonitorState,
    config: PulseConfig,
) -> list[AlertEvent]:
    """Update MonitorState (including trend history) and return any AlertEvents to fire."""
    if snapshot.error:
        return []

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

    trend = update_and_compute_trend(snapshot, state, mutate_state=True)

    if snapshot.maple_price is not None:
        state.last_maple_price = snapshot.maple_price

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
            title = f"{prefix}: 2027 1 oz Gold Maple Leaf{price_tag}"
            body = format_spread_summary(snapshot, config)
            events.append(
                AlertEvent(
                    kind="restock",
                    title=title,
                    body=body,
                    url=config.product_url,
                    is_drip=drip_was_active,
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
                f"📉 PRICE DROPPED -${drop_usd:,.2f}: 2027 Gold Maple "
                f"(${snapshot.maple_price:,.2f}){closer_tag}"
            )
            body = format_spread_summary(snapshot, config)
            events.append(
                AlertEvent(
                    kind="price_drop",
                    title=title,
                    body=body,
                    url=config.product_url,
                    meta={"prev_price": prev_live_maple, "new_price": snapshot.maple_price},
                )
            )
        elif (
            config.notify_below_spot
            and snapshot.spread is not None
            and state.was_net_below_spot is False
            and snapshot.spread.net_status == "BELOW SPOT"
        ):
            title = f"📉 BELOW SPOT (Net): 2027 Gold Maple (${snapshot.spread.net_price:,.2f})"
            body = format_spread_summary(snapshot, config)
            events.append(
                AlertEvent(
                    kind="below_spot",
                    title=title,
                    body=body,
                    url=config.product_url,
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
    return events

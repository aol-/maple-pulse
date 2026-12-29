"""Adaptive restock state machine, persistence, and cadence scheduler."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .models import (
    AlertEvent,
    PulseConfig,
    ScanSnapshot,
    default_state_path,
)

ET_ZONE = ZoneInfo("America/New_York")


@dataclass
class MonitorState:
    was_in_stock: bool | None = None
    last_alerted_window_key: str | None = None
    last_in_stock_epoch: float | None = None
    sellout_epoch: float | None = None
    was_net_below_spot: bool | None = None
    last_maple_price: float | None = None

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


def format_spread_summary(snapshot: ScanSnapshot, config: PulseConfig) -> str:
    """Build a compact human-readable price & above/below spot line."""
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
    # Fallback bucket so restarts within the same live drop do not re-spam
    day_bucket = datetime.fromtimestamp(snapshot.timestamp_epoch, tz=timezone.utc).strftime("%Y-%m-%d")
    return f"live-{day_bucket}"


def evaluate_transition(
    snapshot: ScanSnapshot,
    state: MonitorState,
    config: PulseConfig,
) -> list[AlertEvent]:
    """Update MonitorState from snapshot and return any AlertEvents to fire."""
    if snapshot.error:
        return []

    events: list[AlertEvent] = []
    drip_was_active, _ = is_in_drip_watch(snapshot.timestamp_epoch, state, config)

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

"""Data models, configuration, and spot-spread calculations for Maple Pulse."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any
from urllib.parse import quote_plus

DEFAULT_SKU = "4201073060"
DEFAULT_ITEM_ID = "2135824"
DEFAULT_TARGET_YEAR = "2027"
DEFAULT_PRODUCT_NAME = "1 oz Gold Coin 2027 Royal Canadian Mint Maple Leaf"

COSTCO_PRODUCT_URL = (
    "https://www.costco.com/p/-/1-oz-gold-coin-2027-royal-canadian-mint-maple-leaf/4201073060"
)
COSTCO_SEARCH_URL = "https://www.costco.com/s?keyword=4201073060"

BUFFALO_SKU = "4000430540"
BUFFALO_ITEM_ID = "2026791"
BUFFALO_PRODUCT_NAME = "1 oz American Buffalo Gold Coin"
BUFFALO_PRODUCT_URL = (
    "https://www.costco.com/p/-/2026-1-oz-american-buffalo-gold-coin/4000430540"
)

BRA_STATUS_URL = "https://bullionrestockalerts.com/status.json"
CGI_ITEM_URL_TEMPLATE = "https://costcogoldinventory.com/online-inventory/{item_id}"
PAXG_SPOT_URL = "https://api.coinbase.com/v2/prices/PAXG-USD/spot"


@dataclass(frozen=True)
class CoinTarget:
    key: str
    short_name: str
    product_name: str
    sku: str
    item_id: str
    target_year: str
    product_url: str
    search_query: str
    match_phrases: tuple[str, ...]
    exclude_words: tuple[str, ...] = ("silver", "round", "tube", "bar", "pamp", "gram")

    @property
    def search_url(self) -> str:
        return f"https://www.costco.com/s?keyword={quote_plus(self.search_query)}"

    @property
    def cgi_url(self) -> str:
        return CGI_ITEM_URL_TEMPLATE.format(item_id=self.item_id)


COIN_TARGETS: dict[str, CoinTarget] = {
    "maple": CoinTarget(
        key="maple",
        short_name="2027 RCM Gold Maple",
        product_name=DEFAULT_PRODUCT_NAME,
        sku=DEFAULT_SKU,
        item_id=DEFAULT_ITEM_ID,
        target_year=DEFAULT_TARGET_YEAR,
        product_url=COSTCO_PRODUCT_URL,
        search_query=DEFAULT_SKU,
        match_phrases=("maple leaf",),
        exclude_words=("silver", "round", "tube", "bar", "pamp", "gram"),
    ),
    "buffalo": CoinTarget(
        key="buffalo",
        short_name="1 oz US Gold Buffalo",
        product_name=BUFFALO_PRODUCT_NAME,
        sku=BUFFALO_SKU,
        item_id=BUFFALO_ITEM_ID,
        target_year="",  # Catch both 2026 and upcoming 2027 US Mint Gold Buffalo coins
        product_url=BUFFALO_PRODUCT_URL,
        search_query="American Buffalo Gold Coin",
        match_phrases=("american buffalo", "buffalo gold coin", "gold buffalo"),
        exclude_words=("silver", "round", "tube", "bar", "pamp", "gram"),
    ),
}


def atomic_write_text(path: Path, content: str, mode: int | None = None) -> None:
    """Atomically write UTF-8 text via a unique temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def default_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "maple-pulse" / "config.json"


def default_state_path() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "maple-pulse" / "state.json"


def default_multi_state_path() -> Path:
    return default_state_path().parent / "multi_state.json"


def _coerce_typed_field(raw_val: Any, default_val: Any) -> Any:
    """Validate/coerce loaded JSON field against dataclass default type (rejecting bool-as-number & NaN/Inf)."""
    if isinstance(default_val, bool):
        return raw_val if isinstance(raw_val, bool) else default_val
    if isinstance(default_val, int):
        if isinstance(raw_val, bool) or not isinstance(raw_val, int):
            return default_val
        return raw_val
    if isinstance(default_val, float):
        if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
            return default_val
        fval = float(raw_val)
        return fval if math.isfinite(fval) else default_val
    if isinstance(default_val, str):
        return raw_val if isinstance(raw_val, str) else default_val
    return raw_val


@dataclass
class PulseConfig:
    sku: str = DEFAULT_SKU
    item_id: str = DEFAULT_ITEM_ID
    target_year: str = DEFAULT_TARGET_YEAR
    product_name: str = DEFAULT_PRODUCT_NAME
    product_url: str = COSTCO_PRODUCT_URL
    interval_sec: int = 90
    peak_interval_sec: int = 45
    drip_interval_sec: int = 30
    drip_window_sec: int = 1200  # 20-minute post-sellout cart-expiration watch
    rewards_pct: float = 3.0  # Costco Executive 2% + 1% cashback card default
    tax_pct: float = 0.0
    sound_enabled: bool = True
    notify_below_spot: bool = True
    notify_price_drop: bool = True
    notify_initial_in_stock: bool = True
    webhook_url: str = ""
    http_timeout_sec: float = 8.0
    bg_position: str = "top-right"  # top-right | bottom-right | top-left | bottom-left
    bg_scale: float = 1.0

    @property
    def search_url(self) -> str:
        return f"https://www.costco.com/s?keyword={self.sku}"

    @property
    def cgi_url(self) -> str:
        return CGI_ITEM_URL_TEMPLATE.format(item_id=self.item_id)

    @classmethod
    def load(cls, path: Path | None = None) -> "PulseConfig":
        cfg_path = path or default_config_path()
        data: dict[str, Any] = {}
        if cfg_path.exists():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}
        defaults = cls()
        filtered: dict[str, Any] = {}
        for k, v in data.items():
            if k in cls.__dataclass_fields__:
                filtered[k] = _coerce_typed_field(v, getattr(defaults, k))
        cfg = cls(**filtered)
        cfg.interval_sec = max(15, cfg.interval_sec)
        cfg.peak_interval_sec = max(15, cfg.peak_interval_sec)
        cfg.drip_interval_sec = max(15, cfg.drip_interval_sec)
        cfg.drip_window_sec = max(0, cfg.drip_window_sec)
        cfg.http_timeout_sec = max(1.0, min(60.0, cfg.http_timeout_sec))
        cfg.bg_scale = max(0.6, min(2.0, cfg.bg_scale))
        if cfg.bg_position not in ("top-right", "bottom-right", "top-left", "bottom-left"):
            cfg.bg_position = defaults.bg_position
        env_webhook = os.environ.get("MAPLE_PULSE_WEBHOOK_URL", "").strip()
        if env_webhook and not cfg.webhook_url:
            cfg.webhook_url = env_webhook
        return cfg

    def save(self, path: Path | None = None) -> Path:
        cfg_path = path or default_config_path()
        payload = asdict(self)
        atomic_write_text(cfg_path, json.dumps(payload, indent=2) + "\n")
        return cfg_path


@dataclass(frozen=True)
class SpreadVerdict:
    maple_price: float
    spot_price: float
    rewards_pct: float
    tax_pct: float
    sticker_delta: float
    sticker_pct: float
    sticker_status: str
    net_price: float
    net_delta: float
    net_pct: float
    net_status: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def format_rewards_label(rewards_pct: float, short: bool = False) -> str:
    """Return a concise human label for common Costco cashback/rewards tiers."""
    if abs(rewards_pct - 1.0) < 0.05:
        return "1%" if short else "1% Card"
    if abs(rewards_pct - 2.0) < 0.05:
        return "2%" if short else "2% Exec"
    if abs(rewards_pct - 3.0) < 0.05:
        return "3%" if short else "3% Exec+1%"
    if abs(rewards_pct - 4.0) < 0.05:
        return "4%" if short else "4% Exec+2%"
    return f"{rewards_pct:g}%"


def _classify_delta(delta: float) -> str:
    if delta < -0.005:
        return "BELOW SPOT"
    if delta > 0.005:
        return "ABOVE SPOT"
    return "AT SPOT"


def compute_spread(
    maple_price: float,
    spot_price: float,
    rewards_pct: float = 3.0,
    tax_pct: float = 0.0,
) -> SpreadVerdict:
    """Compare Costco sticker price and net-after-rewards price against 1 oz gold spot."""
    for label, val in (
        ("maple_price", maple_price),
        ("spot_price", spot_price),
        ("rewards_pct", rewards_pct),
        ("tax_pct", tax_pct),
    ):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"{label} must be a finite number")
    if spot_price <= 0:
        raise ValueError("spot_price must be positive")
    if maple_price <= 0:
        raise ValueError("maple_price must be positive")

    sticker_delta = maple_price - spot_price
    sticker_pct = (sticker_delta / spot_price) * 100.0
    sticker_status = _classify_delta(sticker_delta)

    net_price = maple_price * (1.0 - (rewards_pct / 100.0) + (tax_pct / 100.0))
    net_delta = net_price - spot_price
    net_pct = (net_delta / spot_price) * 100.0
    net_status = _classify_delta(net_delta)

    return SpreadVerdict(
        maple_price=round(maple_price, 2),
        spot_price=round(spot_price, 2),
        rewards_pct=round(rewards_pct, 2),
        tax_pct=round(tax_pct, 2),
        sticker_delta=round(sticker_delta, 2),
        sticker_pct=round(sticker_pct, 2),
        sticker_status=sticker_status,
        net_price=round(net_price, 2),
        net_delta=round(net_delta, 2),
        net_pct=round(net_pct, 2),
        net_status=net_status,
    )


@dataclass(frozen=True)
class TrendVerdict:
    prev_maple_price: float | None
    prev_maple_source: str
    price_delta: float | None
    price_pct: float | None
    price_direction: str  # "DECREASED" | "INCREASED" | "UNCHANGED" | "NO PRIOR DATA"
    prev_spot_price: float | None
    spot_match_source: str  # "prev match" | "prev drop" | ""
    curr_gap_usd: float
    prev_gap_usd: float | None
    gap_delta_usd: float | None
    curr_sticker_pct: float
    prev_sticker_pct: float | None
    gap_delta_pct_pts: float | None
    spot_convergence: str  # "CLOSER TO SPOT" | "DEEPER BELOW SPOT" | "FURTHER FROM SPOT" | "GAP UNCHANGED" | "NO PRIOR MATCH"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DailyPricePoint:
    date_iso: str
    label: str
    price: float | None
    open_price: float | None = None
    high_price: float | None = None
    low_price: float | None = None
    observed: bool = False
    delta_usd: float | None = None
    delta_pct: float | None = None
    direction: str = "FLAT"  # "DOWN" | "UP" | "FLAT"
    spot_price: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SourceReading:
    source: str
    ok: bool
    in_stock: bool | None = None
    maple_price: float | None = None
    spot_price: float | None = None
    spot_change_pct: float | None = None
    checked_epoch: float | None = None
    in_stock_since_epoch: float | None = None
    status_text: str = ""
    last_drop_summary: str = ""
    prev_window_price: float | None = None
    prev_window_premium_pct: float | None = None
    prev_window_date_label: str = ""
    daily_history_14d: list[DailyPricePoint] = field(default_factory=list)
    matched_url: str = ""
    matched_name: str = ""
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["daily_history_14d"] = [p.to_dict() for p in self.daily_history_14d]
        return d


@dataclass
class ScanSnapshot:
    timestamp_epoch: float
    in_stock: bool
    status_headline: str
    in_stock_since_epoch: float | None
    last_drop_summary: str
    maple_price: float | None
    price_is_live: bool
    spot_price: float | None
    spot_change_pct: float | None
    spot_source: str
    spread: SpreadVerdict | None
    cgi: SourceReading
    bra: SourceReading
    trend: TrendVerdict | None = None
    daily_history_14d: list[DailyPricePoint] = field(default_factory=list)
    diagnostics: dict[str, Any] | None = None
    error: str | None = None
    coin_key: str = "maple"
    short_name: str = "2027 RCM Gold Maple"
    product_name: str = DEFAULT_PRODUCT_NAME
    sku: str = DEFAULT_SKU
    item_id: str = DEFAULT_ITEM_ID
    product_url: str = COSTCO_PRODUCT_URL
    search_url: str = COSTCO_SEARCH_URL

    def to_dict(self) -> dict[str, Any]:
        return {
            "coin_key": self.coin_key,
            "short_name": self.short_name,
            "product_name": self.product_name,
            "sku": self.sku,
            "item_id": self.item_id,
            "product_url": self.product_url,
            "search_url": self.search_url,
            "timestamp_epoch": self.timestamp_epoch,
            "in_stock": self.in_stock,
            "status_headline": self.status_headline,
            "in_stock_since_epoch": self.in_stock_since_epoch,
            "last_drop_summary": self.last_drop_summary,
            "maple_price": self.maple_price,
            "price_is_live": self.price_is_live,
            "spot_price": self.spot_price,
            "spot_change_pct": self.spot_change_pct,
            "spot_source": self.spot_source,
            "spread": self.spread.to_dict() if self.spread else None,
            "trend": self.trend.to_dict() if self.trend else None,
            "daily_history_14d": [p.to_dict() for p in self.daily_history_14d],
            "diagnostics": self.diagnostics,
            "cgi": self.cgi.to_dict(),
            "bra": self.bra.to_dict(),
            "error": self.error,
        }


@dataclass
class MultiScanSnapshot:
    timestamp_epoch: float
    spot_price: float | None
    spot_change_pct: float | None
    spot_source: str
    coins: dict[str, ScanSnapshot] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        primary = self.coins.get("maple") or next(iter(self.coins.values()), None)
        out: dict[str, Any] = primary.to_dict() if primary is not None else {}
        out["timestamp_epoch"] = self.timestamp_epoch
        out["spot_price"] = self.spot_price
        out["spot_change_pct"] = self.spot_change_pct
        out["spot_source"] = self.spot_source
        out["coins"] = {k: v.to_dict() for k, v in self.coins.items()}
        return out


@dataclass
class AlertEvent:
    kind: str  # "restock" | "below_spot" | "price_drop" | "test"
    title: str
    body: str
    url: str = COSTCO_PRODUCT_URL
    is_drip: bool = False
    coin_key: str = "maple"
    action_label: str = "Open Costco"
    meta: dict[str, Any] = field(default_factory=dict)

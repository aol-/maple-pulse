"""Compliant dual-source stock & live gold spot scanner.

Queries public HTTP-200 aggregator feeds (Bullion Restock Alerts JSON +
Costco Gold Inventory JSON-LD/HTML + Coinbase PAXG-USD spot fallback) without
scraping or challenging Kasada-protected Costco endpoints.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import html as html_lib
import json
import math
import re
import time
from typing import Any, Callable, Sequence
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

from .models import (
    BRA_STATUS_URL,
    CGI_ITEM_URL_TEMPLATE,
    COIN_TARGETS,
    DEFAULT_ITEM_ID,
    DEFAULT_SKU,
    DEFAULT_TARGET_YEAR,
    PAXG_SPOT_URL,
    CoinTarget,
    DailyPricePoint,
    MultiScanSnapshot,
    PulseConfig,
    ScanSnapshot,
    SourceReading,
    compute_spread,
)

ET_ZONE = ZoneInfo("America/New_York")

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


MAX_HTTP_BYTES = 4 * 1024 * 1024  # 4 MiB hard cap against runaway upstream payloads


def _http_get_text(
    url: str,
    timeout: float = 8.0,
    max_bytes: int = MAX_HTTP_BYTES,
    retries: int = 1,
    retry_delay_sec: float = 0.4,
) -> str:
    last_exc: Exception | None = None
    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json,text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Cache-Control": "no-cache",
                "Connection": "close",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ValueError(f"Upstream response exceeded {max_bytes} byte safety cap")
            return raw.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_exc = exc
            # Only retry transient 5xx / 429 responses
            if attempt + 1 < attempts and exc.code in (429, 500, 502, 503, 504):
                time.sleep(retry_delay_sec)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                time.sleep(retry_delay_sec)
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        cleaned = value.replace("$", "").replace(",", "").strip()
        try:
            num = float(cleaned)
            return num if math.isfinite(num) else None
        except ValueError:
            return None
    return None


def _matches_coin_text(name: str, metal: str, target: CoinTarget) -> bool:
    name_l = name.lower()
    if metal and metal.lower() != "gold":
        return False
    for excl in target.exclude_words:
        if re.search(rf"\b{re.escape(excl)}\b", name_l):
            return False
    if not any(phrase in name_l for phrase in target.match_phrases):
        return False
    if target.target_year and target.target_year not in name:
        return False
    return True


def _is_target_bra_item(
    item: dict[str, Any],
    sku: str = DEFAULT_SKU,
    item_id: str = DEFAULT_ITEM_ID,
    target_year: str = DEFAULT_TARGET_YEAR,
    target: CoinTarget | None = None,
) -> bool:
    eff = target or CoinTarget(
        key="custom",
        short_name="Custom Coin",
        product_name="Custom Coin",
        sku=sku,
        item_id=item_id,
        target_year=target_year,
        product_url="",
        search_query=sku,
        match_phrases=("maple leaf",),
    )

    name = str(item.get("name", ""))
    name_l = name.lower()
    url = str(item.get("url", ""))
    metal = str(item.get("metal", "")).lower()

    if metal == "silver" or any(re.search(rf"\b{re.escape(w)}\b", name_l) for w in eff.exclude_words):
        return False

    if eff.sku and re.search(rf"(?<!\d){re.escape(eff.sku)}(?!\d)", url):
        return True
    if eff.item_id and re.search(rf"(?<!\d){re.escape(eff.item_id)}(?!\d)", url):
        return True

    return _matches_coin_text(name, metal or "gold", eff)


def parse_bra_payload(
    data: dict[str, Any],
    sku: str = DEFAULT_SKU,
    item_id: str = DEFAULT_ITEM_ID,
    target_year: str = DEFAULT_TARGET_YEAR,
    target: CoinTarget | None = None,
) -> SourceReading:
    """Parse https://bullionrestockalerts.com/status.json for a specific CoinTarget."""
    if not isinstance(data, dict):
        return SourceReading(source="BRA", ok=False, error="Invalid JSON payload")

    eff = target or CoinTarget(
        key="maple",
        short_name="2027 RCM Gold Maple",
        product_name="1 oz Gold Coin 2027 Royal Canadian Mint Maple Leaf",
        sku=sku,
        item_id=item_id,
        target_year=target_year,
        product_url="",
        search_query=sku,
        match_phrases=("maple leaf",),
    )

    spot_obj = data.get("spot") if isinstance(data.get("spot"), dict) else {}
    spot_gold = _to_float(spot_obj.get("gold"))
    spot_chg = _to_float(spot_obj.get("gold_chg"))
    checked = _to_float(data.get("checked"))

    in_stock_list = data.get("in_stock")
    matches: list[dict[str, Any]] = []
    if isinstance(in_stock_list, list):
        for entry in in_stock_list:
            if isinstance(entry, dict) and _is_target_bra_item(entry, target=eff):
                matches.append(entry)

    in_stock = len(matches) > 0
    since_vals = [_to_float(m.get("since")) for m in matches]
    valid_since = [s for s in since_vals if s is not None]
    since_epoch = min(valid_since) if valid_since else None

    matched_url = str(matches[0].get("url", "")).strip() if matches else ""
    matched_name = str(matches[0].get("name", "")).strip() if matches else ""

    last_summary = ""
    last_by_name = data.get("last_by_name")
    if isinstance(last_by_name, dict):
        for key, info in last_by_name.items():
            if _matches_coin_text(str(key), "gold", eff):
                if isinstance(info, dict):
                    when = str(info.get("when", "")).strip()
                    lasted = str(info.get("lasted", "")).strip()
                    if when and lasted:
                        last_summary = f"{when} ET (lasted {lasted})"
                    elif when:
                        last_summary = f"{when} ET"
                break

    status_text = "In stock on Costco.com" if in_stock else "Out of stock"
    return SourceReading(
        source="BRA",
        ok=True,
        in_stock=in_stock,
        maple_price=None,
        spot_price=spot_gold,
        spot_change_pct=spot_chg,
        checked_epoch=checked,
        in_stock_since_epoch=since_epoch,
        status_text=status_text,
        last_drop_summary=last_summary,
        matched_url=matched_url,
        matched_name=matched_name,
    )


def _extract_product_ld(html: str) -> dict[str, Any] | None:
    for match in re.finditer(
        r'<script\s+type="application/ld\+json"[^>]*>(.*?)</script>',
        html,
        re.IGNORECASE | re.DOTALL,
    ):
        raw = match.group(1).strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        candidates: list[Any] = []
        if isinstance(obj, dict):
            if isinstance(obj.get("@graph"), list):
                candidates.extend(obj["@graph"])
            candidates.append(obj)
        elif isinstance(obj, list):
            candidates.extend(obj)
        for node in candidates:
            if isinstance(node, dict) and node.get("@type") == "Product":
                return node
    return None


def _parse_iso_dt(raw_iso: str) -> datetime | None:
    val = (raw_iso or "").strip()
    if not val:
        return None
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _parse_iso_epoch(raw_iso: str) -> float | None:
    dt = _parse_iso_dt(raw_iso)
    return dt.timestamp() if dt is not None else None


def extract_14d_daily_history(
    html: str,
    now_epoch: float | None = None,
    days: int = 14,
) -> list[DailyPricePoint]:
    """Build a contiguous ET 14-day daily Maple price series from CGI #product-data."""
    periods: list[tuple[datetime, datetime, float]] = []
    spot_by_day: dict[date, float] = {}
    as_of_dt: datetime | None = None

    pdata_match = re.search(
        r'<script\s+type="application/json"\s+id="product-data"[^>]*>(.*?)</script>',
        html,
        re.IGNORECASE | re.DOTALL,
    )
    if pdata_match:
        try:
            pdata = json.loads(pdata_match.group(1))
            if isinstance(pdata, dict):
                as_of_dt = _parse_iso_dt(str(pdata.get("asOf", "")))
                raw_periods = pdata.get("periods")
                if isinstance(raw_periods, list):
                    for item in raw_periods:
                        if not isinstance(item, dict):
                            continue
                        st = _parse_iso_dt(str(item.get("start", "")))
                        fn = _parse_iso_dt(str(item.get("finish", ""))) or st
                        pr = _to_float(item.get("price"))
                        if st is not None and fn is not None and pr is not None and pr > 0:
                            periods.append((st, max(st, fn), round(pr, 2)))
                raw_spots = pdata.get("spotDaily")
                if isinstance(raw_spots, list):
                    for sp in raw_spots:
                        if not isinstance(sp, dict):
                            continue
                        dt_sp = _parse_iso_dt(str(sp.get("at", "")))
                        pr_sp = _to_float(sp.get("price"))
                        if dt_sp is not None and pr_sp is not None and pr_sp > 0:
                            # spotDaily timestamps are UTC midnight markers for that calendar date
                            spot_by_day[dt_sp.date()] = round(pr_sp, 2)
        except ValueError:
            pass

    # Fallback: parse <ol class="restock-event-list"> if #product-data missing
    if not periods:
        for ol in re.finditer(
            r'<ol\s+class="restock-event-list[^"]*"[^>]*>(.*?)</ol>',
            html,
            re.IGNORECASE | re.DOTALL,
        ):
            for li in re.findall(r"<li>(.*?)</li>", ol.group(1), re.IGNORECASE | re.DOTALL):
                dt_m = re.search(r'datetime="([^"]+)"', li, re.IGNORECASE)
                pr_m = re.search(
                    r'<div\s+class="event-price"[^>]*>\s*\$([0-9,]+\.[0-9]{2})',
                    li,
                    re.IGNORECASE,
                )
                if dt_m and pr_m:
                    dt_v = _parse_iso_dt(dt_m.group(1))
                    pr_v = _to_float(pr_m.group(1))
                    if dt_v is not None and pr_v is not None and pr_v > 0:
                        periods.append((dt_v, dt_v, round(pr_v, 2)))

    if not periods:
        return []

    periods.sort(key=lambda t: t[0])

    if now_epoch is not None:
        end_day = datetime.fromtimestamp(now_epoch, tz=timezone.utc).astimezone(ET_ZONE).date()
    elif as_of_dt is not None:
        end_day = as_of_dt.astimezone(ET_ZONE).date()
    else:
        end_day = datetime.now(ET_ZONE).date()

    span_days = max(2, int(days))
    window_days = [end_day - timedelta(days=(span_days - 1 - i)) for i in range(span_days)]
    first_day = window_days[0]

    # Carry-in price from the latest stock window strictly before the 14-day window
    carry_in_price: float | None = None
    for st, fn, pr in periods:
        if fn.astimezone(ET_ZONE).date() < first_day or st.astimezone(ET_ZONE).date() < first_day:
            carry_in_price = pr

    # Pre-convert periods to ET date bounds
    et_periods = [
        (st.astimezone(ET_ZONE).date(), fn.astimezone(ET_ZONE).date(), pr)
        for st, fn, pr in periods
    ]

    points: list[DailyPricePoint] = []
    carry_price = carry_in_price
    prev_effective = carry_in_price

    for day in window_days:
        day_prices = [pr for (d_start, d_end, pr) in et_periods if d_start <= day <= d_end]
        if day_prices:
            observed = True
            open_p = day_prices[0]
            close_p = day_prices[-1]
            high_p = max(day_prices)
            low_p = min(day_prices)
            eff_price: float | None = close_p
            carry_price = close_p
        else:
            observed = False
            open_p = high_p = low_p = None
            eff_price = carry_price

        delta_usd: float | None = None
        delta_pct: float | None = None
        direction = "FLAT"
        if eff_price is not None and prev_effective is not None and prev_effective > 0:
            delta_usd = round(eff_price - prev_effective, 2)
            delta_pct = round((delta_usd / prev_effective) * 100.0, 2)
            if delta_usd < -0.005:
                direction = "DOWN"
            elif delta_usd > 0.005:
                direction = "UP"

        if eff_price is not None:
            prev_effective = eff_price

        points.append(
            DailyPricePoint(
                date_iso=day.isoformat(),
                label=day.strftime("%b %-d"),
                price=eff_price,
                open_price=open_p,
                high_price=high_p,
                low_price=low_p,
                observed=observed,
                delta_usd=delta_usd,
                delta_pct=delta_pct,
                direction=direction,
                spot_price=spot_by_day.get(day),
            )
        )

    return points


def _extract_cgi_prev_window(
    html: str,
    current_price: float | None,
) -> tuple[float | None, float | None, str]:
    """Extract previous stock window (price, signed_premium_pct, date_label) from CGI history list."""
    list_match = re.search(
        r'<ol\s+class="restock-event-list[^"]*"[^>]*>(.*?)</ol>',
        html,
        re.IGNORECASE | re.DOTALL,
    )
    if not list_match:
        return None, None, ""

    parsed: list[tuple[float, float | None, str]] = []
    for li_match in re.finditer(r"<li>(.*?)</li>", list_match.group(1), re.IGNORECASE | re.DOTALL):
        li = li_match.group(1)
        p_match = re.search(
            r'<div\s+class="event-price"[^>]*>\s*\$([0-9,]+\.[0-9]{2})(?:\s*<small\s+class="event-premium"[^>]*>(.*?)</small>)?',
            li,
            re.IGNORECASE | re.DOTALL,
        )
        if not p_match:
            continue
        price = _to_float(p_match.group(1))
        if price is None or price <= 0:
            continue

        prem_pct: float | None = None
        if p_match.group(2):
            prem_txt = html_lib.unescape(re.sub(r"<[^>]+>", "", p_match.group(2))).strip()
            pm = re.search(r"([+-]?[0-9]+(?:\.[0-9]+)?)\s*%\s*(over|under)?", prem_txt, re.IGNORECASE)
            if pm:
                val = _to_float(pm.group(1))
                if val is not None:
                    direction = (pm.group(2) or "").lower()
                    if direction == "under" and val > 0:
                        val = -val
                    prem_pct = val

        date_lbl = ""
        d_match = re.search(
            r'<time\s+class="event-date"[^>]*>(.*?)</time>',
            li,
            re.IGNORECASE | re.DOTALL,
        )
        if d_match:
            d_raw = html_lib.unescape(d_match.group(1))
            d_clean = re.sub(r"<small[^>]*>", " ", d_raw, flags=re.IGNORECASE)
            d_clean = re.sub(r"<[^>]+>", "", d_clean)
            d_clean = re.sub(r"\s+", " ", d_clean).strip()
            # Shorten "Dec 28, 2026 1:12 PM ET" -> "Dec 28 drop"
            short_m = re.match(r"([A-Z][a-z]{2}\s+\d{1,2})", d_clean)
            date_lbl = f"{short_m.group(1)} drop" if short_m else d_clean

        parsed.append((price, prem_pct, date_lbl))

    if len(parsed) < 2:
        return None, None, ""

    candidates = parsed[1:]
    if current_price is not None:
        for price, prem_pct, date_lbl in candidates:
            if abs(price - current_price) >= 0.01:
                return price, prem_pct, date_lbl
    return candidates[0]


def parse_cgi_html(html: str, item_id: str = DEFAULT_ITEM_ID) -> SourceReading:
    """Parse https://costcogoldinventory.com/online-inventory/<item_id> HTML."""
    in_stock: bool | None = None
    maple_price: float | None = None
    status_text = ""
    checked_epoch: float | None = None
    implied_spot: float | None = None

    product_ld = _extract_product_ld(html)
    if product_ld:
        offers = product_ld.get("offers")
        offer: dict[str, Any] | None = None
        if isinstance(offers, dict):
            offer = offers
        elif isinstance(offers, list) and offers and isinstance(offers[0], dict):
            offer = offers[0]
        if offer:
            avail = str(offer.get("availability", ""))
            if avail.endswith("/InStock") or avail == "InStock":
                in_stock = True
            elif avail.endswith("/OutOfStock") or avail == "OutOfStock":
                in_stock = False
            maple_price = _to_float(offer.get("price"))

    status_match = re.search(
        r'<span\s+class="stock-status\s+(available|unavailable)"[^>]*>(.*?)</span>',
        html,
        re.IGNORECASE | re.DOTALL,
    )
    if status_match:
        cls_flag = status_match.group(1).lower()
        status_text = html_lib.unescape(re.sub(r"<[^>]+>", "", status_match.group(2))).strip()
        if in_stock is None:
            in_stock = cls_flag == "available"

    time_match = re.search(
        r'<time\s+class="timestamp"[^>]*datetime="([^"]+)"',
        html,
        re.IGNORECASE,
    )
    if time_match:
        checked_epoch = _parse_iso_epoch(time_match.group(1))

    if maple_price is None:
        price_match = re.search(
            r'<strong\s+class="main-price"[^>]*>\s*\$([0-9,]+\.[0-9]{2})\s*</strong>',
            html,
            re.IGNORECASE,
        )
        if price_match:
            maple_price = _to_float(price_match.group(1))

    # Extract optional implied spot from "<small>$118.91 (+3.4%) over spot today</small>"
    spot_diff_match = re.search(
        r'\$([0-9,]+\.[0-9]{2})\s*\([^)]*\)\s*(over|under)\s+spot\s+today',
        html_lib.unescape(html),
        re.IGNORECASE,
    )
    if spot_diff_match and maple_price is not None:
        diff_usd = _to_float(spot_diff_match.group(1))
        direction = spot_diff_match.group(2).lower()
        if diff_usd is not None:
            implied_spot = round(
                maple_price - diff_usd if direction == "over" else maple_price + diff_usd,
                2,
            )

    prev_win_price, prev_win_prem, prev_win_label = _extract_cgi_prev_window(html, maple_price)
    daily_14d = extract_14d_daily_history(html, now_epoch=checked_epoch)

    if in_stock is None and maple_price is None:
        return SourceReading(
            source="CGI",
            ok=False,
            error=f"Could not parse stock or price from CGI item {item_id}",
        )

    last_summary = ""
    if in_stock is False and status_text:
        last_summary = status_text

    return SourceReading(
        source="CGI",
        ok=True,
        in_stock=in_stock,
        maple_price=maple_price,
        spot_price=implied_spot,
        checked_epoch=checked_epoch,
        status_text=status_text or ("In stock on Costco.com" if in_stock else "Out of stock"),
        last_drop_summary=last_summary,
        prev_window_price=prev_win_price,
        prev_window_premium_pct=prev_win_prem,
        prev_window_date_label=prev_win_label,
        daily_history_14d=daily_14d,
    )


def fetch_bra_raw(
    timeout: float = 8.0,
    url: str = BRA_STATUS_URL,
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        text = _http_get_text(url, timeout=timeout)
        data = json.loads(text)
        if not isinstance(data, dict):
            return None, "Invalid JSON payload"
        return data, None
    except Exception as exc:
        return None, str(exc)


def fetch_bra_status(
    config: PulseConfig,
    url: str = BRA_STATUS_URL,
    target: CoinTarget | None = None,
) -> SourceReading:
    data, err = fetch_bra_raw(timeout=config.http_timeout_sec, url=url)
    if err or data is None:
        return SourceReading(source="BRA", ok=False, error=err or "Empty response")
    if target is not None:
        return parse_bra_payload(data, target=target)
    return parse_bra_payload(
        data,
        sku=config.sku,
        item_id=config.item_id,
        target_year=config.target_year,
    )


def fetch_cgi_item(config: PulseConfig, item_id: str | None = None) -> SourceReading:
    eff_id = item_id or config.item_id
    url = CGI_ITEM_URL_TEMPLATE.format(item_id=eff_id)
    try:
        text = _http_get_text(url, timeout=config.http_timeout_sec)
        return parse_cgi_html(text, item_id=eff_id)
    except Exception as exc:
        return SourceReading(source="CGI", ok=False, error=str(exc))


def fetch_coinbase_paxg_spot(timeout: float = 6.0) -> tuple[float | None, str]:
    try:
        text = _http_get_text(PAXG_SPOT_URL, timeout=timeout)
        payload = json.loads(text)
        amount = _to_float(payload.get("data", {}).get("amount"))
        if amount and amount > 0:
            return amount, "Coinbase PAXG-USD (proxy)"
    except Exception:
        pass
    return None, ""


def merge_readings(
    cgi: SourceReading,
    bra: SourceReading,
    config: PulseConfig,
    fallback_spot_fn: Callable[[], tuple[float | None, str]] | None = None,
    now_epoch: float | None = None,
    target: CoinTarget | None = None,
) -> ScanSnapshot:
    """Merge CGI (30s scan) and BRA (JSON feed) into a single ScanSnapshot."""
    ts = now_epoch if now_epoch is not None else time.time()
    eff_target = target or COIN_TARGETS["maple"]

    coin_key = eff_target.key
    short_name = eff_target.short_name
    product_name = eff_target.product_name
    sku = eff_target.sku if target is not None else config.sku
    item_id = eff_target.item_id if target is not None else config.item_id
    product_url = eff_target.product_url if target is not None else config.product_url
    search_url = eff_target.search_url if target is not None else config.search_url

    if bra.ok and bra.in_stock and bra.matched_url:
        product_url = bra.matched_url

    if not cgi.ok and not bra.ok:
        err = f"CGI failed ({cgi.error}); BRA failed ({bra.error})"
        return ScanSnapshot(
            timestamp_epoch=ts,
            in_stock=False,
            status_headline="Scan unavailable (both feeds offline)",
            in_stock_since_epoch=None,
            last_drop_summary="",
            maple_price=None,
            price_is_live=False,
            spot_price=None,
            spot_change_pct=None,
            spot_source="",
            spread=None,
            cgi=cgi,
            bra=bra,
            error=err,
            coin_key=coin_key,
            short_name=short_name,
            product_name=product_name,
            sku=sku,
            item_id=item_id,
            product_url=product_url,
            search_url=search_url,
        )

    # Resolve in_stock with newer-timestamp preference when sources disagree
    in_stock: bool
    if cgi.ok and bra.ok and cgi.in_stock is not None and bra.in_stock is not None:
        if cgi.in_stock == bra.in_stock:
            in_stock = cgi.in_stock
        elif cgi.checked_epoch is not None and bra.checked_epoch is not None:
            in_stock = cgi.in_stock if cgi.checked_epoch >= bra.checked_epoch else bra.in_stock
        else:
            in_stock = bool(cgi.in_stock or bra.in_stock)
    elif cgi.ok and cgi.in_stock is not None:
        in_stock = cgi.in_stock
    else:
        in_stock = bool(bra.in_stock)

    # Spot price priority: BRA XAU/USD -> CGI implied spot -> Coinbase PAXG-USD fallback
    spot_price: float | None = None
    spot_change_pct: float | None = bra.spot_change_pct if bra.ok else None
    spot_source = ""

    if bra.ok and bra.spot_price and bra.spot_price > 0:
        spot_price = round(bra.spot_price, 2)
        spot_source = "Bullion Restock Alerts XAU/USD"
    elif cgi.ok and cgi.spot_price and cgi.spot_price > 0:
        spot_price = round(cgi.spot_price, 2)
        spot_source = "Costco Gold Inventory implied spot"
    else:
        fn = fallback_spot_fn or (lambda: fetch_coinbase_paxg_spot(timeout=config.http_timeout_sec))
        fb_spot, fb_src = fn()
        if fb_spot and fb_spot > 0:
            spot_price = round(fb_spot, 2)
            spot_source = fb_src

    maple_price = cgi.maple_price if (cgi.ok and cgi.maple_price and cgi.maple_price > 0) else None
    price_is_live = bool(in_stock and cgi.ok and cgi.in_stock and maple_price is not None)

    spread = None
    if maple_price is not None and spot_price is not None:
        spread = compute_spread(
            maple_price=maple_price,
            spot_price=spot_price,
            rewards_pct=config.rewards_pct,
            tax_pct=config.tax_pct,
        )

    in_stock_since = bra.in_stock_since_epoch if (bra.ok and in_stock) else None
    last_drop_summary = (bra.last_drop_summary if bra.ok else "") or (
        cgi.last_drop_summary if cgi.ok else ""
    )

    if in_stock:
        status_headline = "In stock on Costco.com"
    else:
        status_headline = (
            cgi.status_text
            if (cgi.ok and cgi.status_text and "out of stock" in cgi.status_text.lower())
            else "Out of stock on Costco.com"
        )

    daily_history = list(cgi.daily_history_14d) if (cgi.ok and cgi.daily_history_14d) else []
    if daily_history and spot_price is not None:
        last_pt = daily_history[-1]
        eff_today_price = maple_price if (in_stock and maple_price is not None) else last_pt.price
        prev_p = daily_history[-2].price if len(daily_history) >= 2 else None
        delta_u = last_pt.delta_usd
        delta_p = last_pt.delta_pct
        direction = last_pt.direction
        if eff_today_price is not None and prev_p is not None and prev_p > 0:
            delta_u = round(eff_today_price - prev_p, 2)
            delta_p = round((delta_u / prev_p) * 100.0, 2)
            direction = "DOWN" if delta_u < -0.005 else ("UP" if delta_u > 0.005 else "FLAT")
        daily_history[-1] = DailyPricePoint(
            date_iso=last_pt.date_iso,
            label=last_pt.label,
            price=eff_today_price,
            open_price=last_pt.open_price,
            high_price=max(last_pt.high_price or eff_today_price, eff_today_price) if eff_today_price else last_pt.high_price,
            low_price=min(last_pt.low_price or eff_today_price, eff_today_price) if eff_today_price else last_pt.low_price,
            observed=last_pt.observed or bool(in_stock and maple_price is not None),
            delta_usd=delta_u,
            delta_pct=delta_p,
            direction=direction,
            spot_price=spot_price,
        )

    return ScanSnapshot(
        timestamp_epoch=ts,
        in_stock=in_stock,
        status_headline=status_headline,
        in_stock_since_epoch=in_stock_since,
        last_drop_summary=last_drop_summary,
        maple_price=maple_price,
        price_is_live=price_is_live,
        spot_price=spot_price,
        spot_change_pct=spot_change_pct,
        spot_source=spot_source,
        spread=spread,
        cgi=cgi,
        bra=bra,
        daily_history_14d=daily_history,
        error=None,
        coin_key=coin_key,
        short_name=short_name,
        product_name=product_name,
        sku=sku,
        item_id=item_id,
        product_url=product_url,
        search_url=search_url,
    )


def scan_once(
    config: PulseConfig,
    executor: ThreadPoolExecutor | None = None,
    target: CoinTarget | None = None,
) -> ScanSnapshot:
    """Concurrently poll both public trackers for a single coin."""
    eff_id = target.item_id if target is not None else config.item_id
    if executor is not None:
        fut_bra = executor.submit(fetch_bra_status, config, BRA_STATUS_URL, target)
        fut_cgi = executor.submit(fetch_cgi_item, config, eff_id)
        bra = fut_bra.result()
        cgi = fut_cgi.result()
        return merge_readings(cgi=cgi, bra=bra, config=config, target=target)

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_bra = pool.submit(fetch_bra_status, config, BRA_STATUS_URL, target)
        fut_cgi = pool.submit(fetch_cgi_item, config, eff_id)
        bra = fut_bra.result()
        cgi = fut_cgi.result()
    return merge_readings(cgi=cgi, bra=bra, config=config, target=target)


def scan_all(
    config: PulseConfig,
    keys: Sequence[str] = ("maple", "buffalo"),
    executor: ThreadPoolExecutor | None = None,
) -> MultiScanSnapshot:
    """Concurrently fetch BRA once + CGI HTML for every requested CoinTarget."""
    ts = time.time()
    selected = [COIN_TARGETS[k] for k in keys if k in COIN_TARGETS]
    if not selected:
        selected = [COIN_TARGETS["maple"], COIN_TARGETS["buffalo"]]

    if executor is not None:
        fut_bra_raw = executor.submit(fetch_bra_raw, config.http_timeout_sec, BRA_STATUS_URL)
        fut_cgis = {t.key: executor.submit(fetch_cgi_item, config, t.item_id) for t in selected}
        bra_raw, bra_err = fut_bra_raw.result()
        cgis = {k: fut.result() for k, fut in fut_cgis.items()}
    else:
        with ThreadPoolExecutor(max_workers=len(selected) + 1) as pool:
            fut_bra_raw = pool.submit(fetch_bra_raw, config.http_timeout_sec, BRA_STATUS_URL)
            fut_cgis = {t.key: pool.submit(fetch_cgi_item, config, t.item_id) for t in selected}
            bra_raw, bra_err = fut_bra_raw.result()
            cgis = {k: fut.result() for k, fut in fut_cgis.items()}

    cached_fb: list[tuple[float | None, str]] = []

    def _shared_fallback_spot() -> tuple[float | None, str]:
        if not cached_fb:
            cached_fb.append(fetch_coinbase_paxg_spot(timeout=config.http_timeout_sec))
        return cached_fb[0]

    coins: dict[str, ScanSnapshot] = {}
    shared_spot: float | None = None
    shared_chg: float | None = None
    shared_src = ""

    for tgt in selected:
        bra_rd = (
            parse_bra_payload(bra_raw, target=tgt)
            if (bra_raw is not None and not bra_err)
            else SourceReading(source="BRA", ok=False, error=bra_err or "Empty response")
        )
        snap = merge_readings(
            cgi=cgis[tgt.key],
            bra=bra_rd,
            config=config,
            fallback_spot_fn=_shared_fallback_spot,
            now_epoch=ts,
            target=tgt,
        )
        coins[tgt.key] = snap
        if shared_spot is None and snap.spot_price is not None:
            shared_spot = snap.spot_price
            shared_chg = snap.spot_change_pct
            shared_src = snap.spot_source

    return MultiScanSnapshot(
        timestamp_epoch=ts,
        spot_price=shared_spot,
        spot_change_pct=shared_chg,
        spot_source=shared_src,
        coins=coins,
    )

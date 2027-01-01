# Maple & Buffalo Pulse (`maple-pulse`)

Windowless **GNOME Wayland 4K desktop-background HUD**, optional **GTK4 + Libadwaita** dual-coin window, CLI, and background restock notifier tracking **both** sovereign `.9999` 1 oz gold coins on Costco.com side-by-side:

1. **1 oz Gold Coin 2027 Royal Canadian Mint Maple Leaf** (SKU `4201073060` / Item `2135824`)
2. **1 oz American Buffalo Gold Coin (U.S. Mint)** (SKU `4000430540` / Item `2026791`, with automatic year-rollover matching for 2027 listings while strictly excluding Silver Buffalo rounds & PAMP Buffalo bars)

Built for GNOME 50/51+ Wayland desktops with zero third-party PyPI dependencies.

## Features

- **Side-by-Side 4K Desktop-Background HUD (`desktop-bg`, Default):** Composites a crisp dual-column frosted-obsidian Cairo + PangoCairo bullion dashboard directly onto your GNOME desktop wallpaper (`org.gnome.desktop.background`) — **zero floating window**, **zero Alt+Tab / Overview clutter**, automatic original-wallpaper backup & user change tracking, `--position` / `--scale` placement, and 1-command `restore-wallpaper` revert.
- **Compliant Concurrent Multi-Coin Scanner:** Fetches `Bullion Restock Alerts` `status.json` once alongside both `Costco Gold Inventory` 30-second JSON-LD item feeds (`2135824` & `2026791`) in parallel, with newest-timestamp reconciliation and `Coinbase PAXG-USD` spot fallback — never scraping Kasada-protected Costco pages.
- **Above/Below Spot, Trend Convergence & 14-Day Net+Spot Graphs (Per Coin):** Shows real-time `XAU/USD` spot price, **`ABOVE SPOT` / `BELOW SPOT`** verdicts defaulting to **`3% Exec+1%`** (**Costco Executive `2%` + `1%` cash back card** with explicit `2% Exec` + `1% Card` dollar breakdown, plus `0%` / `1% Card` / `2% Exec` / `3% Exec+1%` / `4%` presets and optional sales tax `%`), **`PRICE DECREASED` / `INCREASED`** and **`CLOSER TO SPOT` / `FURTHER`** badges with previous-match ghost markers, and dedicated **14-day daily charts** plotting **Net (`3%` Exec+1%)**, **Sticker**, and **Gold Spot** curves for both Maple Leaf and American Buffalo.
- **Independent Alerts & Long-Uptime Hardening (`v1.4` + `v2.0`):** Fires separate critical desktop/webhook alerts per coin on restocks, live Costco price cuts, and net-below-spot flips, enters `30s` **Drip Watch** whenever *either* coin sells out, uses bounded LRU Cairo surface caching, exponential error backoff, `14D` anomaly/z-score diagnostics (`status --json`), atomic file writes, and safe subprocess reaping.

## Quick Start

```bash
curl -fsSL https://labs.yuup.com/maple-pulse-v2.1.1.tar.gz | tar -xz
cd maple-pulse && ./install.sh
```

### CLI Usage

```bash
maple-pulse desktop-bg                    # Dual-coin 4K wallpaper HUD + alerts (default)
maple-pulse desktop-bg --once             # Render once and exit
maple-pulse widget                        # Optional side-by-side GTK4 + Libadwaita window
maple-pulse status                        # One-shot readout for both Maple & Buffalo
maple-pulse status --coin buffalo --json  # Check only Buffalo in JSON
maple-pulse status --coin maple           # Check only Maple Leaf
maple-pulse restore-wallpaper             # Restore unmodified GNOME wallpaper
maple-pulse daemon                        # Headless dual-coin alert daemon (no wallpaper edit)
maple-pulse test-notify                   # Send a test notification
```

### Configuration & Environment Variables

Settings persist to `~/.config/maple-pulse/config.json`. Per-coin alert/trend state persists to `~/.local/state/maple-pulse/multi_state.json` (auto-migrating from legacy `state.json`), and 14-day histories cache in `daily_history.json` (Maple) and `daily_history_buffalo.json` (Buffalo).

Optional Discord/Slack webhooks: `export MAPLE_PULSE_WEBHOOK_URL="https://discord.com/api/webhooks/..."`

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## License

`GPL-3.0-or-later` — see [LICENSE](LICENSE).

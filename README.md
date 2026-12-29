# Maple Pulse (`maple-pulse`)

Windowless **GNOME Wayland desktop-background HUD**, optional **GTK4 + Libadwaita** window, CLI, and background restock notifier for the **Costco 1 oz Gold Coin 2027 Royal Canadian Mint Maple Leaf** (SKU `4201073060` / tracker Item `2135824`).

Built for GNOME 50/51+ Wayland desktops with zero third-party PyPI dependencies.

## Features

- **Integrated Desktop-Background HUD (`desktop-bg`, Default):** Composites a crisp 4K Cairo + PangoCairo glass-obsidian bullion card directly onto your GNOME desktop wallpaper (`org.gnome.desktop.background`) — **zero floating window**, **zero Alt+Tab / Overview entry**, **zero focus stealing**, and **zero logout required**. Automatically preserves and tracks your original wallpaper (even if you change wallpapers in GNOME Settings) and restores it cleanly via `maple-pulse restore-wallpaper`.
- **Compliant Dual-Source Stock Scanner:** Polls two independent public `HTTP 200` inventory trackers concurrently (`Costco Gold Inventory` 30-second JSON-LD feed + `Bullion Restock Alerts` live `status.json`), resolving cross-source disagreements by newest scan timestamp and **never** scraping or challenging Kasada-protected `costco.com` endpoints.
- **Live Gold Spot & Above/Below Verdict:** Displays real-time 1 troy oz `XAU/USD` spot price (with daily `%` change and `Coinbase PAXG-USD` fallback) alongside explicit **`ABOVE SPOT`** / **`BELOW SPOT`** badges and a center-zero visual spread gauge for **both**:
  - **Costco Sticker Price vs. Spot**
  - **Net Effective Cost vs. Spot** with configurable rewards cashback (`--rewards-pct`, default `4.0%`, or 1-click `0%` / `2%` / `4%` presets in optional `widget` mode) and optional state sales tax `%`.
- **Instant Restock & Below-Spot Notifications:** Fires critical desktop notifications (`libnotify` / `notify-send`) with a one-click **`Open Costco 4201073060`** action, optional audio chime (`canberra-gtk-play`), and optional Discord/Slack webhooks (`--webhook-url` or `MAPLE_PULSE_WEBHOOK_URL`).
- **Adaptive Peak & Drip-Watch Cadence:** Tightens scan cadence automatically during Costco's `11:00 AM–2:00 PM ET` peak restock window (`45s`) and switches to `30s` **Drip Watch** for 20 minutes right after a sellout to catch abandoned-cart releases.

## Quick Start

```bash
curl -fsSL https://labs.yuup.com/maple-pulse-v1.1.0.tar.gz | tar -xz
cd maple-pulse && ./install.sh
```

### CLI Usage

```bash
maple-pulse desktop-bg             # Run windowless desktop-background HUD + restock alerts (default)
maple-pulse desktop-bg --once      # Render desktop background HUD once and exit
maple-pulse desktop-bg --position bottom-right --scale 1.1
maple-pulse restore-wallpaper      # Restore your original unmodified GNOME wallpaper
maple-pulse widget                 # Open optional interactive GTK4 + Libadwaita window
maple-pulse status [--json]        # One-shot stock, spot price, and ABOVE/BELOW SPOT readout
maple-pulse daemon                 # Headless restock scanner & notifier (without touching wallpaper)
maple-pulse test-notify            # Trigger a test desktop notification
```

### Configuration & Environment Variables

Settings (`rewards_pct`, `tax_pct`, `bg_position`, `bg_scale`, `sound_enabled`, `notify_below_spot`) persist to `~/.config/maple-pulse/config.json`. Original wallpaper URIs are backed up to `~/.config/maple-pulse/original_wallpaper.json`, and restock deduplication state persists to `~/.local/state/maple-pulse/state.json`.

Optional webhook notifications can be enabled via CLI flag (`--webhook-url`) or environment variable:

```bash
export MAPLE_PULSE_WEBHOOK_URL="https://discord.com/api/webhooks/..."
```

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## License

`GPL-3.0-or-later` — see [LICENSE](LICENSE).

# Maple Pulse (`maple-pulse`)

Native **GTK4 + Libadwaita** Wayland desktop widget, CLI, and background restock notifier for the **Costco 1 oz Gold Coin 2027 Royal Canadian Mint Maple Leaf** (SKU `4201073060` / tracker Item `2135824`).

Built for GNOME 50/51+ Wayland desktops with zero third-party PyPI dependencies.

## Features

- **Compliant Dual-Source Stock Scanner:** Polls two independent public `HTTP 200` inventory trackers concurrently (`Costco Gold Inventory` 30-second JSON-LD feed + `Bullion Restock Alerts` live `status.json`), resolving cross-source disagreements by newest scan timestamp and **never** scraping or challenging Kasada-protected `costco.com` endpoints.
- **Live Gold Spot & Above/Below Verdict:** Displays real-time 1 troy oz `XAU/USD` spot price (with daily `%` change and `Coinbase PAXG-USD` fallback) alongside explicit **`ABOVE SPOT`** / **`BELOW SPOT`** badges and a center-zero visual spread gauge for **both**:
  - **Costco Sticker Price vs. Spot**
  - **Net Effective Cost vs. Spot** with 1-click rewards presets (`0%`, `2%`, `4% Exec+Card`) and optional state sales tax `%`.
- **Instant Restock & Below-Spot Notifications:** Fires critical desktop notifications (`libnotify` / `notify-send`) with a one-click **`Open Costco 4201073060`** action, optional audio chime (`canberra-gtk-play`), and optional Discord/Slack webhooks (`--webhook-url` or `MAPLE_PULSE_WEBHOOK_URL`).
- **Adaptive Peak & Drip-Watch Cadence:** Tightens scan cadence automatically during Costco's `11:00 AM–2:00 PM ET` peak restock window (`45s`) and switches to `30s` **Drip Watch** for 20 minutes right after a sellout to catch abandoned-cart releases.
- **Single-Instance Background Widget:** Closing (`×`) the widget in `--background` mode keeps scanning and restock notifications running silently; clicking **Maple Pulse** in your app launcher or running `maple-pulse` immediately re-focuses the live widget window without duplicate polling.

## Quick Start

```bash
curl -fsSL https://labs.yuup.com/maple-pulse-v1.0.0.tar.gz | tar -xz
cd maple-pulse && ./install.sh
```

### CLI Usage

```bash
maple-pulse                        # Launch or focus the GTK4/Libadwaita desktop widget
maple-pulse status                 # One-shot stock, spot price, and ABOVE/BELOW SPOT readout
maple-pulse status --json          # Machine-readable JSON snapshot
maple-pulse daemon                 # Headless background restock scanner & notifier
maple-pulse test-notify            # Trigger a test desktop notification
maple-pulse quit                   # Stop the background widget instance
```

### Configuration & Environment Variables

Settings changed in the widget UI (`0%`/`2%`/`4%` rewards tier, state tax `%`, sound chime, below-spot alerts) persist to `~/.config/maple-pulse/config.json`. Restock deduplication state persists to `~/.local/state/maple-pulse/state.json`.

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

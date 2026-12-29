#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"
APP_DIR="$HOME/.local/share/applications"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
SYSTEMD_DIR="$HOME/.config/systemd/user"

mkdir -p "$BIN_DIR" "$APP_DIR" "$ICON_DIR" "$SYSTEMD_DIR"

chmod +x "$REPO_DIR/maple-pulse"
ln -sf "$REPO_DIR/maple-pulse" "$BIN_DIR/maple-pulse"

cp -f "$REPO_DIR/desktop/com.yuup.MaplePulse.svg" "$ICON_DIR/com.yuup.MaplePulse.svg"
sed "s|%h|$HOME|g" "$REPO_DIR/desktop/com.yuup.MaplePulse.desktop" > "$APP_DIR/com.yuup.MaplePulse.desktop"
cp -f "$REPO_DIR/systemd/maple-pulse.service" "$SYSTEMD_DIR/maple-pulse.service"
cp -f "$REPO_DIR/systemd/maple-pulse-daemon.service" "$SYSTEMD_DIR/maple-pulse-daemon.service"

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$APP_DIR" >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "$HOME/.local/share/icons/hicolor" >/dev/null 2>&1 || true
fi

systemctl --user daemon-reload
systemctl --user enable --now maple-pulse.service
echo "Installed Maple Pulse and started maple-pulse.service."
echo "Run 'maple-pulse' anytime (or open 'Maple Pulse' in your app launcher) to show/focus the widget."

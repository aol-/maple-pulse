"""Desktop (libnotify / notify-send), audio chime, and optional webhook alerts."""

from __future__ import annotations

import json
import shutil
import subprocess
import urllib.request
from typing import Callable

from .models import AlertEvent, PulseConfig


class Notifier:
    """Delivers restock & spot alerts via desktop notifications + optional sound/webhook."""

    def __init__(self, on_open_url: Callable[[str], None] | None = None) -> None:
        self._on_open_url = on_open_url
        self._notify_mod = None
        self._gi_ready = False
        self._active_notifications: list[object] = []

    def _ensure_libnotify(self) -> bool:
        if self._gi_ready:
            return self._notify_mod is not None
        self._gi_ready = True
        try:
            import gi

            gi.require_version("Notify", "0.7")
            from gi.repository import Notify

            if not Notify.is_initted():
                Notify.init("Maple Pulse")
            self._notify_mod = Notify
            return True
        except Exception:
            self._notify_mod = None
            return False

    def _open_url(self, url: str) -> None:
        if self._on_open_url:
            self._on_open_url(url)
            return
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio

            Gio.AppInfo.launch_default_for_uri(url, None)
            return
        except Exception:
            pass
        xdg = shutil.which("xdg-open")
        if xdg:
            subprocess.Popen(
                [xdg, url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def _send_desktop_gi(self, event: AlertEvent) -> bool:
        if not self._ensure_libnotify():
            return False
        Notify = self._notify_mod
        try:
            n = Notify.Notification.new(event.title, event.body, "com.yuup.MaplePulse")
            urgency = (
                Notify.Urgency.CRITICAL
                if event.kind in ("restock", "below_spot", "price_drop")
                else Notify.Urgency.NORMAL
            )
            n.set_urgency(urgency)

            def _cb(_notif, _action, _user_data=None):
                self._open_url(event.url)

            try:
                n.add_action("open-costco", "Open Costco 4201073060", _cb, None)
            except Exception:
                pass

            # Keep brief reference so action callback stays alive
            self._active_notifications.append(n)
            if len(self._active_notifications) > 8:
                self._active_notifications.pop(0)

            n.show()
            return True
        except Exception:
            return False

    def _send_desktop_cli(self, event: AlertEvent) -> bool:
        cmd = shutil.which("notify-send")
        if not cmd:
            return False
        urgency = "critical" if event.kind in ("restock", "below_spot", "price_drop") else "normal"
        try:
            subprocess.run(
                [
                    cmd,
                    "-u",
                    urgency,
                    "-a",
                    "Maple Pulse",
                    "-i",
                    "com.yuup.MaplePulse",
                    event.title,
                    f"{event.body}\n{event.url}",
                ],
                check=False,
                timeout=5,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception:
            return False

    def _play_chime(self) -> None:
        canberra = shutil.which("canberra-gtk-play")
        if not canberra:
            return
        try:
            subprocess.Popen(
                [canberra, "-i", "message-new-instant"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    def _send_webhook(self, event: AlertEvent, webhook_url: str, timeout: float = 8.0) -> bool:
        url = webhook_url.strip()
        if not url:
            return False
        text = f"**{event.title}**\n{event.body}\n{event.url}"
        payload = json.dumps({"content": text, "text": text}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "User-Agent": "MaplePulse/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return 200 <= resp.status < 300
        except Exception:
            return False

    def send(self, event: AlertEvent, config: PulseConfig, prefer_gi: bool = True) -> bool:
        delivered = False
        if prefer_gi:
            delivered = self._send_desktop_gi(event)
        if not delivered:
            delivered = self._send_desktop_cli(event)
        if config.sound_enabled:
            self._play_chime()
        if config.webhook_url:
            self._send_webhook(event, config.webhook_url, timeout=config.http_timeout_sec)
        return delivered

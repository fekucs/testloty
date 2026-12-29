"""Wysyłka na prywatny czat Telegram przez Bot API."""

from __future__ import annotations

import logging
import time

import requests

API = "https://api.telegram.org/bot{token}/sendMessage"
ATTEMPTS = 3
MAX_WAIT = 30  # s; dłuższy limit zostawiamy na kolejny przebieg

log = logging.getLogger("radar")


def send_telegram(token: str, chat_id: str, text: str) -> bool:
    """Zwraca True tylko po potwierdzeniu przez Telegram. Nigdy nie loguje URL (zawiera token)."""
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    for attempt in range(1, ATTEMPTS + 1):
        wait = 2 * attempt
        try:
            # Osobne żądanie: nagłówek z tokenem Travelpayouts nie może trafić do Telegrama.
            response = requests.post(API.format(token=token), json=payload, timeout=(5, 20))
        except requests.ConnectTimeout:
            log.warning("Telegram: timeout połączenia (próba %d/%d)", attempt, ATTEMPTS)
        except requests.RequestException as exc:
            # Np. ReadTimeout: wiadomość mogła już dojść, więc nie ponawiamy.
            log.error("Telegram: błąd sieci (%s)", type(exc).__name__)
            return False
        else:
            try:
                body = response.json()
                if not isinstance(body, dict):
                    body = {}
            except ValueError:
                body = {}
            if response.ok and body.get("ok"):
                return True
            log.warning("Telegram: HTTP %d, %s", response.status_code,
                        body.get("description", "brak opisu"))
            if response.status_code != 429:
                return False
            params = body.get("parameters") or {}
            wait = params.get("retry_after", wait)
            if wait > MAX_WAIT:
                return False
        if attempt < ATTEMPTS:
            time.sleep(wait)
    return False

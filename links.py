"""Linki do ofert pod Telegram (parse_mode=HTML). Bez pośredników OTA.

Celowo ignorujemy pole `link` z Travelpayouts, bo prowadzi do Aviasales.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from html import escape
from urllib.parse import urlencode

RYANAIR_CODES = {"FR", "RK", "RR", "AL"}   # Ryanair, Ryanair UK, Buzz, Malta Air
WIZZ_CODES = {"W6", "W4", "W9"}            # Wizz Air, Malta, UK

# Linie bez sprawdzonego deep linku: tylko strona główna + dane do wpisania.
HOMEPAGES = {
    "LO": ("LOT", "https://www.lot.com/pl/pl"),
    "VY": ("Vueling", "https://www.vueling.com/"),
    "AZ": ("ITA Airways", "https://www.ita-airways.com/"),
    "LH": ("Lufthansa", "https://www.lufthansa.com/"),
    "LX": ("SWISS", "https://www.swiss.com/"),
    "OS": ("Austrian", "https://www.austrian.com/"),
    "AF": ("Air France", "https://www.airfrance.pl/"),
    "KL": ("KLM", "https://www.klm.pl/"),
}


def _valid_iata(code: str) -> bool:
    return bool(re.fullmatch(r"[A-Z]{3}", code))


def ryanair_url(origin: str, destination: str, out: date, back: date | None = None) -> str:
    params = {
        "adults": 1,
        "teens": 0,
        "children": 0,
        "infants": 0,
        "dateOut": out.isoformat(),
        "dateIn": back.isoformat() if back else "",
        "isReturn": "true" if back else "false",
        "originIata": origin,
        "destinationIata": destination,
    }
    return "https://www.ryanair.com/pl/pl/trip/flights/select?" + urlencode(params)


def wizz_url(origin: str, destination: str, out: date, back: date | None = None) -> str:
    return_part = back.isoformat() if back else "null"
    return (
        "https://wizzair.com/pl-pl/booking/select-flight/"
        f"{origin}/{destination}/{out.isoformat()}/{return_part}/1/0/0/null"
    )


def google_flights_url(origin: str, destination: str, out: date, back: date | None = None) -> str:
    query = f"Flights from {origin} to {destination} on {out.isoformat()}"
    query += f" returning {back.isoformat()}" if back else " one way"
    return "https://www.google.com/travel/flights/search?" + urlencode(
        {"q": query, "curr": "PLN", "hl": "pl", "gl": "PL"}
    )


def _anchor(label: str, url: str) -> str:
    return f'<a href="{escape(url, quote=True)}">{escape(label)}</a>'


def sample_links() -> str:
    """Przykładowe linki do ręcznego testu (data za 45 dni; lot tego dnia może nie istnieć)."""
    out = date.today() + timedelta(days=45)
    return "\n".join([
        f"<b>Linki przykładowe na {out:%d.%m.%Y}:</b>",
        _anchor("Ryanair KRK → CIA", ryanair_url("KRK", "CIA", out)),
        _anchor("Wizz Air WAW → FCO", wizz_url("WAW", "FCO", out)),
        _anchor("Google Flights KRK → BCN", google_flights_url("KRK", "BCN", out)),
    ])


def build_message(offer, avg: float | None = None, discount: float | None = None) -> str:
    """Treść alertu dla Telegrama. `offer` to Offer z bot.py."""
    out = date.fromisoformat(offer.departure_at[:10])
    back = date.fromisoformat(offer.return_at[:10]) if offer.return_at else None

    # Konkretne lotnisko (np. WMI, CIA), a nie kod miasta (WAW, ROM).
    origin = offer.origin_airport or offer.origin
    destination = offer.destination_airport or offer.destination
    exact = all(
        _valid_iata(c) for c in (offer.origin_airport, offer.destination_airport)
    )
    airline = offer.airline.upper()

    manual = f"{origin} → {destination}, wylot {out:%d.%m.%Y}"
    if back:
        manual += f", powrót {back:%d.%m.%Y}"

    lines = [
        f"✈️ <b>{escape(manual)}</b>",
        f"{offer.price:.0f} PLN (cena z cache, sprawdź u przewoźnika)",
    ]
    if avg is None or discount is None:
        lines.append("Średnia: brak historii")
    else:
        label = "taniej" if discount >= 0 else "drożej"
        lines.append(f"Średnia: {avg:.0f} PLN, <b>{abs(discount):.0f}% {label}</b>")

    direct = offer.transfers == 0 and getattr(offer, "return_transfers", 0) == 0

    if not direct:
        # Przesiadki mogą łączyć różne linie, więc link jednej linii byłby mylący.
        lines.append(f"Lot z przesiadką lub brak danych (pierwsza linia: {escape(airline or '?')}).")
    elif exact and airline in RYANAIR_CODES:
        lines.append(_anchor("Ryanair", ryanair_url(origin, destination, out, back)))
    elif exact and airline in WIZZ_CODES:
        lines.append(_anchor("Wizz Air", wizz_url(origin, destination, out, back)))
    elif airline in HOMEPAGES:
        name, url = HOMEPAGES[airline]
        lines.append(f"{_anchor(name, url)}: wpisz ręcznie <code>{escape(manual)}</code>")
    else:
        lines.append(
            f"Linia {escape(airline or '?')}: wpisz ręcznie <code>{escape(manual)}</code>"
        )

    lines.append(_anchor("Zapas: Google Flights", google_flights_url(origin, destination, out, back)))
    return "\n".join(lines)

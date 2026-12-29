"""Radar cenowy lotów: ceny w PLN z Travelpayouts, historia w prices.json, alerty na Telegram."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from links import build_message, sample_links
from notify import send_telegram

# =============================================================================
# KONFIGURACJA (edytuj tutaj)
# =============================================================================
ORIGINS = ["WAW", "KRK", "KTW", "GDN", "WRO", "POZ"]  # lotniska wylotu (IATA)
DESTINATIONS = [                   # lotniska lub miasta przylotu (IATA)
    # popularne
    "BCN", "ROM", "MIL", "LON", "PAR", "MAD", "LIS", "ATH",
    "PRG", "VIE", "ALC", "AGP", "NAP", "DUB", "BUD",
    # podróżnicze
    "FNC", "KEF", "FAO", "OPO", "PMI",
]
EXCLUDED_AIRPORTS = {"WMI"}        # kod WAW w API obejmuje też Modlin
REQUEST_DELAY_SECONDS = 0.5        # maks. 120 zapytań/min (limit API: 600/min)
MAX_RUN_SECONDS = 720              # potem kończymy i zapisujemy (patrz timeout-minutes)
DEPARTURE_MONTHS: list[str] = []   # np. ["2027-03", "2027-04"]; [] = bez filtra
ONE_WAY = True                     # False = w obie strony
DIRECT_ONLY = False

# Testowy alert: ustaw zmienną środowiskową TEST_MODE=true (w Actions: checkbox).
TEST_MODE = os.environ.get("TEST_MODE", "").strip().lower() in {"1", "true", "yes"}

CURRENCY = "PLN"
MIN_DISCOUNT_PERCENT = 15          # alert, gdy cena jest o tyle % niższa od średniej
MIN_HISTORY = 12                   # tyle wcześniejszych pomiarów przed pierwszym alertem
HISTORY_LIMIT = 120                # maks. wpisów na trasę (4 dziennie = ok. 30 dni)
REALERT_DROP_PERCENT = 5           # ponowny alert, gdy cena spadła o kolejne tyle %
ALERT_TTL_DAYS = 14                # po tylu dniach ta sama oferta może wrócić

RESULTS_LIMIT = 30
PRICES_FILE = Path(__file__).with_name("prices.json")
# =============================================================================

API_URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
MARKET = "pl"  # domyślnie API używa "ru"

log = logging.getLogger("radar")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Offer:
    origin: str
    destination: str
    price: float
    airline: str
    departure_at: str
    return_at: str | None
    transfers: int
    return_transfers: int = 0
    origin_airport: str = ""
    destination_airport: str = ""


@dataclass(frozen=True)
class Secrets:
    travelpayouts: str
    telegram: str
    chat_id: str


def load_secrets() -> Secrets:
    """Waliduje konfigurację i zwraca sekrety. Zgłasza wszystkie błędy naraz."""
    errors: list[str] = []
    token = os.environ.get("TRAVELPAYOUTS_TOKEN", "").strip()
    if not token:
        errors.append("TRAVELPAYOUTS_TOKEN: wymagana zmienna środowiskowa")
    telegram = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", telegram):
        errors.append("TELEGRAM_BOT_TOKEN: brak lub zły format (123456:ABC...)")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    # Prywatny czat ma dodatnie ID; grupy i kanały mają ujemne lub @nazwę.
    if not re.fullmatch(r"[1-9]\d*", chat_id):
        errors.append("TELEGRAM_CHAT_ID: wymagane dodatnie ID prywatnego czatu")

    for name, codes in (("ORIGINS", ORIGINS), ("DESTINATIONS", DESTINATIONS)):
        if not codes or any(not re.fullmatch(r"[A-Z]{3}", c) for c in codes):
            errors.append(f"{name}: lista kodów IATA wielkimi literami")
    if any(not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", m) for m in DEPARTURE_MONTHS):
        errors.append("DEPARTURE_MONTHS: format RRRR-MM")
    if CURRENCY != "PLN":
        errors.append("CURRENCY: obsługiwane tylko PLN")
    if not 0 < MIN_DISCOUNT_PERCENT < 100:
        errors.append("MIN_DISCOUNT_PERCENT: wartość między 0 a 100")
    if not 1 <= MIN_HISTORY <= HISTORY_LIMIT:
        errors.append("MIN_HISTORY: od 1 do HISTORY_LIMIT")
    if not 0 < REALERT_DROP_PERCENT < 100:
        errors.append("REALERT_DROP_PERCENT: wartość między 0 a 100")
    if ALERT_TTL_DAYS < 1:
        errors.append("ALERT_TTL_DAYS: co najmniej 1")
    if not 1 <= RESULTS_LIMIT <= 1000:
        errors.append("RESULTS_LIMIT: od 1 do 1000")

    if errors:
        raise ConfigError("\n".join(f"  - {e}" for e in errors))
    return Secrets(token, telegram, chat_id)


def build_session(token: str) -> requests.Session:
    session = requests.Session()
    # Token w nagłówku, nie w URL, żeby nie trafił do logów.
    session.headers["X-Access-Token"] = token
    retry = Retry(total=3, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504),
                  respect_retry_after_header=False)  # długi Retry-After zjadłby limit joba
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def fetch_offers(
    session: requests.Session,
    origin: str,
    destination: str,
    month: str | None,
) -> list[Offer]:
    params = {
        "origin": origin,
        "destination": destination,
        "currency": CURRENCY.lower(),
        "market": MARKET,
        "one_way": str(ONE_WAY).lower(),
        "direct": str(DIRECT_ONLY).lower(),
        "sorting": "price",
        "limit": RESULTS_LIMIT,
    }
    if month:
        params["departure_at"] = month

    time.sleep(REQUEST_DELAY_SECONDS)
    response = session.get(API_URL, params=params, timeout=(5, 20))
    response.raise_for_status()
    payload = response.json()

    if not isinstance(payload, dict):
        raise RuntimeError("API: nieoczekiwany format odpowiedzi")
    if not payload.get("success"):
        raise RuntimeError(f"API: {payload.get('error') or 'nieznany błąd'}")
    if str(payload.get("currency") or CURRENCY).upper() != CURRENCY:
        raise RuntimeError(f"API zwróciło walutę {payload.get('currency')!r}")

    data = payload.get("data") or []
    if not isinstance(data, list):
        raise RuntimeError("API: pole 'data' nie jest listą")
    offers = [o for o in map(parse_offer, data) if o]
    if len(offers) < len(data):
        log.debug("%s-%s: pominięto %d niepełnych/przeterminowanych ofert",
                 origin, destination, len(data) - len(offers))
    return offers


def parse_offer(item: object) -> Offer | None:
    """Zwraca None, gdy brakuje pola niezbędnego do alertu lub ma zły typ."""
    try:
        price = float(item["price"])
        origin, destination = item["origin"], item["destination"]
        departure = item["departure_at"]
        back = item.get("return_at") or None
        departure_day = date.fromisoformat(departure[:10])
        if back:
            date.fromisoformat(back[:10])
        if not (math.isfinite(price) and price > 0):
            return None
        if not all(isinstance(c, str) and c for c in (origin, destination)):
            return None
        if departure_day < datetime.now(timezone.utc).date():
            return None  # przeterminowany wpis z cache
        if not ONE_WAY and not back:
            return None

        def stops(name: str) -> int:
            value = item.get(name)
            return value if isinstance(value, int) else -1  # -1 = brak danych

        return Offer(
            origin=origin,
            destination=destination,
            price=price,
            airline=str(item.get("airline") or ""),
            departure_at=departure,
            return_at=back,
            transfers=stops("transfers"),
            return_transfers=0 if ONE_WAY else stops("return_transfers"),
            origin_airport=str(item.get("origin_airport") or ""),
            destination_airport=str(item.get("destination_airport") or ""),
        )
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None


# --- Historia i alerty --------------------------------------------------------

def load_state(path: Path) -> dict:
    if not path.exists():
        return {"routes": {}, "alerts": {}}
    # Uszkodzony plik ma zatrzymać bota, a nie zostać po cichu nadpisany.
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or not {"routes", "alerts"} <= state.keys():
        raise ValueError("brak kluczy 'routes' i 'alerts'")
    return state


def save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)  # zapis atomowy


def route_key(origin: str, destination: str) -> str:
    # Różne typy wyszukiwania mają różne ceny, więc nie mieszamy ich historii.
    trip = "OW" if ONE_WAY else "RT"
    stops = "direct" if DIRECT_ONLY else "any"
    months = ",".join(sorted(DEPARTURE_MONTHS)) or "all"
    return f"{origin}-{destination}|{trip}|{stops}|{months}"


def average(history: list[dict]) -> float | None:
    if len(history) < MIN_HISTORY:
        return None
    return sum(entry["price"] for entry in history) / len(history)


def discount_percent(price: float, avg: float) -> float:
    return (avg - price) / avg * 100


def alert_key(route: str, offer: Offer) -> str:
    return f"{route}|{offer.departure_at[:10]}|{(offer.return_at or '')[:10]}"


def is_duplicate(alerts: dict, key: str, price: float) -> bool:
    previous = alerts.get(key)
    if previous is None:
        return False
    return price > previous["price"] * (1 - REALERT_DROP_PERCENT / 100)


def prune_alerts(alerts: dict, now: datetime) -> None:
    cutoff = now - timedelta(days=ALERT_TTL_DAYS)
    for key in [k for k, v in alerts.items() if datetime.fromisoformat(v["sent_at"]) <= cutoff]:
        del alerts[key]


def process_route(state: dict, route: str, offer: Offer, now: datetime,
                  secrets: Secrets) -> str | None:
    """Porównuje ofertę z historią i dopisuje pomiar. Zwraca "sent", "failed" lub None."""
    history = state["routes"].get(route, [])
    avg = average(history)  # średnia tylko z wcześniejszych pomiarów
    result = None

    if avg is None:
        log.debug("%s: %.0f PLN, zbieram historię (%d/%d)",
                 route, offer.price, len(history) + 1, MIN_HISTORY)
    else:
        discount = discount_percent(offer.price, avg)
        log.info("%s: %.0f PLN, avg %.0f PLN, zniżka %.1f%%", route, offer.price, avg, discount)
        if discount >= MIN_DISCOUNT_PERCENT:
            key = alert_key(route, offer)
            if is_duplicate(state["alerts"], key, offer.price):
                log.info("%s: alert już wysłany, pomijam", route)
            elif send_telegram(secrets.telegram, secrets.chat_id,
                               build_message(offer, avg, discount)):
                # Zapis dopiero po potwierdzeniu: nieudany alert wróci w kolejnym przebiegu.
                state["alerts"][key] = {"price": offer.price, "sent_at": now.isoformat()}
                log.info("%s: alert wysłany", route)
                result = "sent"
            else:
                result = "failed"

    history.append({"checked_at": now.isoformat(timespec="seconds"), **asdict(offer)})
    state["routes"][route] = history[-HISTORY_LIMIT:]
    return result


def route_pairs() -> list[tuple[str, str]]:
    return [(o, d) for o in dict.fromkeys(ORIGINS)
            for d in dict.fromkeys(DESTINATIONS) if o != d]


def cheapest_offer(session: requests.Session, origin: str, destination: str) -> Offer | None:
    offers = [
        offer
        for month in DEPARTURE_MONTHS or [None]
        for offer in fetch_offers(session, origin, destination, month)
    ]
    allowed = (o for o in offers if o.origin_airport not in EXCLUDED_AIRPORTS)
    return min(allowed, key=lambda o: o.price, default=None)


FETCH_ERRORS = (requests.RequestException, RuntimeError, ValueError)


def run_test(secrets: Secrets, state: dict) -> int:
    """Jedna wiadomość testowa. Niczego nie zapisuje w prices.json."""
    session = build_session(secrets.travelpayouts)
    offer = avg = discount = None
    count = 0
    for origin, destination in route_pairs():
        try:
            offer = cheapest_offer(session, origin, destination)
        except FETCH_ERRORS as exc:
            log.warning("%s-%s: %s", origin, destination, exc)
            continue
        if offer:
            history = state["routes"].get(route_key(origin, destination), [])
            count = len(history)
            if history:  # w teście bez progu MIN_HISTORY
                avg = sum(e["price"] for e in history) / count
                discount = discount_percent(offer.price, avg)
            break

    text = "🧪 <b>TEST, to nie jest prawdziwy alert</b>\n\n"
    if offer:
        text += build_message(offer, avg, discount) + f"\nPomiarów w historii: {count}"
    else:
        text += "Travelpayouts nie zwrócił żadnej oferty (szczegóły w logu)."
    text += "\n\n" + sample_links()

    if not send_telegram(secrets.telegram, secrets.chat_id, text):
        return 1
    log.info("Test wysłany, prices.json bez zmian.")
    return 0 if offer else 1


def run(secrets: Secrets) -> int:
    try:
        state = load_state(PRICES_FILE)
    except (ValueError, OSError) as exc:
        log.error("Nie można odczytać %s: %s", PRICES_FILE.name, exc)
        return 1

    if TEST_MODE:
        return run_test(secrets, state)

    session = build_session(secrets.travelpayouts)
    now = datetime.now(timezone.utc)
    prune_alerts(state["alerts"], now)
    pairs = route_pairs()
    failed = sent = unsent = checked = 0
    started = time.monotonic()

    try:
        for origin, destination in pairs:
            if time.monotonic() - started > MAX_RUN_SECONDS:
                log.warning("Limit czasu: pominięte trasy: %d", len(pairs) - checked)
                break
            checked += 1
            if checked % 20 == 0:
                log.info("Postęp: %d/%d (%.0f s)", checked, len(pairs), time.monotonic() - started)
            try:
                cheapest = cheapest_offer(session, origin, destination)
            except FETCH_ERRORS as exc:
                # Niepełny wynik zafałszowałby średnią, więc trasy nie zapisujemy.
                failed += 1
                log.warning("%s-%s: %s", origin, destination, exc)
                continue
            if cheapest is None:
                log.debug("%s-%s: brak ofert w cache", origin, destination)
                continue
            result = process_route(state, route_key(origin, destination), cheapest, now, secrets)
            sent += result == "sent"
            unsent += result == "failed"
    finally:
        save_state(PRICES_FILE, state)  # także po nieoczekiwanym błędzie

    log.info("Trasy: %d, błędy: %d, alerty: %d, niewysłane: %d", len(pairs), failed, sent, unsent)
    if not pairs:
        log.error("Brak par tras do sprawdzenia.")
        return 1
    return 1 if unsent or failed == len(pairs) else 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        secrets = load_secrets()
    except ConfigError as exc:
        log.error("Błędna konfiguracja:\n%s", exc)
        return 2
    return run(secrets)


if __name__ == "__main__":
    sys.exit(main())

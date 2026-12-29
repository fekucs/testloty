"""Bot szukający tanich lotów: Travelpayouts -> prices.json, deals.json, Telegram."""

import html
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus

import requests

API_URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
CITIES_URL = "https://api.travelpayouts.com/data/{lang}/cities.json"

ORIGINS = ["KRK", "KTW", "WAW"]
CURRENCY = "pln"
MARKET = "pl"
MARKER = ""  # Twój marker afiliacyjny Travelpayouts (opcjonalnie)

PRICE_LIMIT = 200      # zł: poniżej tej ceny zawsze okazja
DISCOUNT = 0.25        # 25% poniżej średniej
MIN_SAMPLES = 5        # minimalna liczba dni historii, by ufać średniej
HISTORY_DAYS = 90
MAX_DEALS = 30
MAX_MESSAGES = 10      # limit powiadomień na jedno uruchomienie
RESEND_DROP = 0.10     # ponowny alert dopiero po spadku o kolejne 10%
RESEND_DAYS = 14

PRICES_FILE = Path("prices.json")
DEALS_FILE = Path("deals.json")


def months_ahead(today, count=12):
    """Bieżący miesiąc i kolejne `count` miesięcy jako RRRR-MM."""
    result = []
    for i in range(count + 1):
        year, month = divmod(today.month - 1 + i, 12)
        result.append(f"{today.year + year}-{month + 1:02d}")
    return result


def fetch_month(session, token, origin, month):
    """Zwraca listę ofert albo None, gdy zapytanie się nie powiodło."""
    params = {
        "origin": origin,
        "departure_at": month,
        "one_way": "true",
        "unique": "true",      # najtańszy bilet dla każdego kierunku
        "sorting": "price",
        "currency": CURRENCY,
        "market": MARKET,
        "limit": 1000,
        "page": 1,
    }
    for attempt in range(1, 4):
        try:
            r = session.get(API_URL, params=params,
                            headers={"X-Access-Token": token}, timeout=30)
            if r.status_code == 429 or r.status_code >= 500:
                raise requests.HTTPError(f"HTTP {r.status_code}")
            if r.status_code != 200:
                print(f"[{origin} {month}] HTTP {r.status_code}: {r.text[:200]}")
                return None
            payload = r.json()
            if not payload.get("success"):
                print(f"[{origin} {month}] błąd API: {payload.get('error')}")
                return None
            return payload.get("data") or []
        except (requests.RequestException, ValueError, AttributeError) as e:
            print(f"[{origin} {month}] próba {attempt}/3: {e}")
            if attempt < 3:
                time.sleep(5 * attempt)
    return None


def collect_offers(session, token, today):
    """Najtańsza oferta na trasę. Zwraca też lotniska z niepełnymi danymi."""
    best, incomplete, successes = {}, set(), 0
    for origin in ORIGINS:
        failures = 0
        for month in months_ahead(today):
            data = fetch_month(session, token, origin, month)
            time.sleep(0.3)
            if data is None:
                failures += 1
                continue
            successes += 1
            print(f"[{origin} {month}] ofert: {len(data)}")
            for item in data:
                try:
                    dest = item["destination"]
                    price = round(float(item["price"]))
                    date = item["departure_at"][:10]
                    link = item.get("link") or ""
                except (KeyError, TypeError, ValueError):
                    continue
                if price <= 0 or date < today.isoformat():
                    continue
                route = f"{origin}-{dest}"
                if route not in best or price < best[route]["price"]:
                    best[route] = {"origin": origin, "destination": dest,
                                   "price": price, "date": date, "link": link}
        if failures > 2:
            incomplete.add(origin)
    return best, incomplete, successes


def load_city_names(session):
    for lang in ("pl", "en"):
        try:
            r = session.get(CITIES_URL.format(lang=lang), timeout=60)
            r.raise_for_status()
            names = {}
            for city in r.json():
                name = city.get("name") or (city.get("name_translations") or {}).get("en")
                if city.get("code") and name:
                    names[city["code"]] = name
            if names:
                return names
        except (requests.RequestException, ValueError, AttributeError, TypeError) as e:
            print(f"Nie udało się pobrać nazw miast ({lang}): {e}")
    return {}


def load_state():
    if not PRICES_FILE.exists():
        return {"history": {}, "sent": {}}
    # Uszkodzony plik celowo przerywa działanie, by nie nadpisać historii.
    state = json.loads(PRICES_FILE.read_text(encoding="utf-8") or "{}")
    state.setdefault("history", {})
    state.setdefault("sent", {})
    return state


def save_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def update_history(state, offers, incomplete, today):
    """Liczy średnie z poprzednich dni i dopisuje dzisiejsze minimum."""
    cutoff = (today - timedelta(days=HISTORY_DAYS)).isoformat()
    day = today.isoformat()
    history = state["history"]

    for route in list(history):
        history[route] = {d: p for d, p in history[route].items() if d >= cutoff}
        if not history[route]:
            del history[route]

    for route, offer in offers.items():
        days = history.get(route, {})
        past = [p for d, p in days.items() if d != day]
        offer["samples"] = len(past)
        offer["avg_price"] = round(sum(past) / len(past)) if past else None
        if offer["origin"] not in incomplete:
            days[day] = min(offer["price"], days.get(day, offer["price"]))
            history[route] = days


def discount(offer):
    if offer["samples"] < MIN_SAMPLES or not offer["avg_price"]:
        return 0.0
    return 1 - offer["price"] / offer["avg_price"]


def is_deal(offer):
    return offer["price"] < PRICE_LIMIT or discount(offer) >= DISCOUNT


def build_deals(offers, names, now):
    ranked = sorted(offers.values(),
                    key=lambda o: (not is_deal(o), -discount(o), o["price"]))
    deals = []
    for o in ranked[:MAX_DEALS]:
        origin_name = names.get(o["origin"], o["origin"])
        dest_name = names.get(o["destination"], o["destination"])
        flight_url = f"https://www.aviasales.com{o['link']}" if o["link"] else "https://www.aviasales.com/"
        if MARKER:
            flight_url += ("&" if "?" in flight_url else "?") + f"marker={MARKER}"
        description = f"Lot w jedną stronę {origin_name} – {dest_name} za {o['price']} zł."
        if discount(o) > 0:
            description += f" {round(discount(o) * 100)}% poniżej średniej."
        deals.append({
            "id": f"{o['origin']}-{o['destination']}-{o['date']}",
            "title": f"{dest_name} za {o['price']} zł",
            "route": f"{origin_name} – {dest_name}",
            "origin": o["origin"],
            "destination": o["destination"],
            "dates": o["date"],
            "price": o["price"],
            "avg_price": o["avg_price"],
            "category": "loty",
            "description": description,
            "image": "",
            "flight_url": flight_url,
            "hotel_url": f"https://www.booking.com/searchresults.html?ss={quote_plus(dest_name)}",
            "updated_at": now.isoformat(timespec="seconds"),
        })
    return deals


def should_notify(offer, previous, today):
    if not previous or previous["date"] < today.isoformat():
        return True
    age = today - datetime.fromisoformat(previous["sent_on"]).date()
    return age.days >= RESEND_DAYS or offer["price"] <= previous["price"] * (1 - RESEND_DROP)


def send_telegram(session, token, chat_id, text):
    try:
        r = session.post(f"https://api.telegram.org/bot{token}/sendMessage",
                         json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
                         timeout=30)
        if r.status_code == 200:
            return True
        print(f"Telegram HTTP {r.status_code}: {r.text[:200]}")
    except requests.RequestException as e:
        # Bez treści wyjątku: URL zawiera token bota.
        print(f"Telegram: błąd połączenia ({type(e).__name__})")
    return False


def notify(session, token, chat_id, state, deals, offers, today):
    sent_count = 0
    for deal in deals:
        route = f"{deal['origin']}-{deal['destination']}"
        offer = offers[route]
        if sent_count >= MAX_MESSAGES:
            break
        if not is_deal(offer) or not should_notify(offer, state["sent"].get(route), today):
            continue
        lines = [f"✈️ <b>{html.escape(deal['route'])}</b>: {deal['price']} zł",
                 f"📅 {deal['dates']}"]
        if discount(offer) > 0:
            lines.append(f"📉 {round(discount(offer) * 100)}% poniżej średniej ({deal['avg_price']} zł)")
        lines.append(f'<a href="{html.escape(deal["flight_url"])}">Sprawdź lot</a>')
        if send_telegram(session, token, chat_id, "\n".join(lines)):
            state["sent"][route] = {"price": offer["price"], "date": offer["date"],
                                    "sent_on": today.isoformat()}
            sent_count += 1
        time.sleep(1.5)
    print(f"Wysłane powiadomienia: {sent_count}")


def main():
    required = ("TRAVELPAYOUTS_TOKEN", "TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID")
    env = {name: os.environ.get(name, "").strip() for name in required}
    missing = [name for name, value in env.items() if not value]
    if missing:
        sys.exit(f"Brak zmiennych środowiskowych: {', '.join(missing)}")

    now = datetime.now(timezone.utc)
    today = now.date()
    state = load_state()

    with requests.Session() as session:
        offers, incomplete, successes = collect_offers(session, env["TRAVELPAYOUTS_TOKEN"], today)
        if not successes:
            sys.exit("Żadne zapytanie do API się nie powiodło. Sprawdź token.")
        if not offers:
            print("API nie zwróciło ofert; pliki pozostają bez zmian.")
            return

        update_history(state, offers, incomplete, today)
        deals = build_deals(offers, load_city_names(session), now)
        save_json(DEALS_FILE, deals)
        notify(session, env["TELEGRAM_TOKEN"], env["TELEGRAM_CHAT_ID"],
               state, deals, offers, today)

    save_json(PRICES_FILE, state)
    print(f"Trasy: {len(offers)}, w deals.json: {len(deals)}")


if __name__ == "__main__":
    main()

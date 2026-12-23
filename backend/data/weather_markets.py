"""Daily-high contracts. A market represents one interval of *integer* °F."""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger("trading_bot")

# The same city can have a different station on each exchange.
CITIES = {
    "nyc": ("New York City", "America/New_York", "KLGA"),
    "chicago": ("Chicago", "America/Chicago", "KORD"),
    "miami": ("Miami", "America/New_York", "KMIA"),
    "los_angeles": ("Los Angeles", "America/Los_Angeles", "KLAX"),
    "denver": ("Denver", "America/Denver", "KDEN"),
}
MONTHS = (
    "January February March April May June July August September October November December".split()
)


@dataclass
class WeatherMarket:
    slug: str  # event, never the individual bucket
    market_id: str
    platform: str
    title: str
    city_key: str
    city_name: str
    target_date: date
    threshold_f: float  # display only, never use a midpoint to evaluate payout
    metric: str
    direction: str
    yes_price: float
    no_price: float
    volume: float = 0.0
    closed: bool = False
    low_f: int | None = None
    high_f: int | None = None
    station: str = ""
    fee_rate: float = 0.0
    yes_size: float = 0.0
    no_size: float = 0.0
    min_size: float = 1.0


def bounds_label(lo: int | None, hi: int | None) -> tuple[str, float]:
    if lo is None and hi is not None:
        return "below", hi
    if hi is None and lo is not None:
        return "above", lo
    if lo is None or hi is None or lo > hi:
        raise ValueError("Invalid temperature interval")
    return "between", (lo + hi) / 2


def finite(value) -> float:
    if isinstance(value, bool):
        raise ValueError("Boolean instead of number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Nonfinite number")
    return number


def utc_time(text: str) -> datetime:
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("Missing UTC offset")
    return value


def _event_slug(city: str, day: date) -> str:
    return (
        f"highest-temperature-in-{city.replace('_', '-')}-on-"
        f"{MONTHS[day.month - 1].lower()}-{day.day}-{day.year}"
    )


def _parse_weather_market_title(title: str, target_date: date) -> dict | None:
    """Require the date supplied by the event, including its year at rollover."""
    q = re.fullmatch(
        r"Will the highest temperature in (.+?) be "
        r"(?:(?:between )?(-?\d+)(?:°F)?\s*(?:[-–]|to|and)\s*(-?\d+)°F"
        r"|(-?\d+)°F(?: or (below|higher|lower|above))?)"
        r" on ([a-z]+) (\d{1,2})(?:,? (\d{4}))?\?",
        title.strip(),
        re.IGNORECASE,
    )
    if not q:
        return None
    city, lower, upper, value, tail, month, day, year = q.groups()
    aliases = {name.lower(): key for key, (name, _, _) in CITIES.items()}
    aliases.update({"nyc": "nyc", "new york": "nyc"})
    key = aliases.get(city.lower())
    if (
        not key
        or month.lower() != MONTHS[target_date.month - 1].lower()
        or int(day) != target_date.day
        or (year and int(year) != target_date.year)
    ):
        return None
    if value is not None:
        tail = (tail or "").lower()
        lo = None if tail in ("below", "lower") else int(value)
        hi = None if tail in ("above", "higher") else int(value)
    else:
        lo, hi = int(lower), int(upper)
        if lo > hi:
            return None
    if any(abs(x) > 200 for x in (lo, hi) if x is not None):
        return None
    direction, threshold = bounds_label(lo, hi)
    return dict(
        city_key=key,
        city_name=CITIES[key][0],
        target_date=target_date,
        low_f=lo,
        high_f=hi,
        metric="high",
        direction=direction,
        threshold_f=threshold,
    )


def _bucket_slugs(event: str, lo: int | None, hi: int | None) -> set[str]:
    if lo is None:
        endings = {f"{hi}forbelow", f"{hi}forlower"}
    elif hi is None:
        endings = {f"{lo}forhigher", f"{lo}forabove"}
    elif lo == hi:
        endings = {f"{lo}f"}
    else:
        endings = {f"{lo}-{hi}f", f"{lo}f-{hi}f"}
    return {f"{event}-{suffix}" for suffix in endings}


def _tokens(m: dict) -> tuple[str, str]:
    def pair(field):
        items = m[field]
        if isinstance(items, str):
            items = json.loads(items)
        if not isinstance(items, list) or len(items) != 2:
            raise ValueError("Expected two sides")
        return items

    tokens = pair("clobTokenIds")
    labels = [x.lower() for x in pair("outcomes")]
    if (
        set(labels) != {"yes", "no"}
        or tokens[0] == tokens[1]
        or not all(isinstance(t, str) and t.isdigit() for t in tokens)
    ):
        raise ValueError("Invalid outcome / token mapping")
    return tokens[labels.index("yes")], tokens[labels.index("no")]


def _fee(m: dict) -> float:
    if m.get("feesEnabled") is False:
        return 0.0
    if m.get("feesEnabled") is not True or m["feeSchedule"]["exponent"] != 1:
        raise ValueError("Unsupported or absent fee schedule")
    rate = finite(m["feeSchedule"]["rate"])
    if not 0 < rate <= 1:
        raise ValueError("Invalid rate")
    return rate


def _verified_station(m: dict, city: str) -> str:
    station = CITIES[city][2]
    src = urlsplit(m["resolutionSource"])
    text = m["description"]
    if (
        src.scheme != "https"
        or src.hostname != "aviationweather.gov"
        or src.path != "/api/data/metar"
        or parse_qs(src.query).get("ids") != [station]
        or set(re.findall(r"\((K[A-Z]{3})\)", text)) != {station}
        or "highest temperature" not in text.lower()
        or "routine" not in text.lower()
        or "METAR" not in text
    ):
        raise ValueError("Unsupported settlement source or station")
    return station


def _ask(book: dict, condition: str, now: datetime) -> tuple[float, float, float]:
    # A book for a different condition or an old snapshot cannot price this order.
    age = now.timestamp() - finite(book["timestamp"]) / 1000
    if book["market"] != condition or not -5 <= age <= 120:
        raise ValueError("Stale or mismatched book")
    price, size = min((finite(row["price"]), finite(row["size"])) for row in book["asks"])
    minimum = finite(book["min_order_size"])
    if not (0 < price < 1 and size >= minimum > 0):
        raise ValueError("Unavailable ask")
    return price, size, minimum


async def fetch_polymarket_weather_markets(
    city_keys: list[str] | None = None,
) -> list[WeatherMarket]:
    """Discover exact city/day slugs and price both sides from the public CLOB."""
    slugs = {}
    for city in CITIES if city_keys is None else city_keys:
        if city not in CITIES:
            continue
        today = datetime.now(ZoneInfo(CITIES[city][1])).date()
        for offset in range(3):
            day = today + timedelta(days=offset)
            slugs[_event_slug(city, day)] = (city, day)
    if not slugs:
        return []

    result = []
    candidates = {}
    invalid = (KeyError, TypeError, ValueError, AttributeError, OverflowError)
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            resp = await client.get(
                "https://gamma-api.polymarket.com/events",
                params={
                    "closed": "false",
                    "active": "true",
                    "slug": list(slugs),
                    "limit": len(slugs),
                },
            )
            resp.raise_for_status()
            for event in resp.json():
                slug = event.get("slug")
                if slug not in slugs or event.get("closed") is not False:
                    continue
                city, day = slugs[slug]
                for m in event.get("markets") or []:
                    try:
                        if (
                            m.get("closed") is not False
                            or m.get("active") is not True
                            or m.get("acceptingOrders") is not True
                            or m.get("enableOrderBook") is not True
                            or utc_time(m["endDate"]) <= datetime.now(timezone.utc)
                        ):
                            continue
                        parsed = _parse_weather_market_title(m["question"], day)
                        if not parsed or parsed["city_key"] != city or not str(m["id"]).isdigit():
                            continue
                        if not m["conditionId"] or m["slug"] not in _bucket_slugs(
                            slug, parsed["low_f"], parsed["high_f"]
                        ):
                            continue
                        contract = WeatherMarket(
                            slug,
                            str(m["id"]),
                            "polymarket",
                            m["question"],
                            **parsed,
                            station=_verified_station(m, city),
                            fee_rate=_fee(m),
                            yes_price=0,
                            no_price=0,
                            volume=finite(m.get("volume") or 0),
                        )
                        candidates[contract.market_id] = (contract, m["conditionId"], _tokens(m))
                    except invalid:
                        continue
        except (httpx.HTTPError, *invalid) as exc:
            logger.warning("Polymarket event discovery failed: %s", exc)
            return []

        rows = list(candidates.values())
        for index in range(0, len(rows), 50):
            chunk = rows[index : index + 50]
            try:
                response = await client.post(
                    "https://clob.polymarket.com/books",
                    json=[{"token_id": t} for _, _, tokens in chunk for t in tokens],
                )
                response.raise_for_status()
                books = {book["asset_id"]: book for book in response.json()}
                now = datetime.now(timezone.utc)
            except (httpx.HTTPError, *invalid) as exc:
                logger.warning("Polymarket price discovery failed: %s", exc)
                continue
            for contract, condition, (yes, no) in chunk:
                try:
                    y, ys, ymin = _ask(books[yes], condition, now)
                    n, ns, nmin = _ask(books[no], condition, now)
                    if y + n < 1:
                        continue
                    contract.yes_price, contract.no_price = y, n
                    contract.yes_size, contract.no_size = ys, ns
                    contract.min_size = max(ymin, nmin)
                    result.append(contract)
                except invalid:
                    continue
    return result

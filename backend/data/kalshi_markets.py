"""Validated Kalshi US daily-high series. Unknown rule versions are ineligible."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import httpx

from backend.data.kalshi_client import KalshiClient
from backend.data.weather_markets import (
    CITIES,
    MONTHS,
    WeatherMarket,
    bounds_label,
    finite,
    utc_time,
)

logger = logging.getLogger("trading_bot")
CITY_SERIES = {
    "nyc": "KXHIGHNY",
    "chicago": "KXHIGHCHI",
    "miami": "KXHIGHMIA",
    "los_angeles": "KXHIGHLAX",
    "denver": "KXHIGHDEN",
}
STATIONS = {
    "nyc": "KNYC",
    "chicago": "KMDW",
    "miami": "KMIA",
    "los_angeles": "KLAX",
    "denver": "KDEN",
}

# Approved US Weather Company rules. Dates alone never prove which rules applied.
TWC_START = date(2026, 9, 3)
TWC_SECONDARY_SHA256 = "c1f11eaf372267f2e69ca8ba131916928052ec5e92138e45c16e197f2d4bb507"
MONTH_NO = {m[:3].upper(): idx for idx, m in enumerate(MONTHS, 1)}
INVALID = (ValueError, TypeError, OverflowError, AttributeError, KeyError)


def _strike(value) -> int | None:
    if value is None:
        return None
    number = finite(value)
    if not number.is_integer() or abs(number) > 250:
        raise ValueError("Not an integer Fahrenheit strike")
    return int(number)


def _payoff(m: dict, event: str, location: str, day: date) -> tuple[int | None, int | None]:
    floor, cap = _strike(m.get("floor_strike")), _strike(m.get("cap_strike"))
    kind = m["strike_type"]
    if kind == "between" and floor is not None and cap == floor + 1:
        bounds = floor, cap
        suffix = f"B{floor + 0.5:.1f}"
        condition = f"between {floor}-{cap}"
    elif kind == "greater" and floor is not None and cap is None:
        bounds = floor + 1, None
        suffix = f"T{floor}"
        condition = f"greater than {floor}"
    elif kind == "less" and floor is None and cap is not None:
        bounds = None, cap - 1
        suffix = f"T{cap}"
        condition = f"less than {cap}"
    else:
        raise ValueError("Unrecognized strike convention")
    expected = (
        f"If the maximum temperature recorded at {location} for "
        f"{MONTHS[day.month - 1][:3]} {day.day}, {day.year}, is {condition}° fahrenheit "
        "according to The Weather Company, then the market resolves to Yes."
    )
    if m["ticker"] != f"{event}-{suffix}" or m["rules_primary"] != expected:
        raise ValueError("Market terms do not match ticker and strikes")
    return bounds


def _quotes(m: dict) -> tuple[float, float, float, float]:
    """No quote is represented by zero. Historical settlements need no order book."""
    missing = (0.0, 0.0, 0.0, 0.0)
    try:
        y = finite(m["yes_ask_dollars"])
        n = finite(m["no_ask_dollars"])
        bid = finite(m["yes_bid_dollars"])
        if (
            not 0 < bid < y < 1
            or abs(1 - bid - n) > 1e-8
            or abs(1 - finite(m["no_bid_dollars"]) - y) > 1e-8
            or any(abs(p * 100 - round(p * 100)) > 1e-8 for p in (y, n))
        ):
            return missing
        ys, ns = finite(m["yes_ask_size_fp"]), finite(m["yes_bid_size_fp"])
        return (y, n, ys, ns) if min(ys, ns) > 0 else missing
    except INVALID:
        return missing


def parse_kalshi_market(m: dict, city_key: str, *, research=False) -> WeatherMarket | None:
    """Parse a single live or archived contract, independently of its execution time."""
    try:
        event = m["event_ticker"]
        if research and city_key in ("las_vegas", "new_orleans"):
            series, name, station = {
                "las_vegas": ("KXHIGHTLV", "Las Vegas", "KLAS"),
                "new_orleans": ("KXHIGHTNOLA", "New Orleans", "KMSY"),
            }[city_key]
        else:
            series, name, station = CITY_SERIES[city_key], CITIES[city_key][0], STATIONS[city_key]
        stamp = re.fullmatch(series + r"-(\d\d)([A-Z]{3})(\d\d)", event)
        if not stamp:
            return None
        yy, mon, dd = stamp.groups()
        day = date(2000 + int(yy), MONTH_NO[mon], int(dd))
        secondary = m["rules_secondary"].strip().encode("utf-8")
        if (
            day < TWC_START
            or m["market_type"] != "binary"
            or m["price_level_structure"] != "linear_cent"
            or finite(m["notional_value_dollars"]) != 1
            or hashlib.sha256(secondary).hexdigest() != TWC_SECONDARY_SHA256
        ):
            return None
        lo, hi = _payoff(m, event, f"{name} (CLI{station[1:]})", day)
        direction, threshold = bounds_label(lo, hi)
        yes, no, yes_size, no_size = _quotes(m)
        return WeatherMarket(
            event,
            m["ticker"],
            "kalshi",
            m.get("title") or m["ticker"],
            city_key,
            name,
            day,
            threshold,
            "high",
            direction,
            yes,
            no,
            volume=finite(m.get("volume_fp") or 0),
            closed=m.get("status") != "active",
            low_f=lo,
            high_f=hi,
            station=station,
            fee_rate=0.07,
            yes_size=yes_size,
            no_size=no_size,
        )
    except INVALID:
        return None


def parse_kalshi_event(
    markets: list[dict], city_key: str, *, research=False
) -> list[WeatherMarket]:
    """Only accept a complete, non-overlapping six-contract Fahrenheit ladder."""
    if len(markets) != 6:
        return []
    ladder = []
    for m in markets:
        item = parse_kalshi_market(m, city_key, research=research)
        if not item or (ladder and item.slug != ladder[0].slug):
            return []
        ladder.append(item)
    ladder.sort(key=lambda x: x.low_f if x.low_f is not None else float("-inf"))
    if ladder[0].low_f is not None or ladder[-1].high_f is not None:
        return []
    for left, right in zip(ladder, ladder[1:]):
        if left.high_f is None or right.low_f != left.high_f + 1:
            return []
    return ladder


def _is_open(m: dict, now: datetime) -> bool:
    try:
        return (
            m["status"] == "active"
            and not m.get("result")
            and not m.get("settlement_ts")
            and not m.get("fee_waiver_expiration_time")
            and utc_time(m["open_time"]) <= now < utc_time(m["close_time"])
        )
    except INVALID:
        return False


async def _series_markets(city: str) -> list[WeatherMarket]:
    series = CITY_SERIES[city]
    client = KalshiClient()
    groups = defaultdict(list)
    try:
        spec = (await client.get_series(series))["series"]
        if (
            spec["ticker"] != series
            or spec["fee_type"] != "quadratic"
            or finite(spec["fee_multiplier"]) != 1
        ):
            logger.warning("Unverified fee schedule for %s", series)
            return []
        params = {"series_ticker": series, "status": "open", "limit": 200}
        cursors = set()
        while True:
            page = await client.get_markets(params)
            for record in page["markets"]:
                groups[record["event_ticker"]].append(record)
            cursor = page.get("cursor")
            if not cursor:
                break
            if cursor in cursors or len(cursors) > 20:
                raise ValueError("Unexpected pagination")
            params["cursor"] = cursor
            cursors.add(cursor)
    except (httpx.HTTPError, *INVALID) as exc:
        logger.warning("Kalshi market discovery failed for %s: %s", series, exc)
        return []

    now = datetime.now(timezone.utc)
    today = now.astimezone(ZoneInfo(CITIES[city][1])).date()
    result = []
    for event, records in groups.items():
        ladder = parse_kalshi_event(records, city)
        if not ladder:
            logger.warning("Skipping incomplete or unverified Kalshi event %s", event)
            continue
        if ladder[0].target_date >= today and all(_is_open(m, now) for m in records):
            result.extend(m for m in ladder if m.yes_price and m.no_price)
    return result


async def fetch_kalshi_weather_markets(city_keys: list[str] | None = None) -> list[WeatherMarket]:
    """Read market data only. Portfolio credentials are not required."""
    cities = CITY_SERIES if city_keys is None else dict.fromkeys(city_keys)
    batches = await asyncio.gather(*(_series_markets(c) for c in cities if c in CITY_SERIES))
    return [market for batch in batches for market in batch]

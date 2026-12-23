"""Opt-in, date-bounded Denver/Miami paper scans. No account or order API."""

import asyncio
import hashlib
import json
import logging
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from backend.config import settings
from backend.core.intraday import HOURS, intraday_predict, rank
from backend.data import weather
from backend.data.kalshi_client import KalshiClient
from backend.data.kalshi_markets import (
    TWC_SECONDARY_SHA256,
    fetch_kalshi_weather_markets,
)
from backend.data.weather_markets import finite, utc_time

UTC = timezone.utc
FOCUS = ("denver", "miami")
START, END = date(2026, 12, 24), date(2027, 2, 21)
CUTOFF = datetime(2026, 12, 23, tzinfo=UTC)
PROFILE = Path(weather.__file__).with_name("intraday_profile.json")
PROFILE_DIGEST = "10a91f3d6bfb1d7902f7491c14f54bb2d699849fdc29b9a0e8b4963639770e7f"
logger = logging.getLogger("trading_bot")
_snapshots = {}
_INVALID = (
    KeyError,
    ValueError,
    TypeError,
    OSError,
    IndexError,
    AttributeError,
    ArithmeticError,
    httpx.HTTPError,
)


def load_profile():
    """Only accept the exact pre-registered parameters. Ignore JSON formatting."""
    data = json.loads(PROFILE.read_text(encoding="utf-8-sig"))
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if not (
        hashlib.sha256(encoded.encode("ascii")).hexdigest() == PROFILE_DIGEST
        and data["terms"] == TWC_SECONDARY_SHA256
        and utc_time(data["fit_before"]) == CUTOFF
        and data["start"] == START.isoformat()
        and data["end"] == END.isoformat()
        and len(data["beta"]) == 6
        and all(map(isfinite, data["beta"]))
    ):
        raise ValueError("Unverified intraday profile")
    for city in FOCUS:
        for hour in HOURS:
            rows = data["history"][city][str(hour)]
            if not 12 <= len(rows) <= 45 or len({r["date"] for r in rows}) != len(rows):
                raise ValueError("Incomplete or duplicated station history")
            for row in rows:
                if not (
                    date.fromisoformat(row["date"]) < CUTOFF.date()
                    and utc_time(row["settled"]) < CUTOFF
                    and all(isfinite(row[k]) for k in ("error", "rise", "cooling"))
                ):
                    raise ValueError("Invalid intraday history")
    return data


def _windows(cities, now):
    slots = {}
    for city in FOCUS:
        if city not in cities:
            continue
        local = now.astimezone(ZoneInfo(weather.CITY_CONFIG[city]["timezone"]))
        if START <= local.date() <= END and local.hour in HOURS and local.minute < 5:
            slots[city] = (local.date(), local.hour)
    return slots


async def _forecasts(slots, entry, profile):
    # The two US stations share a UTC calendar day in all eligible windows.
    result = {c: _snapshots[c][1] for c in slots if c in _snapshots and _snapshots[c][0] == entry}
    missing = [c for c in slots if c not in result]
    if not missing:
        return result
    day = entry.date()
    tomorrow = day + timedelta(days=1)
    params = weather.obs_params(missing[0], day, tomorrow)
    params["station"] = [weather.CITY_CONFIG[c]["station"][1:] for c in missing]
    async with httpx.AsyncClient(timeout=20) as client:
        obs = await client.get(weather.OBS, params=params)
        obs.raise_for_status()
        readings = weather.observations(obs.text)

        async def refresh(city):
            hour = slots[city][1]
            station = weather.CITY_CONFIG[city]["station"]
            # Only the origin station and reports old enough at the exact decision time.
            start = weather.climate_start(city, day)
            cutoff = entry - timedelta(minutes=20)
            series = [(t, v) for t, v in readings.get(station, ()) if start <= t <= cutoff]
            if not series or entry - series[-1][0] > timedelta(minutes=100):
                return
            try:
                res = await client.get(
                    weather.FORECAST, params=weather.forecast_params(city, day, tomorrow)
                )
                res.raise_for_status()
                grid = weather.parse_grid(city, res.json())
                fc = intraday_predict(
                    city, day, hour, grid, {station: series}, profile["history"][city][str(hour)]
                )
                if fc and fc.station == station and fc.target_date == day and fc.city_key == city:
                    result[city] = fc
                    _snapshots[city] = (entry, fc)
                    weather.publish_forecast(fc)
            except _INVALID as exc:
                logger.warning("Intraday data unavailable for %s: %s", city, exc)

        await asyncio.gather(*(refresh(c) for c in missing))
    return result


async def _with_hourly_volume(markets, entry):
    # The market endpoint reports cumulative volume. Only the just-closed 60-minute
    # candle can qualify liquidity. Keep live visible bid/ask depth independently.
    if not markets:
        return []
    stamp = int(entry.timestamp())
    data = await KalshiClient().get(
        "/markets/candlesticks",
        params={
            "market_tickers": ",".join(m.market_id for m in markets),
            "period_interval": 60,
            "start_ts": stamp - 3600,
            "end_ts": stamp,
        },
    )
    volume = {}
    for item in data["markets"]:
        ticker = item["market_ticker"]
        matches = [c for c in item["candlesticks"] if c["end_period_ts"] == stamp]
        if len(matches) > 1 or ticker in volume:
            raise ValueError("Duplicate hourly volume")
        if matches:
            volume[ticker] = finite(matches[0]["volume_fp"])
    return [replace(m, volume=volume[m.market_id]) for m in markets if m.market_id in volume]


async def scan_intraday(cities):
    """Refresh each hourly weather snapshot once and price the best feasible side."""
    if settings.WEATHER_STRATEGY != "intraday" or not (
        settings.WEATHER_ENABLED and settings.KALSHI_ENABLED
    ):
        return []
    now = datetime.now(UTC)
    slots = _windows(cities, now)
    if not slots:
        return []
    entry = now.replace(minute=0, second=0, microsecond=0)
    try:
        profile = load_profile()
        forecasts = await _forecasts(slots, entry, profile)
        if not forecasts:
            return []
        markets = await fetch_kalshi_weather_markets(list(forecasts))
        current = [
            m
            for m in markets
            if m.city_key in forecasts
            and m.target_date == slots[m.city_key][0]
            and m.station == forecasts[m.city_key].station
        ]
        current = await _with_hourly_volume(current, entry)
        if not entry <= datetime.now(UTC) < entry + timedelta(minutes=5):
            return []
        signals = []
        for city, fc in forecasts.items():
            choices = rank(
                [m for m in current if m.city_key == city],
                fc,
                slots[city][1],
                profile["beta"],
                settings.WEATHER_SLIPPAGE_CENTS,
                settings,
            )
            if choices:
                best = next((s for s in choices if s.passes_threshold), choices[0])
                best.sources = [*best.sources, f"intraday-{slots[city][1]:02d}"]
                signals.append(best)
        return signals
    except _INVALID as exc:
        logger.warning("Intraday scan skipped: %s", exc)
        return []

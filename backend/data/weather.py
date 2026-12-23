"""Station-specific daily highs, using the same inputs in paper and replay."""

import asyncio
import csv
import io
import json
import logging
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from statistics import NormalDist, mean
from zoneinfo import ZoneInfo

import httpx

UTC = timezone.utc
MODELS = ("ecmwf_ifs025", "gfs_seamless", "icon_global")
FORECAST = "https://previous-runs-api.open-meteo.com/v1/forecast"
OBS = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
CITY_CONFIG = {
    # Geographic transfer checks only. Not part of the trading universe.
    "las_vegas": dict(
        name="Las Vegas", station="KLAS", lat=36.072, lon=-115.163, timezone="America/Los_Angeles"
    ),
    "new_orleans": dict(
        name="New Orleans", station="KMSY", lat=29.998, lon=-90.278, timezone="America/Chicago"
    ),
    "nyc": dict(
        name="New York City", station="KNYC", lat=40.779, lon=-73.9692, timezone="America/New_York"
    ),
    "chicago": dict(
        name="Chicago", station="KMDW", lat=41.7868, lon=-87.7522, timezone="America/Chicago"
    ),
    "miami": dict(
        name="Miami", station="KMIA", lat=25.7959, lon=-80.2870, timezone="America/New_York"
    ),
    "los_angeles": dict(
        name="Los Angeles",
        station="KLAX",
        lat=33.9416,
        lon=-118.4085,
        timezone="America/Los_Angeles",
    ),
    "denver": dict(
        name="Denver", station="KDEN", lat=39.8466, lon=-104.6562, timezone="America/Denver"
    ),
}


def noon(city, day):
    return datetime.combine(day, time(12), ZoneInfo(CITY_CONFIG[city]["timezone"])).astimezone(UTC)


def climate_start(city, day):
    """US local standard time, including during daylight saving."""
    local = datetime.combine(day, time(), ZoneInfo(CITY_CONFIG[city]["timezone"]))
    return local.astimezone(UTC) + local.dst()


def forecast_params(city, start, end):
    site = CITY_CONFIG[city]
    return dict(
        latitude=site["lat"],
        longitude=site["lon"],
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        hourly="temperature_2m_previous_day1",
        models=",".join(MODELS),
        timezone="GMT",
        temperature_unit="fahrenheit",
    )


def obs_params(city, start, end):
    return dict(
        station=CITY_CONFIG[city]["station"][1:],
        data="tmpc",
        year1=start.year,
        month1=start.month,
        day1=start.day,
        year2=end.year,
        month2=end.month,
        day2=end.day,
        tz="Etc/UTC",
        format="onlycomma",
        latlon="no",
        elev="no",
        missing="M",
        trace="T",
        direct="no",
        report_type=[3, 4],
    )


def parse_grid(city, raw):
    site = CITY_CONFIG[city]
    if (
        raw["utc_offset_seconds"] != 0
        or abs(raw["latitude"] - site["lat"]) > 0.25
        or abs(raw["longitude"] - site["lon"]) > 0.25
    ):
        raise ValueError("Wrong station grid or time zone")
    fields = ["temperature_2m_previous_day1_" + m for m in MODELS]
    if any(raw["hourly_units"][k] != "°F" for k in fields):
        raise ValueError("Expected Fahrenheit")
    grid = {}
    h = raw["hourly"]
    for i, stamp in enumerate(h["time"]):
        t = datetime.fromisoformat(stamp).replace(tzinfo=UTC)
        if t in grid:
            raise ValueError("Duplicate model time")
        vals = [h[k][i] for k in fields]
        if all(x is not None and -150 <= x <= 180 for x in vals):
            grid[t] = mean(vals)
    return grid


def observations(text):
    result = defaultdict(dict)
    for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff"))):
        if row["tmpc"] in ("", "M"):
            continue
        t = datetime.fromisoformat(row["valid"]).replace(tzinfo=UTC)
        v = float(row["tmpc"]) * 1.8 + 32
        site = result["K" + row["station"]]
        if not -150 <= v <= 180 or site.setdefault(t, v) != v:
            raise ValueError("Invalid/conflicting station observation")
    return {station: sorted(values.items()) for station, values in result.items()}


@dataclass(frozen=True)
class Forecast:
    city_key: str
    target_date: date
    station: str
    raw: float
    adjusted: float
    observed_high: float
    observed_at: datetime
    mean_high: float
    std_high: float

    def probability(self, low, high):
        distribution = NormalDist(self.mean_high, self.std_high)
        right = 1 if high is None else distribution.cdf(high + 0.5)
        left = 0 if low is None else distribution.cdf(low - 0.5)
        return max(0.0, min(1.0, right - left))


def predict(city, day, grid, readings, bias=0.0, sigma=3.0):
    """Last available observation = 11:40 local. No daily actuals enter this step."""
    start, entry = climate_start(city, day), noon(city, day)
    hours = [start + timedelta(hours=i) for i in range(24)]
    # previous_day1 is defined relative to each valid hour. Even the last
    # forecast must already be available, allowing six hours for publication.
    if max(hours) - timedelta(hours=18) > entry or any(t not in grid for t in hours):
        return None
    usable = [
        (t, v)
        for t, v in readings.get(CITY_CONFIG[city]["station"], [])
        if start <= t <= entry - timedelta(minutes=20)
    ]
    if not usable:
        return None
    t, current = max(usable)
    if entry - t > timedelta(minutes=100):
        return None
    h = t.replace(minute=0, second=0, microsecond=0)
    expected = grid[h] + (grid[h + timedelta(hours=1)] - grid[h]) * (t - h).total_seconds() / 3600
    high = max(v for _, v in usable)
    remaining = max(grid[x] for x in hours if x > t)
    adjusted = max(high, remaining + 0.6 * (current - expected))
    if not (math.isfinite(bias) and math.isfinite(sigma) and sigma >= 1.3):
        raise ValueError("Invalid station calibration")
    return Forecast(
        city,
        day,
        CITY_CONFIG[city]["station"],
        max(grid[x] for x in hours),
        adjusted,
        high,
        t,
        adjusted + bias,
        sigma,
    )


@lru_cache(maxsize=1)
def parameters():
    profile = json.loads(Path(__file__).with_name("noon_profile.json").read_text(encoding="utf8"))
    if (
        profile["start"] != "2026-09-03"
        or profile["cutoff"] != "2026-10-21T00:00:00+00:00"
        or profile["terms"] != "c1f11eaf372267f2e69ca8ba131916928052ec5e92138e45c16e197f2d4bb507"
    ):
        raise ValueError("Unverified calibration")
    return profile["stations"]


_last = {}


def publish_forecast(fc):
    _last[fc.city_key] = fc


def latest_forecasts():
    from backend.config import settings

    if settings.WEATHER_STRATEGY == "noon":
        return list(_last.values())
    now = datetime.now(UTC)
    return [
        fc
        for fc in _last.copy().values()
        if fc.target_date == now.astimezone(ZoneInfo(CITY_CONFIG[fc.city_key]["timezone"])).date()
    ]


async def refresh(cities, now):
    """Batch ASOS by date. IEM rate limits parallel single-station requests."""
    days = defaultdict(list)
    for city in cities:
        day = now.astimezone(ZoneInfo(CITY_CONFIG[city]["timezone"])).date()
        if city in _last and _last[city].target_date != day:
            del _last[city]
        if city not in _last and now >= noon(city, day) and day >= date(2026, 10, 22):
            days[day].append(city)
    if not days:
        return
    profile = parameters()
    async with httpx.AsyncClient(timeout=20) as client:
        for day, missing in days.items():
            tomorrow = day + timedelta(days=1)
            params = obs_params(missing[0], day, tomorrow)
            params["station"] = [CITY_CONFIG[city]["station"][1:] for city in missing]
            try:
                response = await client.get(OBS, params=params)
                response.raise_for_status()
                readings = observations(response.text)
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                logging.warning("No ASOS data: %s", exc)
                continue

            async def fetch_city(city):
                try:
                    res = await client.get(FORECAST, params=forecast_params(city, day, tomorrow))
                    res.raise_for_status()
                    row = profile[CITY_CONFIG[city]["station"]]
                    fc = predict(
                        city, day, parse_grid(city, res.json()), readings, row["bias"], row["sigma"]
                    )
                    if fc:
                        publish_forecast(fc)
                    else:
                        logging.warning("Incomplete or stale weather at %s", city)
                except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as exc:
                    logging.warning("No forecast for %s: %s", city, exc)

            await asyncio.gather(*(fetch_city(c) for c in missing))

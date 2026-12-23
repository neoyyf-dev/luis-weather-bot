"""Exercise the optional forward-only scanner without external requests."""

import hashlib
import json
import unittest
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from os import environ
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from backend.config import Settings
from backend.core import intraday_paper as paper
from backend.core import weather_signals
from backend.data import weather
from backend.data.weather_markets import WeatherMarket

UTC = timezone.utc
NOW = datetime(2026, 12, 25, 19, 1, tzinfo=UTC)


def parameters():
    rows = [
        dict(
            date=str(date(2026, 12, n)),
            settled=f"2026-12-{n + 1:02d}T15:00:00+00:00",
            error=0.5,
            rise=1.0,
            cooling=0.0,
        )
        for n in range(1, 13)
    ]
    return dict(
        terms=paper.TWC_SECONDARY_SHA256,
        start="2026-12-24",
        end="2027-02-21",
        fit_before="2026-12-23T00:00:00+00:00",
        beta=[0.75, 0, 0, 0, 0, 0],
        history={c: {str(h): rows for h in paper.HOURS} for c in paper.FOCUS},
    )


class TestFrozenProfile(unittest.TestCase):
    def test_shipped_profile(self):
        self.assertEqual(set(paper.load_profile()["history"]), set(paper.FOCUS))


class TestIntradayPaper(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(environ))
        for key in Settings.model_fields:
            environ.pop(key, None)
        cfg = Settings(_env_file=".env.example", WEATHER_STRATEGY="intraday")
        stack.enter_context(patch.object(paper, "settings", cfg))
        stack.enter_context(patch.object(weather_signals, "settings", cfg))
        stack.enter_context(patch.object(paper, "_snapshots", {}))
        stack.enter_context(patch.object(weather, "_last", {}))
        self.clock = stack.enter_context(patch.object(paper, "datetime"))
        self.clock.now.return_value = NOW
        self.forecast_calls = stack.enter_context(
            patch.object(httpx.AsyncClient, "get", side_effect=self.inputs)
        )
        self.markets = stack.enter_context(
            patch.object(paper, "fetch_kalshi_weather_markets", side_effect=self.quotes)
        )
        self.candles = stack.enter_context(
            patch.object(paper.KalshiClient, "get", side_effect=self.bars)
        )
        self.volume = 60
        location = Path(stack.enter_context(TemporaryDirectory())) / "profile.json"
        stack.enter_context(patch.object(paper, "PROFILE", location))
        data = parameters()
        location.write_text(json.dumps(data, indent=2), encoding="utf8")
        digest = hashlib.sha256(
            json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        stack.enter_context(patch.object(paper, "PROFILE_DIGEST", digest))

    def inputs(self, url, params):
        request = httpx.Request("GET", url)
        if url == weather.OBS:
            return httpx.Response(
                200,
                request=request,
                text=(
                    "station,valid,tmpc\nDEN,2026-12-25 18:30,21\nMIA,2026-12-25 18:30,20\n"
                    "DEN,2026-12-25 18:45,22\nMIA,2026-12-25 18:50,23\n"
                    "DEN,2026-12-25 20:30,24\nMIA,2026-12-25 20:30,25\n"
                ),
            )
        self.assertEqual(url, weather.FORECAST)
        times = [
            (datetime(2026, 12, 25) + timedelta(hours=i)).isoformat(timespec="minutes")
            for i in range(48)
        ]
        fields = {"temperature_2m_previous_day1_" + k: [70.0] * 48 for k in weather.MODELS}
        return httpx.Response(
            200,
            request=request,
            json=dict(
                latitude=params["latitude"],
                longitude=params["longitude"],
                utc_offset_seconds=0,
                hourly_units={k: "°F" for k in fields},
                hourly={"time": times, **fields},
            ),
        )

    def quotes(self, cities):
        return [
            WeatherMarket(
                city,
                city + "-71",
                "kalshi",
                "70-71°F",
                city,
                city,
                NOW.date(),
                70.5,
                "high",
                "between",
                0.40,
                0.62,
                volume=9999,
                low_f=70,
                high_f=71,
                station=weather.CITY_CONFIG[city]["station"],
                fee_rate=0.07,
                yes_size=20,
                no_size=20,
            )
            for city in cities
        ]

    def bars(self, path, params):
        self.assertEqual(path, "/markets/candlesticks")
        self.assertEqual(params["period_interval"], 60)
        t = params["end_ts"]
        return {
            "markets": [
                dict(
                    market_ticker=ticker,
                    candlesticks=[
                        {"end_period_ts": t - 3600, "volume_fp": "1000.00"},
                        {"end_period_ts": t, "volume_fp": str(self.volume)},
                        {"end_period_ts": t + 3600, "volume_fp": "1000.00"},
                    ],
                )
                for ticker in params["market_tickers"].split(",")
            ]
        }

    def test_defaults_do_not_weaken_noon(self):
        noon = Settings(_env_file=".env.example")
        self.assertEqual(
            (noon.WEATHER_STRATEGY, noon.WEATHER_MIN_EDGE_THRESHOLD, noon.WEATHER_MAX_ENTRY_PRICE),
            ("noon", 0.08, 0.70),
        )
        trial = paper.settings
        self.assertEqual(set(weather_signals.cities()), set(paper.FOCUS))
        self.assertEqual(trial.WEATHER_SCAN_INTERVAL_SECONDS, 60)
        self.assertEqual(
            (trial.WEATHER_MIN_EDGE_THRESHOLD, trial.WEATHER_MAX_ENTRY_PRICE), (0.03, 0.80)
        )
        self.assertNotEqual(noon.DATABASE_URL, trial.DATABASE_URL)
        strict = Settings(
            _env_file=None, WEATHER_STRATEGY="intraday", WEATHER_MIN_EDGE_THRESHOLD=0.12
        )
        self.assertEqual(strict.WEATHER_MIN_EDGE_THRESHOLD, 0.12)

    async def test_snapshot_per_city_hour_with_cutoff_and_live_depth(self):
        fetch = weather_signals.scan_for_weather_signals
        signals = await fetch()
        self.assertEqual({s.market.station for s in signals}, {"KDEN", "KMIA"})
        self.assertTrue(all(s.passes_threshold and s.direction == "yes" for s in signals))
        self.assertTrue(all(s.market.volume == 60 and s.market.yes_size == 20 for s in signals))
        self.assertAlmostEqual(weather._last["denver"].observed_high, 69.8)
        self.assertEqual(self.forecast_calls.await_count, 3)
        self.assertEqual(len(await fetch()), 2)
        self.assertEqual(self.forecast_calls.await_count, 3)
        self.assertEqual(self.markets.await_count, 2)
        self.clock.now.return_value = NOW + timedelta(hours=2)
        self.assertEqual(len(await fetch()), 2)
        self.assertEqual(self.forecast_calls.await_count, 6)
        self.assertAlmostEqual(weather._last["denver"].observed_high, 75.2)
        with (
            patch("backend.config.settings", paper.settings),
            patch.object(weather, "datetime") as dt,
        ):
            dt.now.return_value = NOW
            self.assertEqual(len(weather.latest_forecasts()), 2)
            dt.now.return_value = NOW + timedelta(days=1)
            self.assertEqual(weather.latest_forecasts(), [])

    async def test_wrong_time_or_profile_never_reaches_exchange(self):
        for t in [
            NOW - timedelta(days=2),
            NOW.replace(minute=5),
            NOW.replace(hour=15),
            datetime(2027, 2, 22, 19, tzinfo=UTC),
        ]:
            self.clock.now.return_value = t
            self.assertEqual(await weather_signals.scan_for_weather_signals(), [])
        self.clock.now.return_value = NOW
        bad = parameters()
        bad["beta"][0] = -0.12
        paper.PROFILE.write_text(json.dumps(bad), encoding="utf8")
        self.assertEqual(await weather_signals.scan_for_weather_signals(), [])
        self.forecast_calls.assert_not_awaited()
        self.markets.assert_not_awaited()

    async def test_requires_opt_in_and_fresh_observations(self):
        with patch.object(paper.settings, "WEATHER_STRATEGY", "noon"):
            self.assertEqual(await paper.scan_intraday(["denver"]), [])
        self.forecast_calls.assert_not_awaited()
        self.clock.now.return_value = NOW + timedelta(hours=4)
        self.assertEqual(await paper.scan_intraday(["denver"]), [])
        self.forecast_calls.assert_awaited_once()
        self.markets.assert_not_awaited()

    async def test_hourly_volume_is_not_cumulative_and_slow_quotes_expire(self):
        self.volume = 49.9
        self.assertEqual(await paper.scan_intraday(["denver"]), [])
        self.volume = 60
        self.clock.now.side_effect = [NOW, NOW.replace(minute=5)]
        self.assertEqual(await paper.scan_intraday(["denver"]), [])
        self.markets.assert_awaited_with(["denver"])

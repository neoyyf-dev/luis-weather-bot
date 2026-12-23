"""HTTP regressions with an isolated in-memory account and no external traffic."""

import unittest
from contextlib import ExitStack
from datetime import date, datetime, timezone
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.main import app
from backend.core import scheduler, weather_signals
from backend.data import kalshi_markets, weather
from backend.data.weather_markets import WeatherMarket
from backend.models import database


def fixture(city="nyc", station="KNYC"):
    day = date(2026, 12, 17)
    forecast = weather.Forecast(
        city,
        day,
        station,
        45,
        45,
        42,
        datetime(2026, 12, 17, 16, tzinfo=timezone.utc),
        45,
        3,
    )
    market = WeatherMarket(
        f"{city}-day",
        f"{city}-market",
        "kalshi",
        "49 or higher",
        city,
        weather.CITY_CONFIG[city]["name"],
        day,
        49,
        "high",
        "above",
        0.61,
        0.40,
        low_f=49,
        station=station,
        fee_rate=0.07,
        yes_size=50,
        no_size=50,
    )
    return forecast, weather_signals.evaluate(market, forecast, "no", 1)


class TestWeatherAPI(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
        stack.callback(engine.dispose)
        sessions = sessionmaker(bind=engine, autoflush=False)
        stack.enter_context(patch.object(database, "engine", engine))
        stack.enter_context(patch.object(database, "SessionLocal", sessions))
        stack.enter_context(patch.object(scheduler, "SessionLocal", sessions))
        stack.enter_context(patch.object(scheduler, "start_scheduler"))
        stack.enter_context(patch.object(scheduler, "_latest_signals", []))
        stack.enter_context(patch.object(scheduler, "event_log", []))
        self.request = stack.enter_context(
            patch.object(
                httpx.AsyncClient, "request", side_effect=AssertionError("unexpected HTTP request")
            )
        )
        self.client = stack.enter_context(TestClient(app))

    def test_no_btc_or_private_data_access(self):
        for route in ("/btc/price", "/btc/windows", "/signals", "/signals/actionable"):
            self.assertEqual(self.client.get("/api" + route).status_code, 410)
        self.assertEqual(self.client.post("/api/simulate-trade").status_code, 410)
        self.assertFalse(self.client.get("/api/kalshi/status").json()["account_access"])
        self.assertFalse(self.client.get("/api/polymarket/status").json()["available"])
        self.assertEqual(
            self.client.get("/api/weather/markets?platform=polymarket").status_code, 503
        )
        self.request.assert_not_awaited()

    def test_public_weather_and_empty_reset(self):
        _, signal = fixture()
        with patch.object(
            kalshi_markets, "fetch_kalshi_weather_markets", return_value=[signal.market]
        ):
            markets = self.client.get("/api/weather/markets").json()
            self.assertEqual(markets[0]["station"], "KNYC")
            self.assertEqual(markets[0]["platform"], "kalshi")
        self.assertEqual(self.client.get("/api/weather/signals").json(), [])
        self.assertEqual(self.client.post("/api/bot/reset").json()["trades_deleted"], 0)
        self.assertFalse(self.client.get("/api/stats").json()["is_running"])
        self.assertEqual(self.client.post("/api/settle-trades").json()["settled_count"], 0)
        self.request.assert_not_awaited()

    def test_dashboard_never_triggers_trades(self):
        fc, signal = fixture()
        with (
            patch.object(
                weather_signals, "scan_for_weather_signals", return_value=[signal]
            ) as scan,
            patch.object(weather, "latest_forecasts", return_value=[fc]),
        ):
            initial = self.client.get("/api/dashboard").json()
            self.assertFalse(initial["stats"]["is_running"])
            self.assertIsNone(initial["stats"]["win_rate"])
            self.assertEqual(initial["weather_forecasts"][0]["station"], "KNYC")
            scan.assert_not_awaited()
            self.client.post("/api/run-scan").raise_for_status()
            preview = self.client.get("/api/dashboard").json()
            self.assertEqual(preview["recent_trades"], [])
            candidate = preview["weather_signals"][0]
            self.assertEqual((candidate["low_f"], candidate["direction"]), (49, "no"))
            self.assertEqual(candidate["fee"], 0.17)
            self.assertTrue(self.client.post("/api/bot/start").json()["is_running"])
            self.client.post("/api/run-scan").raise_for_status()
            for _ in range(2):
                data = self.client.get("/api/dashboard").json()
                self.assertEqual(data["stats"]["total_trades"], 1)
                self.assertEqual(data["recent_trades"][0]["contracts"], 10)
                self.assertAlmostEqual(
                    data["stats"]["bankroll"] - data["stats"]["available_cash"], 4.27
                )
            self.assertEqual(scan.await_count, 2)
            self.assertFalse(self.client.post("/api/bot/stop").json()["is_running"])
            self.assertEqual(self.client.post("/api/bot/reset").status_code, 409)
            self.request.assert_not_awaited()

    def test_calibration_measures_yes_and_win_rate_uses_settled_only(self):
        _, order = fixture()
        _, pending = fixture("chicago", "KMDW")
        self.client.post("/api/bot/start").raise_for_status()
        with patch.object(
            weather_signals, "scan_for_weather_signals", return_value=[order, pending]
        ):
            self.client.post("/api/run-scan").raise_for_status()
        with database.SessionLocal.begin() as db:
            trade = db.query(database.Trade).filter_by(city_key="nyc").one()
            trade.settled, trade.result, trade.settlement_value = True, "win", 0
            trade.settlement_time = datetime(2026, 12, 18, 18)
            trade.pnl = 5.73
            state = db.get(database.BotState, 1)
            state.bankroll += 5.73
            state.total_pnl, state.winning_trades = 5.73, 1
        result = self.client.get("/api/dashboard").json()
        self.assertEqual(result["stats"]["win_rate"], 1)
        self.assertEqual(result["stats"]["settled_trades"], 1)
        self.assertEqual(result["stats"]["total_trades"], 2)
        self.assertAlmostEqual(result["calibration"]["avg_actual_edge"], 0.573)
        self.assertAlmostEqual(result["calibration"]["brier_score"], order.model_probability**2)
        self.assertEqual(self.client.get("/api/calibration").json()["buckets"][0]["actual_rate"], 0)
        self.assertEqual(result["equity_curve"][0]["timestamp"], "2026-12-18T18:00:00")

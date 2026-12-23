"""Economic and as-of behavior at the forecast and decision boundaries."""

import unittest
from dataclasses import replace
from datetime import date, timedelta

from pydantic import ValidationError

from backend.config import Settings
from backend.core.weather_signals import candidates, evaluate, purchase
from backend.data.weather import climate_start, noon, parameters, predict
from backend.data.weather_markets import WeatherMarket
from scripts.replay import simulate, summarize


class TestWeatherModel(unittest.TestCase):
    def setUp(self):
        self.d = date(2026, 10, 25)
        self.entry = noon("nyc", self.d)
        start = climate_start("nyc", self.d)
        self.grid = {start + timedelta(hours=i): 75.0 for i in range(24)}
        self.obs = {"KNYC": [(self.entry - timedelta(minutes=40), 75.0)]}
        self.fc = predict("nyc", self.d, self.grid, self.obs)
        self.market = WeatherMarket(
            "day",
            "interval",
            "kalshi",
            "74-75°F",
            "nyc",
            "New York",
            self.d,
            74.5,
            "high",
            "between",
            0.10,
            0.93,
            low_f=74,
            high_f=75,
            station="KNYC",
            fee_rate=0.07,
            yes_size=10,
            no_size=10,
        )

    def test_sampling_cutoff_and_dst(self):
        self.assertEqual(self.entry.hour, 16)
        self.assertEqual(climate_start("nyc", self.d).hour, 5)
        self.assertEqual(noon("nyc", date(2026, 12, 1)).hour, 17)
        self.obs["KNYC"].append((self.entry - timedelta(minutes=19), 108.0))
        self.obs["KNYC"].append((self.entry + timedelta(minutes=1), 109.0))
        self.assertEqual(self.fc, predict("nyc", self.d, self.grid, self.obs))
        for bad in ({"KLGA": self.obs["KNYC"]}, {"KNYC": [(self.entry - timedelta(hours=2), 77)]}):
            self.assertIsNone(predict("nyc", self.d, self.grid, bad))
        self.grid.pop(self.entry)
        self.assertIsNone(predict("nyc", self.d, self.grid, self.obs))

    def test_interval_is_not_an_exceedance(self):
        hotter = replace(self.fc, mean_high=82, std_high=1.3)
        self.assertLess(hotter.probability(74, 75), 1e-5)
        self.assertGreater(hotter.probability(76, None), 0.999)
        self.assertAlmostEqual(
            sum(self.fc.probability(a, b) for a, b in [(None, 73), (74, 75), (76, None)]), 1.0
        )
        self.assertFalse(evaluate(self.market, hotter, "yes", 1).actionable)

    def test_executable_side_and_cost_gate(self):
        self.assertEqual(purchase(0.50, 0.07, 10, 1), (0.51, 0.18, 5.28))
        s = evaluate(self.market, self.fc, "yes", 1)
        self.assertEqual((s.contracts, s.fee, s.suggested_size), (10, 0.07, 1.17))
        self.assertTrue(s.actionable)
        self.assertFalse(evaluate(self.market, self.fc, "yes", 8).actionable)
        m = replace(self.market, yes_price=0.64, no_price=0.42)
        no = evaluate(m, self.fc, "no", 1)
        self.assertEqual(no.entry_price, 0.43)
        self.assertAlmostEqual(no.edge, 1 - no.model_probability - 0.448)
        for change in [
            dict(closed=True),
            dict(station="KLGA"),
            dict(yes_size=0),
            dict(yes_price=0),
            dict(no_price=0.88),
            dict(fee_rate=0),
        ]:
            self.assertIsNone(evaluate(replace(self.market, **change), self.fc, "yes", 1))

    def test_one_bet_per_event_and_net_payout(self):
        alt = replace(self.market, market_id="tail", low_f=76, high_f=None)
        event = dict(
            fc=self.fc,
            city="nyc",
            date=str(self.d),
            station="KNYC",
            event="day",
            entry=self.entry,
            settled=self.entry + timedelta(days=1),
            winner="tail",
            quotes=[alt, self.market],
            actual=76,
        )
        rows = simulate([event], "both", 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ticker"], "tail")
        self.assertEqual(rows[0]["pnl"], 8.83)
        self.assertEqual(summarize(rows)["realized_dd"], 0.0)
        self.assertIsNone(summarize([])["roi"])
        self.assertEqual(candidates([self.market, alt], self.fc, 1)[0].market.market_id, "tail")

    def test_fixed_profile_and_simulation(self):
        self.assertEqual(set(parameters()), {"KNYC", "KMDW", "KMIA", "KLAX", "KDEN"})
        self.assertFalse(Settings(_env_file=".env.example").BTC_ENABLED)
        with self.assertRaises(ValidationError):
            Settings(BTC_ENABLED=True)
        with self.assertRaises(ValidationError):
            Settings(SIMULATION_MODE=False)

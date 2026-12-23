"""Causal filters and opportunity selection, without a data download."""

import unittest
from dataclasses import replace
from datetime import date, timedelta

from backend.core.intraday import (
    calibrated,
    decision,
    fit_beta,
    intraday_predict,
    rank,
)
from backend.data.weather import climate_start
from backend.data.weather_markets import WeatherMarket
from scripts.intraday_replay import RULE, cut, frozen_windows, quotes, simulate

DAY = date(2026, 11, 1)
ENTRY = decision("denver", DAY, 12)


class IntradayTests(unittest.TestCase):
    def setUp(self):
        start = climate_start("denver", DAY)
        self.grid = {start + timedelta(hours=h): 50 for h in range(24)}
        self.obs = [(ENTRY - timedelta(minutes=20), 51)]
        self.hist = [
            dict(
                date=str(DAY - timedelta(days=i)),
                settled=(cut(DAY) - timedelta(days=i, hours=-12)).isoformat(),
                rise=1,
                cooling=0,
                error=0.5,
            )
            for i in range(1, 13)
        ]
        self.market = WeatherMarket(
            "event",
            "ticker",
            "kalshi",
            "50 or higher",
            "denver",
            "Denver",
            DAY,
            50,
            "high",
            "above",
            0.51,
            0.51,
            50,
            low_f=50,
            station="KDEN",
            fee_rate=0.07,
            yes_size=10,
            no_size=10,
        )
        self.fc = self.predict()

    def predict(self):
        return intraday_predict("denver", DAY, 12, self.grid, {"KDEN": self.obs}, self.hist)

    def test_standard_day_and_civil_decision(self):
        summer = DAY - timedelta(days=1)
        for city, utc in (("denver", 7), ("miami", 5)):
            self.assertEqual(climate_start(city, summer).hour, utc)
            self.assertEqual(climate_start(city, DAY).hour, utc)
            self.assertEqual(decision(city, summer, 12).hour, utc + 11)
            self.assertEqual(decision(city, DAY, 12).hour, utc + 12)
            with self.assertRaises(ValueError):
                decision(city, DAY, 13)

    def test_future_report_and_late_settlement_cannot_shift_peak(self):
        self.obs.extend([(ENTRY - timedelta(minutes=19), 95), (ENTRY + timedelta(hours=1), 98)])
        self.hist.append(dict(self.hist[0], settled=cut(DAY).isoformat(), error=99))
        self.assertEqual(self.fc, self.predict())
        self.assertGreaterEqual(self.fc.adjusted, self.fc.observed_high)
        self.assertAlmostEqual(
            sum(
                self.fc.probability(*bounds)
                for bounds in [(None, 49), (50, 51), (52, 53), (54, None)]
            ),
            1,
        )
        self.obs = [(ENTRY - timedelta(minutes=101), 49)]
        self.assertIsNone(self.predict())
        self.obs = [(ENTRY - timedelta(minutes=100), 49)]
        self.assertIsNotNone(self.predict())
        self.grid.pop(max(self.grid))
        self.assertIsNone(self.predict())

    def test_fit_drops_unsettled_late_and_expired_labels(self):
        now = cut(DAY)
        row = dict(
            entry=now - timedelta(days=3),
            settled=now - timedelta(days=2),
            x=(1, 1, 1, 1, 1, 1),
            offset=0,
            y=1,
        )
        rows = [dict(row, event=i) for i in range(20)]
        blocked = [
            dict(row, event=30, y=0, settled=now),
            dict(row, event=31, y=0, entry=now - timedelta(days=57)),
            dict(row, event=32, y=0, settled=now + timedelta(hours=1)),
        ]
        self.assertEqual(fit_beta(rows, now), fit_beta(rows + blocked, now))
        with self.assertRaises(ValueError):
            fit_beta(rows[1:] + blocked, now)
        with self.assertRaises(ValueError):
            frozen_windows(None, {"fit_before": ENTRY.isoformat()}, {}, (DAY, DAY), {})

    def test_exact_bid_ask_and_liquidity_checks(self):
        stamp = int(ENTRY.timestamp())
        bar = dict(
            yes_ask={"close_dollars": "0.53"}, yes_bid={"close_dollars": "0.49"}, volume_fp="50.0"
        )
        tape = {"ticker": {stamp + 3600: bar}}
        self.assertFalse(quotes([self.market], tape, ENTRY))
        tape["ticker"][stamp] = bar
        (m,) = quotes([self.market], tape, ENTRY)
        self.assertEqual((m.yes_price, m.no_price), (0.53, 0.51))

        def signals(m):
            return rank([m], self.fc, 12, [-1, 0, 0, 0, 0, 0], 1, RULE)

        self.assertFalse(signals(replace(m, volume=49.99)))
        self.assertFalse(signals(replace(m, yes_price=0.54)))
        self.assertFalse(signals(replace(m, station="KMIA")))
        self.assertFalse(any(s.actionable for s in signals(replace(m, no_size=9))))
        best = signals(m)[0]
        self.assertEqual(best.direction, "no")
        self.assertTrue(best.actionable)
        self.assertAlmostEqual(best.edge, 1 - best.model_probability - 0.52 - best.fee / 10)
        self.assertEqual(
            calibrated(m, self.fc, 12, [99, 0, 0, 0, 0, 0]),
            calibrated(m, self.fc, 12, [0.75, 0, 0, 0, 0, 0]),
        )
        self.assertFalse(any(s.actionable for s in rank([m], self.fc, 12, [0] * 6, 1, RULE)))

    def test_first_qualified_signal_cannot_be_replaced_after_the_fact(self):
        def window(hour, sign):
            orders = rank([self.market], self.fc, hour, [sign, 0, 0, 0, 0, 0], 1, RULE)
            return dict(
                entry=decision("denver", DAY, hour),
                city="denver",
                station="KDEN",
                date=str(DAY),
                event="event",
                hour=hour,
                nprior=12,
                settled=ENTRY + timedelta(days=1),
                actual=55,
                winner="ticker",
                fc=self.fc,
                options={("main", 1): orders},
            )

        early, late = window(12, -0.4), window(14, 0.75)
        (result,) = simulate([late, early])
        self.assertEqual((result["hour"], result["side"], result["win"]), (12, "no", 0))
        self.assertEqual(simulate([late, window(12, 0)])[0]["hour"], 14)

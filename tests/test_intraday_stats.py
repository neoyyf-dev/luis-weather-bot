"""Offline accounting regressions for the two-city intraday study."""

import unittest
from datetime import date, datetime, time, timedelta, timezone

from scripts.intraday_stats import audit, blocks

START = date(2026, 10, 20)
DAY = timedelta(days=1)


def trade(offset, city="denver", win=True, side="yes"):
    day = START + offset * DAY
    entry = datetime.combine(day, time(18), timezone.utc)
    event = f"{city}-{day}"
    return dict(
        date=day.isoformat(),
        hour=12,
        event=event,
        city=city,
        entry=entry.isoformat(),
        settled=(entry + DAY).isoformat(),
        ticker=event + "-A",
        side=side,
        winner=event + ("-A" if (side == "yes") == win else "-B"),
        contracts=10,
        ask=0.50,
        slip_cents=1,
        entry_price=0.51,
        fee=0.18,
        cost=5.28,
        win=int(win),
        pnl=4.72 if win else -5.28,
    )


class IntradayStatsTests(unittest.TestCase):
    def test_simultaneous_settlements_and_cash_release(self):
        rows = [trade(0, win=False), trade(0, "miami", side="no"), trade(1, win=False)]
        s = audit(reversed(rows), START, START + DAY)
        self.assertEqual((s["n"], s["wins"], s["net"], s["gross"]), (3, 1, -5.84, -5))
        self.assertEqual((s["fees"], s["slippage"], s["cost"]), (0.54, 0.30, 15.84))
        self.assertEqual(
            (s["realized_dd"], s["max_open_cost"], s["last_equity"]), (5.84, 10.56, 9994.16)
        )
        self.assertEqual(s["best_removed_net"], -10.56)
        self.assertEqual(s, audit(rows, START, START + DAY))

    def test_calendar_intervals_and_inactive_weeks(self):
        rows = [trade(0), trade(14, win=False), trade(15, win=False)]
        end = START + 15 * DAY
        parts = blocks(rows, START, end)
        self.assertEqual([w["days"] for w in parts], [7, 7, 2])
        self.assertEqual([w["net"] for w in parts], [4.72, 0, -10.56])
        self.assertIsNone(parts[1]["roi"])
        self.assertEqual(parts[-1]["end_date"], end.isoformat())
        s = audit(rows, START, end)
        self.assertEqual(
            [s[k + "_weeks"] for k in ["positive", "negative", "flat", "active"]], [1, 1, 1, 2]
        )
        self.assertEqual(s["worst_loss_streak"], 2)

    def test_empty_period_reports_no_estimates(self):
        s = audit([], START, START + 27 * DAY)
        self.assertEqual((s["n"], s["net"], s["last_equity"]), (0, 0, 10000))
        for col in (
            "win_rate",
            "roi",
            "roi95",
            "best_removed_net",
            "realized_dd",
            "worst_loss_streak",
            "max_open_cost",
        ):
            self.assertIsNone(s[col])

    def test_bootstrap_groups_cities_and_uses_minimum_sample(self):
        pairs = [
            trade(j, city, win=city == "denver") for j in range(5) for city in ("miami", "denver")
        ]
        end = START + 27 * DAY
        self.assertIsNone(audit(pairs[:9], START, end)["roi95"])
        self.assertIsNone(audit(pairs, START, end - DAY)["roi95"])
        # Both cities have the same exposure and opposite outcomes on each active day.
        expected = -56 / 1056
        self.assertEqual(audit(pairs, START, end)["roi95"], [expected, expected])

    def test_rejects_duplicate_and_corrupt_ledger(self):
        row = trade(0)
        with self.assertRaises(ValueError):
            audit([row, row | {"event": "other"}], START, START)
        for corruption in [
            dict(fee=0.17),
            dict(pnl=5),
            dict(cost=5.27),
            dict(entry_price=0.49),
            dict(side="no"),
            dict(settled=row["entry"]),
            dict(win=0),
        ]:
            with self.subTest(corruption=corruption), self.assertRaises(ValueError):
                audit([row | corruption], START, START)

    def test_reservations_include_utc_loss_and_open_order_count(self):
        with self.assertRaises(ValueError):
            audit([trade(0, str(j)) for j in range(21)], START, START)
        # 20 previous orders lose $162.40 just as today's new orders arrive.
        # The seventeenth new order crosses the remaining $137.60 risk budget.
        rows = [
            trade(i, str(j), win=False)
            | dict(ask=0.79, entry_price=0.80, cost=8.12, fee=0.12, pnl=-8.12)
            for i in (0, 1)
            for j in range(20)
        ]
        self.assertEqual(audit(rows[:36], START, START + DAY)["max_open_cost"], 162.4)
        with self.assertRaises(ValueError):
            audit(rows[:37], START, START + DAY)

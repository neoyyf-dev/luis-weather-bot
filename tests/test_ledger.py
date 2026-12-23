"""Offline public ledger regressions. No real accounts, orders, or remote I/O."""

import asyncio
import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.config import settings
from backend.core.scheduler import book_weather_trades
from backend.core.settlement import calculate_pnl, settle_pending_trades
from backend.models.database import Base, BotState, Signal, Trade


def quote(city="nyc", direction="no", platform="polymarket", slug="nyc-day", ticker="12"):
    market = SimpleNamespace(
        market_id=ticker,
        slug=slug,
        city_key=city,
        target_date=date(2026, 12, 17),
        station="KNYC" if platform == "kalshi" else "KLGA",
        platform=platform,
        yes_price=0.61 if direction == "no" else 0.40,
        no_price=0.40 if direction == "no" else 0.61,
    )
    # Ten shares at 40c plus 1c slippage, then a taker charge on the fill.
    fee = 0.17 if platform == "kalshi" else 0.02419
    return SimpleNamespace(
        market=market,
        direction=direction,
        timestamp=datetime(2026, 12, 17, 12),
        contracts=10,
        fee=fee,
        suggested_size=round(4.1 + fee, 5),
        entry_price=0.41,
        model_probability=0.2 if direction == "no" else 0.8,
        market_probability=market.yes_price,
        edge=0.39 - fee / 10,
        passes_threshold=True,
        reasoning="",
        sources=[],
        confidence=0.8,
        kelly_fraction=0,
    )


class PaperLedger(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE trades (size FLOAT)"))
            conn.execute(text("INSERT INTO trades VALUES (100)"))
        Base.metadata.create_all(engine)
        self.db = Session(engine, autoflush=False)
        self.addCleanup(self.db.close)
        self.db.add(BotState(id=1, bankroll=100, is_running=True))
        self.db.commit()

    def trade(self, *signals):
        rows = book_weather_trades(self.db, signals)
        self.db.commit()
        return rows

    def test_units_and_both_sides(self):
        for side, outcome, expected in (
            ("yes", 1, 5.87581),
            ("yes", 0, -4.12419),
            ("no", 0, 5.87581),
            ("no", 1, -4.12419),
        ):
            with self.subTest(side=side, outcome=outcome):
                trade = Trade(direction=side, contracts=10, size=4.12419)
                self.assertEqual(calculate_pnl(trade, outcome), expected)

    def test_one_city_day_and_legacy_isolation(self):
        first = quote()
        alternate = quote(slug="KXHIGHNY-26DEC17", platform="kalshi", ticker="KXHIGHNY-26DEC17-T48")
        self.assertEqual(len(self.trade(first, quote(ticker="13"), alternate)), 1)
        self.assertFalse(self.trade(first))
        self.assertEqual(self.db.execute(text("SELECT size FROM trades")).scalar(), 100)

    def test_unsettled_cost_reserved_before_next_trade(self):
        for limit in ("WEATHER_MAX_ALLOCATION", "DAILY_LOSS_LIMIT"):
            with self.subTest(limit=limit), patch.object(settings, limit, 8.24):
                # Two orders cost $8.24838, slightly over the limit even though gross cost fits.
                self.trade(quote(), quote("miami", slug="mia-day", ticker="13"))
                self.assertEqual(self.db.query(Trade).count(), 1)
        self.db.get(BotState, 1).bankroll = 8
        self.db.commit()
        self.assertFalse(self.trade(quote("denver", slug="den-day", ticker="14")))

    def test_guardrails_reject_bad_stakes_and_paused_entries(self):
        malformed = quote()
        malformed.suggested_size = 10
        self.assertFalse(self.trade(malformed))
        self.db.get(BotState, 1).is_running = False
        self.db.commit()
        self.assertFalse(self.trade(quote()))

    async def test_exact_market_reversed_labels_and_atomic_settlement(self):
        (trade,) = self.trade(quote())
        self.assertEqual((trade.ask_price, trade.entry_price, trade.contracts), (0.40, 0.41, 10))
        data = dict(
            id="12",
            closed=True,
            umaResolutionStatus="resolved",
            outcomes='["No","Yes"]',
            outcomePrices='["1","0"]',
        )
        for correction in (
            dict(id="11"),
            dict(umaResolutionStatus="proposed"),
            dict(closed=False),
            dict(outcomePrices=[0.999, 0.001]),
            dict(events=[{"slug": "other-day"}]),
        ):
            with patch.object(httpx.AsyncClient, "get", return_value=response(data | correction)):
                self.assertFalse(await settle_pending_trades(self.db))
        with patch.object(httpx.AsyncClient, "get", return_value=response(data)) as get:
            (settled,) = await settle_pending_trades(self.db)
            get.assert_awaited_once_with("https://gamma-api.polymarket.com/markets/12")
            self.assertEqual(settled.pnl, 5.87581)
            self.assertEqual(self.db.get(Signal, settled.signal_id).actual_outcome, "no")
            self.assertTrue(self.db.get(Signal, settled.signal_id).outcome_correct)
            self.assertFalse(await settle_pending_trades(self.db))
        self.assertEqual(self.db.get(BotState, 1).bankroll, 105.87581)
        self.assertFalse(self.trade(quote(ticker="13")))

    async def test_kalshi_is_not_sent_to_polymarket_or_booked_on_determination(self):
        ticker = "KXHIGHNY-26DEC17-T48"
        order = quote(platform="kalshi", slug="KXHIGHNY-26DEC17", ticker=ticker)
        (trade,) = self.trade(order)
        self.assertEqual((trade.platform, trade.fee, trade.size), ("kalshi", 0.17, 4.27))
        body = {"market": {"status": "determined", "result": "no", "ticker": ticker}}
        with patch.object(httpx.AsyncClient, "get", return_value=response(body)) as get:
            self.assertFalse(await settle_pending_trades(self.db))
            self.assertEqual(
                get.await_args.args[0],
                "https://external-api.kalshi.com/trade-api/v2/markets/" + ticker,
            )

    async def test_racing_callbacks_and_daily_stop(self):
        self.trade(quote(direction="yes"))
        data = dict(
            id="12",
            closed=True,
            umaResolutionStatus="resolved",
            outcomes=["Yes", "No"],
            outcomePrices=["0", "1"],
        )
        # The scheduled poll and a manual poll both see the same pending order.
        with patch.object(httpx.AsyncClient, "get", return_value=response(data)):
            with Session(self.db.get_bind()) as other:
                groups = await asyncio.gather(
                    settle_pending_trades(self.db), settle_pending_trades(other)
                )
        self.assertEqual(sum(map(len, groups)), 1)
        self.assertEqual(self.db.get(BotState, 1).bankroll, 95.87581)
        with patch.object(settings, "DAILY_LOSS_LIMIT", 8):
            self.assertFalse(self.trade(quote("miami", slug="mia-day", ticker="13")))


def response(data):
    return httpx.Response(200, request=httpx.Request("GET", "https://fixture.invalid"), json=data)

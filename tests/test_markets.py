"""Exchange adapters exercised with local HTTP fixtures. No remote orders."""

import hashlib
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

import httpx

from backend.data import kalshi_markets as k
from backend.data import weather_markets as w

NOW = datetime(2026, 9, 2, 14, tzinfo=timezone.utc)
EVENT = "highest-temperature-in-nyc-on-september-2-2026"


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


def response(data):
    return httpx.Response(200, request=httpx.Request("GET", "https://fixture.invalid"), json=data)


def poly_contract(bounds="between 74-75°F"):
    return dict(
        id="987",
        question=f"Will the highest temperature in New York City be {bounds} on September 2?",
        slug=EVENT + "-74-75f",
        conditionId="0x123",
        closed=False,
        active=True,
        acceptingOrders=True,
        enableOrderBook=True,
        endDate="2026-09-03T05:00:00Z",
        outcomes='["No","Yes"]',
        clobTokenIds='["99","101"]',
        outcomePrices='["0.1","0.9"]',
        feesEnabled=True,
        feeSchedule={"rate": 0.01, "exponent": 1},
        description="Highest temperature routine METAR (KLGA)",
        resolutionSource="https://aviationweather.gov/api/data/metar?ids=KLGA&format=raw",
    )


def books():
    return [
        dict(
            asset_id=token,
            market="0x123",
            timestamp=str(int(NOW.timestamp() * 1000)),
            asks=[dict(price="0.99", size="6"), dict(price=value, size="12")],
            min_order_size="5",
        )
        for token, value in [("99", "0.61"), ("101", "0.42")]
    ]


class PolymarketContracts(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, contract, prices=None):
        event = dict(slug=EVENT, closed=False, markets=[contract, contract])
        with (
            patch.object(w, "datetime", Clock),
            patch.object(httpx.AsyncClient, "get", return_value=response([event])),
            patch.object(
                httpx.AsyncClient,
                "post",
                return_value=response(books() if prices is None else prices),
            ),
        ):
            return await w.fetch_polymarket_weather_markets(["nyc"])

    async def test_correct_interval_and_labeled_books_not_probability_display(self):
        (market,) = await self.fetch(poly_contract())
        self.assertEqual((market.low_f, market.high_f), (74, 75))
        self.assertEqual((market.yes_price, market.no_price, market.min_size), (0.42, 0.61, 5))
        self.assertEqual((market.market_id, market.slug, market.station), ("987", EVENT, "KLGA"))
        self.assertEqual((market.target_date, market.fee_rate), (date(2026, 9, 2), 0.01))

    async def test_below_is_still_high_temperature_and_tails_are_inclusive(self):
        for text, suffix, lo, hi in [
            ("69°F or below", "69forbelow", None, 69),
            ("88°F or higher", "88forhigher", 88, None),
            ("-2--1°F", "-2--1f", -2, -1),
            ("0°F", "0f", 0, 0),
            ("between 42°F and 43°F", "42f-43f", 42, 43),
        ]:
            (market,) = await self.fetch(poly_contract(text) | dict(slug=EVENT + "-" + suffix))
            self.assertEqual((market.metric, market.low_f, market.high_f), ("high", lo, hi))

    async def test_reject_bad_identity_date_or_missing_execution_evidence(self):
        m = poly_contract()
        for update in [
            dict(description="Highest temperature routine METAR (KNYC)"),
            dict(question=m["question"].replace("September 2", "September 3")),
            dict(question=m["question"].replace("highest", "lowest")),
            dict(question=m["question"].replace("°F", "°C")),
            dict(feeSchedule={}),
            dict(acceptingOrders=False),
            dict(clobTokenIds='["99","99"]'),
            dict(slug=EVENT + "-76-77f"),
        ]:
            self.assertFalse(await self.fetch(m | update))
        for update in [dict(timestamp=1), dict(market="unrelated"), dict(asks=[])]:
            rows = books()
            rows[0].update(update)
            self.assertFalse(await self.fetch(m, rows))


def ladder():
    fixture = []
    for a, b, suffix, kind, wording in [
        (None, 41, "T41", "less", "less than 41"),
        (41, 42, "B41.5", "between", "between 41-42"),
        (43, 44, "B43.5", "between", "between 43-44"),
        (45, 46, "B45.5", "between", "between 45-46"),
        (47, 48, "B47.5", "between", "between 47-48"),
        (48, None, "T48", "greater", "greater than 48"),
    ]:
        fixture.append(
            dict(
                event_ticker="KXHIGHNY-26DEC17",
                ticker="KXHIGHNY-26DEC17-" + suffix,
                market_type="binary",
                price_level_structure="linear_cent",
                notional_value_dollars="1.0000",
                strike_type=kind,
                floor_strike=a,
                cap_strike=b,
                status="active",
                open_time="2026-12-16T15:00:00Z",
                close_time="2026-12-18T04:59:00Z",
                rules_primary="If the maximum temperature recorded at New York City (CLINYC) for Dec 17, 2026, "
                f"is {wording}° fahrenheit according to The Weather Company, then the market resolves to Yes.",
                rules_secondary="fixture",
                yes_ask_dollars="0.1600",
                no_ask_dollars=".8600",
                yes_bid_dollars=".1400",
                no_bid_dollars=".8400",
                yes_ask_size_fp="20.0",
                yes_bid_size_fp="22.5",
            )
        )
    return fixture


@patch.object(k, "TWC_SECONDARY_SHA256", hashlib.sha256(b"fixture").hexdigest())
class KalshiContracts(unittest.IsolatedAsyncioTestCase):
    def test_all_six_buckets_including_both_tail_directions(self):
        markets = k.parse_kalshi_event(ladder()[::-1], "nyc")
        self.assertEqual(
            [(m.low_f, m.high_f) for m in markets],
            [(None, 40), (41, 42), (43, 44), (45, 46), (47, 48), (49, None)],
        )
        self.assertEqual(
            (markets[1].yes_price, markets[1].no_price, markets[1].no_size), (0.16, 0.86, 22.5)
        )
        self.assertEqual((markets[1].station, markets[1].slug), ("KNYC", "KXHIGHNY-26DEC17"))

    def test_incomplete_ladder_wrong_station_or_rule_drift_blocks_event(self):
        parts = ladder()
        self.assertFalse(k.parse_kalshi_event(parts[:-1], "nyc"))
        self.assertFalse(k.parse_kalshi_event(parts[1:] + [parts[1]], "nyc"))
        self.assertFalse(k.parse_kalshi_event(parts, "chicago"))
        for update in [
            dict(rules_secondary="changed"),
            dict(cap_strike=40.5),
            dict(ticker="incorrect"),
            dict(rules_primary="changed"),
        ]:
            self.assertFalse(k.parse_kalshi_event([parts[0] | update] + parts[1:], "nyc"))

    def test_settled_without_book_is_not_a_fifty_cent_quote(self):
        record = ladder()[1]
        for update in [
            dict(yes_ask_dollars=None),
            dict(no_ask_dollars=".8100"),
            dict(yes_bid_size_fp="0"),
        ]:
            market = k.parse_kalshi_market(
                record | update | dict(status="finalized", last_price=50), "nyc"
            )
            self.assertEqual((market.yes_price, market.no_price, market.closed), (0, 0, True))

    async def test_open_verified_event_needs_no_private_credentials(self):
        class December(Clock):
            @classmethod
            def now(cls, tz=None):
                return NOW.replace(month=12, day=17).astimezone(tz)

        spec = dict(ticker="KXHIGHNY", fee_type="quadratic", fee_multiplier=1)
        pages = [response({"series": spec}), response({"markets": ladder()})]
        with (
            patch.object(k, "datetime", December),
            patch.object(httpx.AsyncClient, "get", side_effect=pages) as get,
        ):
            self.assertEqual(len(await k.fetch_kalshi_weather_markets(["nyc"])), 6)
            for request in get.await_args_list:
                self.assertEqual(request.kwargs["headers"], {})

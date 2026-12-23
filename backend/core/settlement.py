"""Verify official terminal binary outcomes and atomically post paper cash flows."""

import asyncio
import json
import logging
from decimal import Decimal

import httpx
from sqlalchemy.orm import Session

from backend.models.database import Signal, Trade, lock_account, utc_now

logger = logging.getLogger("trading_bot")


def calculate_pnl(trade: Trade, settlement_value: float) -> float:
    """YES is the reference outcome. Size is the full cost, not a contract count."""
    if settlement_value not in (0, 1) or trade.direction not in ("yes", "no"):
        raise ValueError("Only confirmed binary weather payouts may be posted")
    won = (trade.direction == "yes") == (settlement_value == 1)
    return float(Decimal(trade.contracts if won else 0) - Decimal(str(trade.size)))


async def _polymarket_outcome(trade: Trade) -> float | None:
    # An event normally contains many markets. Never settle via markets[0].
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(
            f"https://gamma-api.polymarket.com/markets/{trade.market_ticker}"
        )
        response.raise_for_status()
        data = response.json()

    if (
        str(data.get("id")) != trade.market_ticker
        or data.get("closed") is not True
        or data.get("umaResolutionStatus") != "resolved"
    ):
        return None
    events = data.get("events")
    if events and not any(event.get("slug") == trade.event_slug for event in events):
        return None
    labels, prices = data["outcomes"], data["outcomePrices"]
    if isinstance(labels, str):
        labels = json.loads(labels)
    if isinstance(prices, str):
        prices = json.loads(prices)
    if not (
        isinstance(labels, list) and isinstance(prices, list) and len(labels) == len(prices) == 2
    ):
        return None
    payoffs = {label.lower(): Decimal(str(price)) for label, price in zip(labels, prices)}
    if set(payoffs) != {"yes", "no"} or set(payoffs.values()) != {0, 1}:
        return None
    return float(payoffs["yes"])


async def _kalshi_outcome(trade: Trade) -> float | None:
    from backend.data.kalshi_client import KalshiClient
    from backend.data.kalshi_markets import parse_kalshi_market

    data = await KalshiClient().get_market(trade.market_ticker)
    m = data.get("market", data)
    if m.get("status") != "finalized" or m.get("result") not in ("yes", "no"):
        return None
    parsed = parse_kalshi_market(m, trade.city_key)
    if (
        not parsed
        or parsed.market_id != trade.market_ticker
        or parsed.slug != trade.event_slug
        or parsed.station != trade.station
        or parsed.target_date != trade.target_date
    ):
        return None
    value = 1 if m["result"] == "yes" else 0
    if Decimal(str(m.get("settlement_value_dollars", value))) != value:
        return None
    return float(value)


async def check_weather_settlement(trade: Trade) -> tuple[bool, float | None, float | None]:
    """Unknown, disputed, missing or inconsistent settlements stay reserved."""
    try:
        if trade.platform == "kalshi":
            result = await _kalshi_outcome(trade)
        elif trade.platform == "polymarket":
            result = await _polymarket_outcome(trade)
        else:
            result = None
        if result is not None:
            return True, result, calculate_pnl(trade, result)
    except (
        httpx.HTTPError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        ArithmeticError,
    ) as exc:
        logger.warning("Unconfirmed settlement for %s: %s", trade.market_ticker, exc)
    return False, None, None


async def settle_pending_trades(db: Session) -> list[Trade]:
    """Keep I/O outside the writer transaction, then reconcile exactly once."""
    with Session(bind=db.get_bind()) as reader:
        pending = reader.query(Trade).filter_by(settled=False).all()
    if not pending:
        return []
    responses = await asyncio.gather(*(check_weather_settlement(t) for t in pending))
    confirmed = [(t, value) for t, (done, value, _) in zip(pending, responses) if done]
    if not confirmed:
        return []

    settled = []
    try:
        state = lock_account(db)
        now = utc_now()
        for snapshot, value in confirmed:
            # Concurrent manual/scheduled checks or an account reset can race
            # a response. Re-check identity and state under the account lock.
            trade = (
                db.query(Trade)
                .populate_existing()
                .filter_by(
                    id=snapshot.id,
                    timestamp=snapshot.timestamp,
                    platform=snapshot.platform,
                    market_ticker=snapshot.market_ticker,
                    settled=False,
                )
                .one_or_none()
            )
            if trade is None:
                continue
            signal = db.get(Signal, trade.signal_id)
            outcome = "yes" if value == 1 else "no"
            trade.settlement_time = now
            trade.settled = True
            trade.settlement_value = value
            trade.pnl = calculate_pnl(trade, value)
            trade.result = "win" if trade.direction == outcome else "loss"
            signal.actual_outcome = outcome
            signal.outcome_correct = signal.direction == outcome
            signal.settlement_value = value
            signal.settled_at = now
            state.winning_trades += int(trade.result == "win")
            state.total_pnl = round(state.total_pnl + trade.pnl, 8)
            state.bankroll = round(state.bankroll + trade.pnl, 8)
            settled.append(trade)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return settled

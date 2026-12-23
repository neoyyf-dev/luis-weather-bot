"""Weather-only paper execution. No exchange order transport."""

import asyncio
import logging
from datetime import datetime, timezone
from math import isclose, isfinite

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from backend.config import settings
from backend.models.database import SessionLocal, Signal, Trade, lock_account, utc_now

logger = logging.getLogger("trading_bot")
scheduler: AsyncIOScheduler | None = None
event_log: list[dict] = []
_latest_signals = []
_scan_lock = asyncio.Lock()


def log_event(event_type: str, message: str, data: dict | None = None):
    event_log.append(
        {
            "timestamp": utc_now().isoformat(),
            "type": event_type,
            "message": message,
            "data": data or {},
        }
    )
    del event_log[:-200]
    level = {"warning": logging.WARNING, "error": logging.ERROR}.get(event_type, logging.INFO)
    logger.log(level, "%s", message)


def get_recent_events(limit: int = 50) -> list[dict]:
    return event_log[-limit:] if limit > 0 else []


def get_latest_signals() -> list:
    return list(_latest_signals)


def _valid_fill(s, ask) -> bool:
    """Reject bad units, missing quotes and gross-only or misdirected edges."""
    if not all(
        isinstance(n, (int, float)) and isfinite(n)
        for n in (ask, s.fee, s.entry_price, s.suggested_size, s.model_probability, s.edge)
    ):
        return False
    if not (
        s.direction in ("yes", "no")
        and s.market.platform in ("polymarket", "kalshi")
        and s.market.market_id
        and s.market.slug
        and s.market.city_key
        and s.market.target_date
        and s.market.station
        and type(s.contracts) is int
        and s.contracts > 0
        and 0 < ask <= s.entry_price < 1
        and s.entry_price <= settings.WEATHER_MAX_ENTRY_PRICE
        and 0 <= s.model_probability <= 1
        and s.fee >= 0
        and 0 < s.suggested_size <= settings.WEATHER_MAX_TRADE_SIZE
    ):
        return False
    cost = s.contracts * s.entry_price + s.fee
    p = s.model_probability if s.direction == "yes" else 1 - s.model_probability
    return (
        isclose(cost, s.suggested_size, abs_tol=1e-7)
        and p - cost / s.contracts >= settings.WEATHER_MIN_EDGE_THRESHOLD - 1e-10
    )


def book_weather_trades(db: Session, signals: list) -> list[Trade]:
    """Reserve each fill before considering the next. Caller owns the transaction."""
    state = lock_account(db)
    state.last_run = now = utc_now()
    if not (state.is_running and settings.WEATHER_ENABLED and settings.SIMULATION_MODE):
        return []

    pending, reserved = (
        db.query(func.count(Trade.id), func.coalesce(func.sum(Trade.size), 0))
        .filter(Trade.settled.is_(False))
        .one()
    )
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    realized = (
        db.query(func.coalesce(func.sum(Trade.pnl), 0))
        .filter(Trade.settled.is_(True), Trade.settlement_time >= today)
        .scalar()
    )
    # Equity includes realized P&L only. All outstanding stakes can be lost.
    limit = min(
        state.bankroll, settings.WEATHER_MAX_ALLOCATION, settings.DAILY_LOSS_LIMIT + realized
    )
    fills = []
    for s in sorted(signals, key=lambda signal: signal.edge, reverse=True):
        if pending >= settings.MAX_TOTAL_PENDING_TRADES or reserved >= limit:
            break
        m = s.market
        ask = m.yes_price if s.direction == "yes" else m.no_price
        if not s.passes_threshold or not _valid_fill(s, ask):
            continue
        if reserved + s.suggested_size > limit + 1e-9:
            continue
        # No re-entry after settlement, including alternate bins or a second venue.
        if (
            db.query(Trade.id)
            .filter(
                or_(
                    (Trade.platform == m.platform) & (Trade.event_slug == m.slug),
                    (Trade.city_key == m.city_key) & (Trade.target_date == m.target_date),
                )
            )
            .first()
        ):
            continue
        linked = Signal(
            market_ticker=m.market_id,
            platform=m.platform,
            timestamp=s.timestamp,
            direction=s.direction,
            model_probability=s.model_probability,
            market_price=s.market_probability,
            edge=s.edge,
            confidence=s.confidence,
            kelly_fraction=s.kelly_fraction,
            suggested_size=s.suggested_size,
            reasoning=s.reasoning,
            sources=s.sources,
            executed=True,
        )
        db.add(linked)
        db.flush()
        trade = Trade(
            signal_id=linked.id,
            market_ticker=m.market_id,
            platform=m.platform,
            event_slug=m.slug,
            city_key=m.city_key,
            station=m.station,
            target_date=m.target_date,
            direction=s.direction,
            ask_price=ask,
            entry_price=s.entry_price,
            size=s.suggested_size,
            fee=s.fee,
            contracts=s.contracts,
            model_probability=s.model_probability,
            market_price_at_entry=s.market_probability,
            edge_at_entry=s.edge,
        )
        db.add(trade)
        db.flush()
        state.total_trades += 1
        pending += 1
        reserved += trade.size
        fills.append(trade)
    return fills


async def weather_scan_and_trade_job() -> list:
    from backend.core.weather_signals import scan_for_weather_signals

    if not settings.WEATHER_ENABLED:
        return []
    async with _scan_lock:
        _latest_signals.clear()
        signals = await scan_for_weather_signals()
        _latest_signals.extend(signals)
        with SessionLocal.begin() as db:
            trades = book_weather_trades(db, signals)
            messages = [
                f"Paper {t.platform} {t.market_ticker} {t.direction.upper()} "
                f"x{t.contracts} @ {t.entry_price:.4f}, all-in ${t.size:.5f}"
                for t in trades
            ]
        for message in messages:
            log_event("trade", message)
        log_event("info", f"Weather: {len(signals)} signals, {len(messages)} paper trades")
        return signals


async def settlement_job():
    from backend.core.settlement import settle_pending_trades

    with SessionLocal() as db:
        settled = await settle_pending_trades(db)
        if settled:
            log_event(
                "success",
                f"Settled {len(settled)} weather trades: net ${sum(t.pnl for t in settled):+.5f}",
            )


def start_scheduler():
    global scheduler
    if is_scheduler_running():
        return
    scheduler = AsyncIOScheduler()
    # Keep settling existing weather trades even if new entries are paused.
    scheduler.add_job(
        settlement_job,
        "interval",
        seconds=settings.WEATHER_SETTLEMENT_INTERVAL_SECONDS,
        id="weather_settlement",
        max_instances=1,
        coalesce=True,
    )
    if settings.WEATHER_ENABLED:
        scheduler.add_job(
            weather_scan_and_trade_job,
            "interval",
            seconds=settings.WEATHER_SCAN_INTERVAL_SECONDS,
            id="weather_scan",
            next_run_time=datetime.now(timezone.utc),
            max_instances=1,
            coalesce=True,
        )
    scheduler.start()
    log_event("success", "Weather paper scheduler started")


def is_scheduler_running() -> bool:
    return bool(scheduler and scheduler.running)


def stop_scheduler():
    global scheduler
    if is_scheduler_running():
        scheduler.shutdown(wait=False)
    scheduler = None


async def run_manual_scan() -> list:
    return await weather_scan_and_trade_job()


async def run_manual_settlement():
    await settlement_job()

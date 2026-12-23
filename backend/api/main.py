"""Read-only weather dashboard and paper-ledger controls."""

import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import date, datetime
from statistics import mean
from typing import Literal

from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.config import settings
from backend.core import scheduler
from backend.core.settlement import settle_pending_trades
from backend.core.weather_signals import cities
from backend.data import kalshi_markets, weather
from backend.models import database
from backend.models.database import BotState, Trade, get_db, lock_account, utc_now


@asynccontextmanager
async def lifespan(_app):
    database.init_db()
    with database.SessionLocal.begin() as db:
        state = db.get(BotState, 1)
        if state is None:
            db.add(BotState(id=1, bankroll=settings.INITIAL_BANKROLL, is_running=False))
        elif not (settings.WEATHER_ENABLED and settings.KALSHI_ENABLED):
            state.is_running = False
    scheduler.start_scheduler()
    try:
        yield
    finally:
        scheduler.stop_scheduler()


app = FastAPI(title="Weather paper trading", version="4.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[os.environ["FRONTEND_URL"].rstrip("/")] if os.getenv("FRONTEND_URL") else [],
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


class TradeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    market_ticker: str
    platform: str
    event_slug: str
    city_key: str
    station: str
    target_date: date
    direction: str
    ask_price: float
    entry_price: float
    contracts: int
    fee: float
    size: float
    timestamp: datetime
    settled: bool
    settlement_time: datetime | None
    result: str
    pnl: float | None


@app.get("/")
def root():
    return {
        "status": "ok",
        "simulation_mode": True,
        "btc_enabled": False,
        "platform": "kalshi",
        "message": "Weather-only paper trading",
    }


@app.get("/api/health")
def health():
    return {"status": "healthy"}


@app.get("/api/btc/price")
@app.get("/api/btc/windows")
@app.get("/api/signals")
@app.get("/api/signals/actionable")
@app.post("/api/simulate-trade")
def disabled():
    raise HTTPException(410, "BTC strategy disabled. Use /api/weather/signals.")


@app.get("/api/kalshi/status")
def kalshi_status():
    return {
        "enabled": settings.KALSHI_ENABLED,
        "mode": "public_market_data",
        "account_access": False,
        "simulation_mode": True,
    }


@app.get("/api/polymarket/status")
def polymarket_status():
    return {
        "enabled": False,
        "available": False,
        "reason": "No validated station model for this venue",
    }


def _account(db: Session) -> BotState:
    state = db.get(BotState, 1)
    if state is None:
        raise HTTPException(503, "Paper ledger not initialized")
    return state


@app.get("/api/stats")
def get_stats(db: Session = Depends(get_db)):
    state = _account(db)
    settled = db.query(Trade).filter_by(settled=True).count()
    reserved = db.query(func.coalesce(func.sum(Trade.size), 0)).filter_by(settled=False).scalar()
    return dict(
        bankroll=state.bankroll,
        available_cash=round(state.bankroll - reserved, 8),
        total_trades=state.total_trades,
        settled_trades=settled,
        winning_trades=state.winning_trades,
        win_rate=state.winning_trades / settled if settled else None,
        total_pnl=state.total_pnl,
        is_running=state.is_running,
        last_run=state.last_run,
    )


@app.get("/api/trades")
def get_trades(
    limit: int = Query(50, ge=1, le=1000), status: str | None = None, db: Session = Depends(get_db)
) -> list[TradeResponse]:
    rows = db.query(Trade)
    if status:
        rows = rows.filter_by(result=status)
    return [
        TradeResponse.model_validate(t)
        for t in rows.order_by(Trade.timestamp.desc(), Trade.id.desc()).limit(limit)
    ]


@app.get("/api/equity-curve")
def get_equity_curve(db: Session = Depends(get_db)):
    state = _account(db)
    initial = state.bankroll - state.total_pnl
    changes = (
        db.query(Trade.settlement_time, func.sum(Trade.pnl))
        .filter_by(settled=True)
        .group_by(Trade.settlement_time)
        .order_by(Trade.settlement_time)
    )
    curve = []
    total = 0.0
    for stamp, delta in changes:
        total = round(total + delta, 8)
        curve.append(dict(timestamp=stamp, pnl=total, bankroll=round(initial + total, 8)))
    return curve


@app.get("/api/calibration")
def get_calibration(db: Session = Depends(get_db)):
    # Only executed signals have a known payout. YES probabilities are compared
    # with YES outcomes, independently of whether the order bought YES or NO.
    rows = db.query(Trade).filter_by(settled=True).all()
    if not rows:
        return {"buckets": [], "summary": None}
    grouped = {}
    for row in rows:
        lower = min(95, int(row.model_probability * 100) // 5 * 5)
        grouped.setdefault(lower, []).append(row)
    buckets = [
        dict(
            bucket=f"{lo}-{lo + 5}%",
            count=len(group),
            predicted_avg=mean(t.model_probability for t in group),
            actual_rate=mean(t.settlement_value for t in group),
        )
        for lo, group in sorted(grouped.items())
    ]
    summary = dict(
        total_signals=db.query(Trade).count(),
        total_with_outcome=len(rows),
        accuracy=mean(t.result == "win" for t in rows),
        avg_predicted_edge=mean(t.edge_at_entry for t in rows),
        avg_actual_edge=mean(t.pnl / t.contracts for t in rows),
        brier_score=mean((t.model_probability - t.settlement_value) ** 2 for t in rows),
    )
    return {"buckets": buckets, "summary": summary}


@app.get("/api/weather/forecasts")
def get_weather_forecasts():
    return [
        dict(
            **asdict(fc),
            city_name=weather.CITY_CONFIG[fc.city_key]["name"],
            num_members=len(weather.MODELS),
        )
        for fc in weather.latest_forecasts()
    ]


@app.get("/api/weather/markets")
async def get_weather_markets(platform: Literal["kalshi", "polymarket"] = "kalshi"):
    if platform == "polymarket":
        raise HTTPException(503, polymarket_status()["reason"])
    if not settings.WEATHER_ENABLED or not settings.KALSHI_ENABLED:
        return []
    return await kalshi_markets.fetch_kalshi_weather_markets(cities())


@app.get("/api/weather/signals")
def get_weather_signals():
    result = []
    for signal in scheduler.get_latest_signals():
        row = asdict(signal)
        contract = row.pop("market")
        # Signal direction is the purchased side, not the temperature operator.
        result.append({**contract, **row})
    return result


@app.get("/api/dashboard")
def get_dashboard(db: Session = Depends(get_db)):
    # Dashboard polling is local. Never make a quote request or write a signal here.
    return dict(
        stats=get_stats(db),
        recent_trades=get_trades(limit=50, db=db),
        equity_curve=get_equity_curve(db),
        calibration=get_calibration(db)["summary"],
        weather_forecasts=get_weather_forecasts(),
        weather_signals=get_weather_signals(),
    )


@app.post("/api/run-scan")
async def run_scan():
    signals = await scheduler.run_manual_scan()
    actionable = sum(s.passes_threshold for s in signals)
    return dict(
        status="ok",
        total_signals=len(signals),
        actionable_signals=actionable,
        weather_signals=len(signals),
        weather_actionable=actionable,
        timestamp=utc_now(),
    )


@app.post("/api/settle-trades")
async def settle_trades_endpoint(db: Session = Depends(get_db)):
    rows = await settle_pending_trades(db)
    return dict(
        status="ok",
        settled_count=len(rows),
        trades=[dict(id=t.id, result=t.result, pnl=t.pnl) for t in rows],
    )


def _set_running(db: Session, enabled: bool):
    if enabled and not (settings.WEATHER_ENABLED and settings.KALSHI_ENABLED):
        raise HTTPException(409, "Weather or Kalshi disabled")
    state = lock_account(db)
    state.is_running = enabled
    db.commit()
    status = "started" if enabled else "stopped"
    scheduler.log_event("info", f"Weather paper trading {status}")
    return {"status": status, "is_running": enabled}


@app.post("/api/bot/start")
def start_bot(db: Session = Depends(get_db)):
    return _set_running(db, True)


@app.post("/api/bot/stop")
def stop_bot(db: Session = Depends(get_db)):
    return _set_running(db, False)


@app.post("/api/bot/reset")
def reset_bot(db: Session = Depends(get_db)):
    state = lock_account(db)
    if state.is_running or db.query(Trade.id).filter_by(settled=False).first():
        raise HTTPException(409, "Pause entries and reconcile all pending paper trades first")
    count = db.query(Trade).delete()
    db.query(database.Signal).delete()
    state.bankroll = settings.INITIAL_BANKROLL
    state.total_trades = state.winning_trades = 0
    state.total_pnl = 0.0
    state.last_run = None
    db.commit()
    scheduler.log_event("info", f"Reset weather paper ledger, cleared {count} trades")
    return {"status": "reset", "trades_deleted": count, "new_bankroll": state.bankroll}


@app.get("/api/events")
def get_events(limit: int = Query(50, ge=1, le=200)):
    return scheduler.get_recent_events(limit)


@app.websocket("/ws/events")
async def websocket_events(websocket: WebSocket):
    await websocket.accept()
    cursor = None
    try:
        while True:
            batch = scheduler.get_recent_events(200 if cursor else 20)
            start = next((i + 1 for i, event in enumerate(batch) if event is cursor), 0)
            for event in batch[start:]:
                await websocket.send_json(event)
                cursor = event
            await websocket.send_json({"type": "heartbeat", "timestamp": utc_now().isoformat()})
            await asyncio.sleep(2)
    except WebSocketDisconnect:
        pass


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "8000")))

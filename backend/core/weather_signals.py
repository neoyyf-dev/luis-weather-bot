"""One weather-only decision per city/day. Shared by replay and paper trading."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_UP, Decimal
from math import isfinite

from backend.config import settings
from backend.data import weather
from backend.data.kalshi_markets import CITY_SERIES, fetch_kalshi_weather_markets
from backend.data.weather_markets import WeatherMarket


@dataclass
class WeatherTradingSignal:
    market: WeatherMarket
    direction: str
    model_probability: float  # YES, including when buying NO
    market_probability: float  # YES ask
    edge: float  # expected net dollars per contract
    entry_price: float
    contracts: int
    fee: float
    suggested_size: float  # total all-in dollars
    ensemble_mean: float
    ensemble_std: float
    reasoning: str
    confidence: float
    timestamp: datetime
    actionable: bool
    kelly_fraction: float = 0.0
    sources: list = field(default_factory=lambda: [*weather.MODELS, "IEM_ASOS"])
    ensemble_members: int = len(weather.MODELS)

    @property
    def passes_threshold(self):
        return self.actionable


def purchase(ask, rate, contracts, slip):
    """Non-direct Kalshi account. One full taker fill, conservative cent rounding."""
    if not (0 < ask < 1 and slip >= 0 and contracts > 0 and rate >= 0):
        raise ValueError("Invalid fill")
    p = Decimal(str(ask)) + Decimal(slip) / 100
    if p >= 1:
        return None
    fee = (contracts * Decimal(str(rate)) * p * (1 - p)).quantize(
        Decimal("0.01"), rounding=ROUND_UP
    )
    return float(p), float(fee), float(contracts * p + fee)


def evaluate(market, forecast, side, slip, config=settings):
    if (
        market.platform != "kalshi"
        or market.closed
        or market.metric != "high"
        or market.station != forecast.station
        or market.target_date != forecast.target_date
        or market.city_key != forecast.city_key
        or side not in ("yes", "no")
        or (market.low_f is None and market.high_f is None)
        or not (
            0 < market.yes_price < 1
            and 0 < market.no_price < 1
            and market.yes_price + market.no_price > 1
        )
        or market.fee_rate != 0.07
    ):
        return None
    yes = side == "yes"
    ask = market.yes_price if yes else market.no_price
    depth = market.yes_size if yes else market.no_size
    qty = config.WEATHER_CONTRACTS
    if not isfinite(depth) or not market.min_size <= qty <= depth:
        return None
    fill = purchase(ask, market.fee_rate, qty, slip)
    if not fill:
        return None
    price, fee, cost = fill
    p = forecast.probability(market.low_f, market.high_f)
    prob = p if yes else 1 - p
    edge = prob - cost / qty
    qualified = (
        edge >= config.WEATHER_MIN_EDGE_THRESHOLD
        and price <= config.WEATHER_MAX_ENTRY_PRICE
        and cost <= config.WEATHER_MAX_TRADE_SIZE
    )
    return WeatherTradingSignal(
        market,
        side,
        p,
        market.yes_price,
        edge,
        price,
        qty,
        fee,
        cost,
        forecast.mean_high,
        forecast.std_high,
        f"{market.station} | P({side.upper()}) {prob:.1%} | all-in {cost / qty:.3f} | net edge {edge:+.1%}",
        prob,
        datetime.now(timezone.utc).replace(tzinfo=None),
        qualified,
    )


def candidates(markets, forecast, slip, config=settings):
    options = [evaluate(m, forecast, side, slip, config) for m in markets for side in ("yes", "no")]
    return sorted(
        (s for s in options if s), key=lambda s: (-s.edge, s.market.market_id, s.direction)
    )


def cities():
    allowed = CITY_SERIES
    if settings.WEATHER_STRATEGY == "intraday":
        from backend.core.intraday_paper import FOCUS

        allowed = FOCUS
    return list(
        dict.fromkeys(c.strip() for c in settings.WEATHER_CITIES.split(",") if c.strip() in allowed)
    )


async def scan_for_weather_signals():
    if not settings.WEATHER_ENABLED or not settings.KALSHI_ENABLED:
        return []
    if settings.WEATHER_STRATEGY == "intraday":
        from backend.core.intraday_paper import scan_intraday

        return await scan_intraday(cities())
    now = datetime.now(timezone.utc)
    await weather.refresh(cities(), now)
    forecasts = {
        fc.city_key: fc
        for fc in weather.latest_forecasts()
        if fc.city_key in cities()
        and timedelta() <= now - weather.noon(fc.city_key, fc.target_date) < timedelta(minutes=5)
    }
    if not forecasts:
        return []
    markets = await fetch_kalshi_weather_markets(list(forecasts))
    captured = datetime.now(timezone.utc)
    signals = []
    for city, fc in forecasts.items():
        if captured >= weather.noon(city, fc.target_date) + timedelta(minutes=5):
            continue
        choices = candidates(
            [m for m in markets if m.city_key == city], fc, settings.WEATHER_SLIPPAGE_CENTS
        )
        # Never open multiple buckets in a single city/day.
        if choices:
            signals.append(next((s for s in choices if s.passes_threshold), choices[0]))
    return signals

"""As-of daily peak forecasts and probability calibration shared with paper mode."""

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from math import exp, isfinite, log, sqrt
from statistics import NormalDist
from zoneinfo import ZoneInfo

from backend.config import settings
from backend.data.weather import CITY_CONFIG, Forecast, climate_start
from backend.data.weather_markets import utc_time

HOURS = (12, 14, 15, 16)
UTC = timezone.utc
KERNEL = 0.75


def decision(city, day, hour):
    if hour not in HOURS:
        raise ValueError("Outside registered decision hours")
    return datetime.combine(day, time(hour), ZoneInfo(CITY_CONFIG[city]["timezone"])).astimezone(
        UTC
    )


def clip(x, limit):
    return min(limit, max(-limit, x))


@dataclass(frozen=True)
class Peak(Forecast):
    rise: float
    cooling: float
    components: tuple

    def probability(self, low, high):
        # Each residual contributes a Gaussian with a small measurement allowance.
        def cdf(bound):
            return sum(w * NormalDist(center, KERNEL).cdf(bound) for center, w in self.components)

        return min(
            1.0,
            max(
                0.0,
                (1.0 if high is None else cdf(high + 0.5))
                - (0.0 if low is None else cdf(low - 0.5)),
            ),
        )


def intraday_predict(city, day, hour, grid, readings, history):
    now = decision(city, day, hour)
    cutoff = datetime.combine(day, time(), UTC)
    station = CITY_CONFIG[city]["station"]
    start = climate_start(city, day)
    hours = [start + timedelta(hours=i) for i in range(24)]
    if hours[-1] - timedelta(hours=18) > now or any(t not in grid for t in hours):
        return None
    obs = sorted(
        (t, x) for t, x in readings.get(station, []) if start <= t <= now - timedelta(minutes=20)
    )
    if not obs or now - obs[-1][0] > timedelta(minutes=100):
        return None
    last, temp = obs[-1]
    peak = max(x for t, x in obs)
    cooling = max(0.0, peak - temp)

    def anomaly(t, x):
        h = t.replace(minute=0, second=0, microsecond=0)
        return x - (
            grid[h] + (t - h).total_seconds() / 3600 * (grid[h + timedelta(hours=1)] - grid[h])
        )

    diffs = [
        ((last - t).total_seconds() / 3600, anomaly(t, x))
        for t, x in obs
        if last - t <= timedelta(hours=3)
    ]
    local = sum(exp(-a) * d for a, d in diffs) / sum(exp(-a) for a, d in diffs)
    trend = clip((diffs[-1][1] - diffs[0][1]) / max(1.0, diffs[0][0]), 1.5)

    # Bias decays over four hours. Limit the extrapolation of the last trend.
    def revised(t):
        horizon = (t - last).total_seconds() / 3600
        return grid[t] + exp(-horizon / 4) * (local + 0.5 * trend * min(2, horizon))

    adjusted = max(peak, max(revised(t) for t in hours if t > last))
    rise = adjusted - peak
    records = sorted(
        (
            r
            for r in history
            if date.fromisoformat(r["date"]) < day and utc_time(r["settled"]) < cutoff
        ),
        key=lambda r: r["date"],
    )[-45:]
    if len({r["date"] for r in records}) != len(records):
        raise ValueError("Repeated station/day")
    # Warm-up estimates are used to build the residual set, never to enter orders.
    mix = []
    for r in records:
        distance = abs(r["rise"] - rise) / 2 + abs(r["cooling"] - cooling) / 2
        weight = 0.25 + 0.75 * exp(-distance)
        mix.append((max(peak - 0.75, adjusted + r["error"]), weight))
    if not mix:
        mix = [(adjusted, 1.0)]
    mass = sum(w for _, w in mix)
    mixture = tuple((x, w / mass) for x, w in mix)
    mu = sum(x * w for x, w in mixture)
    sigma = sqrt(KERNEL**2 + sum(w * (x - mu) ** 2 for x, w in mixture))
    return Peak(
        city,
        day,
        station,
        max(grid[t] for t in hours),
        adjusted,
        peak,
        last,
        mu,
        sigma,
        rise,
        cooling,
        mixture,
    )


def residual(fc, settled, actual):
    return dict(
        date=fc.target_date.isoformat(),
        settled=settled.isoformat(),
        error=actual - fc.adjusted,
        rise=fc.rise,
        cooling=fc.cooling,
    )


def logit(p):
    p = max(0.001, min(0.999, p))
    return log(p / (1 - p))


def sigmoid(x):
    return 1 / (1 + exp(-clip(x, 30)))


def midpoint(m):
    return (m.yes_price + 1 - m.no_price) / 2


def clean_book(m):
    return (
        not m.closed
        and 0 < m.yes_price < 1
        and 0 < m.no_price < 1
        and 1 < m.yes_price + m.no_price <= 1.0400001
        and isfinite(m.volume)
        and m.volume >= 50
    )


def predictors(m, fc, hour):
    raw = fc.probability(m.low_f, m.high_f)
    offset = logit(midpoint(m))
    gap = clip(logit(raw) - offset, 4.0) / 2
    high = fc.observed_high
    ruled_out = float(m.high_f is not None and high > m.high_f + 0.5)
    contains = (m.low_f is None or high >= m.low_f - 0.5) and not ruled_out
    return offset, (
        1.0,
        clip(offset, 4.0) / 2,
        gap,
        ruled_out,
        min(1.0, fc.cooling / 2) * float(contains),
        gap * (hour - 14) / 2,
    )


def dot(x, y):
    return sum(a * b for a, b in zip(x, y, strict=True))


def solve(matrix, b):
    # Small positive definite penalized Hessian. Partial pivoting avoids tiny pivots.
    n = len(b)
    aug = [v + [u] for v, u in zip(matrix, b)]
    for i in range(n):
        k = max(range(i, n), key=lambda j: abs(aug[j][i]))
        aug[i], aug[k] = aug[k], aug[i]
        scale = aug[i][i]
        if abs(scale) < 1e-10:
            raise ValueError("Singular calibration")
        aug[i] = [v / scale for v in aug[i]]
        for j in range(n):
            if j != i:
                aug[j] = [x - aug[j][i] * y for x, y in zip(aug[j], aug[i])]
    return [a[-1] for a in aug]


def fit_beta(rows, cutoff):
    # One row per quoted YES bucket, not one row per side. Each time has weight 1/4.
    eligible = [
        r for r in rows if cutoff - timedelta(days=56) <= r["entry"] < r["settled"] < cutoff
    ]
    if len({r["event"] for r in eligible}) < 20:
        raise ValueError("Insufficient distinct calibration events")
    beta = [0.0] * 6
    for _ in range(12):
        grad = [-3.0 * v for v in beta]
        h = [[3.0 * (i == j) for j in range(6)] for i in range(6)]
        for r in eligible:
            x = r["x"]
            p = sigmoid(r["offset"] + dot(x, beta))
            for i in range(6):
                grad[i] += 0.25 * (r["y"] - p) * x[i]
                for j in range(6):
                    h[i][j] += 0.25 * p * (1 - p) * x[i] * x[j]
        update = solve(h, grad)
        beta = [a + b for a, b in zip(beta, update)]
        if max(map(abs, update)) < 1e-7:
            break
    return beta


def calibrated(m, fc, hour, beta):
    offset, x = predictors(m, fc, hour)
    return sigmoid(offset + clip(dot(x, beta), 0.75))


def rank(markets, fc, hour, beta, slip, config=settings, *, filtered=True):
    """The first actionable result is the sole permitted paper order for this window."""
    from backend.core.weather_signals import evaluate

    signals = []
    if len(fc.components) < 12:
        return signals
    for m in markets:
        if filtered and not clean_book(m):
            continue
        if m.city_key != fc.city_key or m.station != fc.station or m.target_date != fc.target_date:
            continue
        p = calibrated(m, fc, hour, beta) if beta is not None else fc.probability(m.low_f, m.high_f)
        for side in ("yes", "no"):
            s = evaluate(m, fc, side, slip, config)
            if not s:
                continue
            win = p if side == "yes" else 1 - p
            edge = win - s.suggested_size / s.contracts
            ok = (
                edge >= config.WEATHER_MIN_EDGE_THRESHOLD
                and s.entry_price <= config.WEATHER_MAX_ENTRY_PRICE
                and s.suggested_size <= config.WEATHER_MAX_TRADE_SIZE
                and (not filtered or s.entry_price >= 0.05)
            )
            signals.append(
                replace(
                    s,
                    model_probability=p,
                    confidence=win,
                    edge=edge,
                    actionable=ok,
                    reasoning=f"{fc.station} {hour:02}:00 local | peak {fc.mean_high:.1f} F | "
                    f"P({side.upper()}) {win:.1%} | net edge {edge:+.1%}",
                )
            )
    return sorted(signals, key=lambda s: (-s.edge, s.market.market_id, s.direction))

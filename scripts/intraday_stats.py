"""Reconcile the registered ten-contract Kalshi study, independent of the trading code."""

import random
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from math import isfinite

# Integer cents. These are the experiment limits, not mutable paper-account settings.
INITIAL = 1_000_000
ALLOCATION = 50_000
DAILY_LOSS = 30_000
PENDING = 20


@dataclass(frozen=True)
class _Fill:
    day: date
    event: str
    entry: datetime
    settled: datetime
    cost: int
    fee: int
    slip: int
    pnl: int
    won: int


def _cents(value):
    amount = float(value) * 100
    if not isfinite(amount) or abs(amount - round(amount)) > 1e-7:
        raise ValueError("Expected finite whole cents")
    return round(amount)


def _utc(text):
    stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Ledger timestamps need a UTC offset")
    return stamp.astimezone(timezone.utc)


def _fills(orders, start, end):
    if end < start:
        raise ValueError("Reversed study window")
    events, city_days = set(), set()
    for row in orders:
        day = date.fromisoformat(row["date"])
        event = row["event"]
        key = (row["city"], day)
        if event in events or key in city_days:
            raise ValueError(f"Repeated event or city-day: {event}")
        events.add(event)
        city_days.add(key)
        entry, settled = _utc(row["entry"]), _utc(row["settled"])
        if not start <= day <= end or settled <= entry:
            raise ValueError(f"Invalid study or settlement time: {event}")
        side = row["side"].lower()
        if side not in {"yes", "no"} or not row["winner"] or not row["ticker"]:
            raise ValueError(f"Missing binary outcome: {event}")
        won = int((row["ticker"] == row["winner"]) == (side == "yes"))
        qty, slip = row["contracts"], row["slip_cents"]
        if qty != 10 or slip not in (0, 1, 2, 3):
            raise ValueError(f"Unexpected quantity or slippage: {event}")
        ask = _cents(row["ask"])
        price = ask + int(slip)
        if not 0 < ask <= price < 100 or price != _cents(row["entry_price"]):
            raise ValueError(f"Price does not match selected ask and slippage: {event}")
        # ceil(100 * 0.07 * qty * p * (1-p)) with price in cents.
        fee = (7 * int(qty) * price * (100 - price) + 9999) // 10000
        cost = int(qty) * price + fee
        pnl = 100 * int(qty) * won - cost
        if (won, fee, cost, pnl) != (
            row["win"],
            _cents(row["fee"]),
            _cents(row["cost"]),
            _cents(row["pnl"]),
        ):
            raise ValueError(f"Direction, payout or cost mismatch: {event}")
        yield _Fill(day, event, entry, settled, cost, fee, int(qty * slip), pnl, won)


def _calendar(fills, start, end):
    weekly = []
    for offset in range(0, (end - start).days + 1, 7):
        first = start + timedelta(days=offset)
        last = min(first + timedelta(days=6), end)
        subset = [r for r in fills if first <= r.day <= last]
        cost = sum(r.cost for r in subset)
        net = sum(r.pnl for r in subset)
        weekly.append(
            dict(
                start_date=first.isoformat(),
                end_date=last.isoformat(),
                days=(last - first).days + 1,
                n=len(subset),
                cost=cost / 100,
                net=net / 100,
                roi=net / cost if cost else None,
            )
        )
    return weekly


def blocks(orders, start: date, end: date):
    """Non-overlapping seven-day target-date groups, including idle and partial weeks."""
    return _calendar(list(_fills(orders, start, end)), start, end)


@lru_cache(maxsize=6)
def _draws(span):
    # Reuse the same sampled dates for all strategies with this horizon.
    rng = random.Random(1223)
    return [tuple(rng.randrange(span) for _ in range(0, span, 7)) for _ in range(5000)]


def _interval(fills, start, end):
    span = (end - start).days + 1
    if len(fills) < 10 or span < 28:
        return None
    # Keep all cities together on each day, including days without an entry.
    costs, pnls = [0] * span, [0] * span
    for r in fills:
        i = (r.day - start).days
        costs[i] += r.cost
        pnls[i] += r.pnl

    def sums(values, width):
        circular = values + values[:6]
        return [sum(circular[j : j + width]) for j in range(span)]

    wc, wp = sums(costs, 7), sums(pnls, 7)
    tc, tp = sums(costs, span % 7 or 7), sums(pnls, span % 7 or 7)
    rois = []
    for indices in _draws(span):
        cost = tc[indices[-1]] + sum(wc[j] for j in indices[:-1])
        if cost:
            pnl = tp[indices[-1]] + sum(wp[j] for j in indices[:-1])
            rois.append(pnl / cost)
    rois.sort()
    return [rois[int(len(rois) * q)] for q in (0.025, 0.975)] if rois else None


def audit(orders, start: date, end: date):
    """Group simultaneous settlements before entries. Break streak ties by event ID.

    Weekly counts use target dates. Flat weeks include inactive calendar blocks.
    """
    fills = list(_fills(orders, start, end))
    opens, closes = defaultdict(list), defaultdict(list)
    for r in fills:
        opens[r.entry].append(r)
        closes[r.settled].append(r)
    cash = peak = INITIAL
    held = pending = max_open = dd = worst = streak = 0
    realized = Counter()
    for stamp in sorted(opens.keys() | closes.keys()):
        for r in sorted(closes[stamp], key=lambda x: x.event):
            cash += r.cost + r.pnl
            realized[stamp.date()] += r.pnl
            held -= r.cost
            pending -= 1
            streak = 0 if r.won else streak + 1
            worst = max(worst, streak)
        peak = max(peak, cash + held)
        dd = max(dd, peak - cash - held)
        for r in opens[stamp]:
            cash -= r.cost
            held += r.cost
            pending += 1
            max_open = max(max_open, held)
            if (
                cash < 0
                or held > ALLOCATION
                or pending > PENDING
                or held > DAILY_LOSS + realized[stamp.date()]
            ):
                raise ValueError(f"Funding, exposure or daily loss breach: {r.event}")

    n = len(fills)
    wins = sum(r.won for r in fills)
    net = sum(r.pnl for r in fills)
    if cash != INITIAL + net or pending or held:
        raise ValueError("Unreconciled cash or open positions")
    cost = sum(r.cost for r in fills)
    fees = sum(r.fee for r in fills)
    slip = sum(r.slip for r in fills)
    weekly = _calendar(fills, start, end)
    return dict(
        n=n,
        wins=wins,
        win_rate=wins / n if n else None,
        cost=cost / 100,
        fees=fees / 100,
        slippage=slip / 100,
        gross=(net + fees + slip) / 100,
        net=net / 100,
        roi=net / cost if n else None,
        realized_dd=dd / 100 if n else None,
        roi95=_interval(fills, start, end),
        best_removed_net=(net - max(r.pnl for r in fills)) / 100 if n else None,
        worst_loss_streak=worst if n else None,
        positive_weeks=sum(w["net"] > 0 for w in weekly),
        negative_weeks=sum(w["net"] < 0 for w in weekly),
        flat_weeks=sum(w["net"] == 0 for w in weekly),
        active_weeks=sum(w["n"] > 0 for w in weekly),
        max_open_cost=max_open / 100 if n else None,
        last_equity=cash / 100,
    )

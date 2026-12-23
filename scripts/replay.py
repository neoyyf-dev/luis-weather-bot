"""Historical Kalshi noon simulation. Run python -m scripts.replay --help."""

import argparse
import csv
import hashlib
import json
import math
import random
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, stdev

from backend.config import Settings
from backend.core.weather_signals import candidates, purchase
from backend.data.kalshi_markets import (
    CITY_SERIES,
    STATIONS,
    TWC_SECONDARY_SHA256,
    TWC_START,
    parse_kalshi_event,
)
from backend.data.weather import noon, observations, parse_grid, predict
from backend.data.weather_markets import utc_time

UTC = timezone.utc
CUTOFF = datetime(2026, 10, 21, tzinfo=UTC)
TRAIN_END = date(2026, 10, 19)
PRIMARY = (date(2026, 10, 22), date(2026, 12, 17))
EXTRA = (date(2026, 12, 18), date(2026, 12, 22))
# Do not inherit mutable paper account overrides for the registered experiment.
CFG = Settings.model_construct()
HASHES = {}


def load(path, label):
    content = path.read_bytes()
    subdir = path.parent.name + "/" if path.parent.name in {"km", "books", "weather", "holdbook"} else ""
    HASHES[label + "/" + subdir + path.name] = hashlib.sha256(content).hexdigest()
    return content.decode("utf-8-sig")


def write(path, rows):
    if not rows:
        path.write_text("", encoding="utf8")
        return
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def events(root, period, label, train=False):
    obs = observations(load(root / "asos4.csv", label))
    rates = json.loads(load(root / "fees_k.json", label))
    start, end = period
    for city, series in CITY_SERIES.items():
        spec = rates[series]
        if (
            spec["series"]["ticker"] != series
            or spec["series"]["fee_type"] != "quadratic"
            or spec["series"]["fee_multiplier"] != 1
            or spec["changes"]["series_fee_change_arr"]
        ):
            raise ValueError(f"Unverified fee regime: {series}")
        grids = parse_grid(city, json.loads(load(root / "weather" / (series + ".json"), label)))
        groups = defaultdict(list)
        file = ("hist" if train else "") + series + ".json"
        for record in json.loads(load(root / "km" / file, label)):
            groups[record["event_ticker"]].append(record)
        tape = {}
        if not train:
            for path in sorted((root / "books").glob(series + "_*.json")):
                for market in json.loads(load(path, label)):
                    ticker = market["market_ticker"]
                    if ticker in tape:
                        raise ValueError(f"Duplicate market {ticker}")
                    tape[ticker] = {}
                    for c in market["candlesticks"]:
                        stamp = c["end_period_ts"]
                        if stamp % 3600 or stamp in tape[ticker]:
                            raise ValueError("Misaligned or duplicate bar")
                        tape[ticker][stamp] = c
        for n in range((end - start).days + 1):
            day = start + timedelta(days=n)
            month = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()[day.month - 1]
            key = f"{series}-{day.year % 100:02}{month}{day.day:02}"
            rows = groups[key]
            ladder = parse_kalshi_event(rows, city)
            if not ladder or any(
                m.station != STATIONS[city] or m.target_date != day for m in ladder
            ):
                raise ValueError(f"Missing or changed event terms: {key}")
            entry = noon(city, day)
            if any(
                not utc_time(r["open_time"]) < entry < utc_time(r["close_time"])
                or r.get("fee_waiver_expiration_time")
                for r in rows
            ):
                raise ValueError(f"Trading clock or fee mismatch: {key}")
            base = predict(city, day, grids, obs)
            quotes = []
            if not train:
                for market in ladder:
                    c = tape.get(market.market_id, {}).get(int(entry.timestamp()))
                    if c is None:
                        continue
                    ask = c["yes_ask"].get("close_dollars")
                    bid = c["yes_bid"].get("close_dollars")
                    if ask is None or bid is None:
                        continue
                    ask, bid, vol = float(ask), float(bid), float(c.get("volume_fp") or 0)
                    if not 0 < bid < ask < 1 or not all(
                        abs(x * 100 - round(x * 100)) < 1e-7 for x in (ask, bid)
                    ):
                        continue
                    # Volume in the just-ended hour is a proxy, not displayed depth.
                    quotes.append(
                        replace(
                            market,
                            closed=False,
                            yes_price=ask,
                            no_price=round(1 - bid, 2),
                            volume=vol,
                            yes_size=vol,
                            no_size=vol,
                        )
                    )
            # Never silently discard an event based on its future resolution.
            if any(
                r["status"] != "finalized"
                or r["result"] not in ("yes", "no")
                or float(r["settlement_value_dollars"]) != int(r["result"] == "yes")
                or utc_time(r["settlement_ts"]) < utc_time(r["close_time"])
                for r in rows
            ):
                raise ValueError(
                    f"Pending or nonstandard payout, manual reconciliation required: {key}"
                )
            winners = [r["ticker"] for r in rows if r["result"] == "yes"]
            settled = max(utc_time(r["settlement_ts"]) for r in rows)
            actuals = {r.get("expiration_value") for r in rows}
            # Some official labels give only the winning interval. No midpoint imputation.
            try:
                actual = float(next(iter(actuals)))
            except (ValueError, TypeError):
                actual = None
            if len(winners) != 1 or len(actuals) > 1:
                raise ValueError(f"Bad settlement: {key}")
            if actual is not None:
                match = [
                    m.market_id
                    for m in ladder
                    if (m.low_f is None or actual >= m.low_f)
                    and (m.high_f is None or actual <= m.high_f)
                ]
                if not actual.is_integer() or match != winners:
                    raise ValueError(f"Winner and official high disagree: {key}")
            yield dict(
                event=key,
                ladder=ladder,
                date=day.isoformat(),
                city=city,
                station=STATIONS[city],
                entry=entry,
                settled=settled,
                actual=actual,
                winner=winners[0],
                forecast=base,
                quotes=quotes,
            )


def fit(root):
    rows = defaultdict(list)
    for e in events(root, (TWC_START, TRAIN_END), "archive", True):
        if e["forecast"] and e["actual"] is not None and e["settled"] < CUTOFF:
            rows[e["station"]].append(e["actual"] - e["forecast"].adjusted)
    if set(rows) != set(STATIONS.values()) or any(len(v) < 30 for v in rows.values()):
        raise ValueError("Insufficient settled station observations")
    stations = {k: dict(n=len(v), bias=mean(v), sigma=max(1.3, stdev(v))) for k, v in rows.items()}
    return dict(
        terms=TWC_SECONDARY_SHA256,
        start=TWC_START.isoformat(),
        cutoff=CUTOFF.isoformat(),
        stations=stations,
    )


def windows(root, period, label, profile):
    records = sorted(events(root, period, label), key=lambda r: (r["entry"], r["event"]))
    for e in records:
        base = e.pop("forecast")
        if not base:
            e.update(fc=None, eligible=0)
            continue
        coeff = profile["stations"][e["station"]]
        e["fc"] = replace(base, mean_high=base.adjusted + coeff["bias"], std_high=coeff["sigma"])
        e["eligible"] = sum(q.volume >= CFG.WEATHER_CONTRACTS for q in e["quotes"])
    return records


def order(e, s, slip):
    m = s.market
    yes = s.direction == "yes"
    ask = m.yes_price if yes else m.no_price
    price, fee, cost = purchase(ask, m.fee_rate, s.contracts, slip)
    won = int((m.market_id == e["winner"]) == yes)
    p = s.model_probability if yes else 1 - s.model_probability
    return dict(
        date=e["date"],
        city=e["city"],
        station=e["station"],
        event=e["event"],
        entry=e["entry"].isoformat(),
        settled=e["settled"].isoformat(),
        ticker=m.market_id,
        side=s.direction,
        low=m.low_f,
        high=m.high_f,
        observed_at=e["fc"].observed_at.isoformat(),
        forecast=e["fc"].mean_high,
        sigma=e["fc"].std_high,
        probability=p,
        ask=ask,
        volume=m.volume,
        mid=round((1 + ask - (m.no_price if yes else m.yes_price)) / 2, 4),
        slip_cents=slip,
        contracts=s.contracts,
        entry_price=price,
        fee=fee,
        cost=cost,
        net_edge=p - cost / s.contracts,
        actual=e["actual"],
        winner=e["winner"],
        win=won,
        pnl=round(s.contracts * won - cost, 2),
    )


def simulate(records, side, slip, fixed=False):
    orders, pending = [], []
    capital = CFG.INITIAL_BANKROLL
    daily = Counter()
    for e in records:
        if not e["fc"]:
            continue
        for r in list(pending):
            if r["settled"] <= e["entry"].isoformat():
                capital += r["pnl"]
                daily[r["settled"][:10]] += r["pnl"]
                pending.remove(r)
        options = candidates(e["quotes"], e["fc"], 1 if fixed else slip, CFG)
        signal = next((s for s in options if s.actionable and side in ("both", s.direction)), None)
        if not signal:
            continue
        row = order(e, signal, slip)
        limit = min(capital, CFG.WEATHER_MAX_ALLOCATION, CFG.DAILY_LOSS_LIMIT + daily[e["date"]])
        if (
            len(pending) >= CFG.MAX_TOTAL_PENDING_TRADES
            or sum(x["cost"] for x in pending) + row["cost"] > limit + 1e-9
        ):
            continue
        orders.append(row)
        pending.append(row)
    return orders


def summarize(rows):
    net = round(sum(r["pnl"] for r in rows), 2)
    cost = round(sum(r["cost"] for r in rows), 2)
    fees = round(sum(r["fee"] for r in rows), 2)
    slippage = round(sum(r["contracts"] * r["slip_cents"] / 100 for r in rows), 2)
    peak = balance = CFG.INITIAL_BANKROLL
    changes = Counter()
    for r in rows:
        changes[r["settled"]] += r["pnl"]
    dd = 0
    for stamp in sorted(changes):
        balance += changes[stamp]
        peak = max(peak, balance)
        dd = max(dd, peak - balance)
    wins = sum(r["win"] for r in rows)
    return dict(
        n=len(rows),
        wins=wins,
        win_rate=wins / len(rows) if rows else None,
        cost=cost,
        fees=fees,
        slippage=slippage,
        gross=round(net + fees + slippage, 2),
        net=net,
        roi=net / cost if cost else None,
        realized_dd=round(dd, 2) if rows else None,
    )


def uncertainty(orders, span):
    """Resample seven consecutive calendar days at once, preserving city co-movement."""
    n = (span[1] - span[0]).days + 1
    if n < 28 or not orders:
        return None
    day = [[0.0, 0.0] for _ in range(n)]
    for o in orders:
        j = (date.fromisoformat(o["date"]) - span[0]).days
        day[j][0] += o["pnl"]
        day[j][1] += o["cost"]
    rng = random.Random(1223)
    rois = []
    for _ in range(5000):
        sample = []
        while len(sample) < n:
            j = rng.randrange(n)
            sample.extend(day[(j + k) % n] for k in range(7))
        pnl, cost = map(sum, zip(*sample[:n]))
        if cost:
            rois.append(pnl / cost)
    rois.sort()
    return [rois[int(len(rois) * q)] for q in (0.025, 0.975)]


def scores(rows, field):
    if not rows:
        return {}
    pairs = [(r[field], r["win"]) for r in rows]
    return dict(
        n=len(pairs),
        predicted=mean(p for p, y in pairs),
        empirical=mean(y for p, y in pairs),
        bias=mean(p - y for p, y in pairs),
        brier=mean((p - y) ** 2 for p, y in pairs),
        log_loss=mean(-math.log(max(1e-12, p if y else 1 - p)) for p, y in pairs),
    )


def report(root, period, label, profile, dest):
    dest.mkdir(parents=True, exist_ok=True)
    records = windows(root, period, label, profile)
    coverage, signals, summary, metrics, selected = [], [], [], [], []
    for e in records:
        fc = e["fc"]
        coverage.append(
            dict(
                event=e["event"],
                date=e["date"],
                station=e["station"],
                entry=e["entry"].isoformat(),
                quoted=len(e["quotes"]),
                liquid=e["eligible"],
                actual=e["actual"],
                winner=e["winner"],
                raw=fc.raw if fc else None,
                revised=fc.mean_high if fc else None,
                observed_at=fc.observed_at.isoformat() if fc else None,
            )
        )
        if not fc:
            continue
        for s in candidates(e["quotes"], fc, 1, CFG):
            row = order(e, s, 1)
            p0 = replace(fc, mean_high=fc.raw, std_high=3.0).probability(
                s.market.low_f, s.market.high_f
            )
            row.update(
                raw_probability=p0 if s.direction == "yes" else 1 - p0, actionable=s.actionable
            )
            signals.append(row)
    write(dest / "coverage.csv", coverage)
    write(dest / "candidates.csv", signals)
    primary = simulate(records, "both", 1)
    write(dest / "trades.csv", primary)
    for side in ("both", "yes", "no"):
        for fixed in (False, True):
            for slip in range(4):
                orders = simulate(records, side, slip, fixed)
                summary.append(
                    dict(
                        policy="fixed" if fixed else "reselect",
                        strategy=side,
                        slip_cents=slip,
                        **summarize(orders),
                    )
                )
                if not fixed:
                    selected.extend(dict(strategy=side, **r) for r in orders)
        for name, rows in (("eligible", signals), ("traded", primary)):
            items = [r for r in rows if side in ("both", r["side"])]
            for field in ("raw_probability", "probability", "mid"):
                if name == "traded" and field == "raw_probability":
                    continue
                metrics.append(dict(sample=name, side=side, model=field, **scores(items, field)))
    write(dest / "scenarios.csv", summary)
    write(dest / "scenario_trades.csv", selected)
    write(dest / "probabilities.csv", metrics)
    cities = []
    for city in CITY_SERIES:
        group = [r for r in coverage if r["station"] == STATIONS[city]]
        pairs = [r for r in group if r["actual"] is not None and r["revised"] is not None]
        cities.append(
            dict(
                city=city,
                events=len(group),
                paired=len(pairs),
                raw_mae=mean(abs(x["raw"] - x["actual"]) for x in pairs) if pairs else None,
                revised_mae=mean(abs(x["revised"] - x["actual"]) for x in pairs) if pairs else None,
                **summarize([r for r in primary if r["city"] == city]),
            )
        )
    write(dest / "cities.csv", cities)
    pairs = [r for r in coverage if r["actual"] is not None and r["revised"] is not None]
    output = dict(
        period=[d.isoformat() for d in period],
        events=len(records),
        usable=sum(x["liquid"] > 0 for x in coverage),
        paired=len(pairs),
        raw_mae=mean(abs(r["raw"] - r["actual"]) for r in pairs) if pairs else None,
        revised_mae=mean(abs(r["revised"] - r["actual"]) for r in pairs) if pairs else None,
        **summarize(primary),
        weekly_block_roi95=uncertainty(primary, period),
    )
    (dest / "summary.json").write_text(
        json.dumps(output, indent=2, allow_nan=False), encoding="utf8"
    )
    print(label, json.dumps(output))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--extra", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    profile = fit(args.archive)
    (args.out / "noon_profile.json").write_text(
        json.dumps(profile, indent=2) + "\n", encoding="utf8"
    )
    report(args.archive, PRIMARY, "archive", profile, args.out / "primary")
    if args.extra:
        report(args.extra, EXTRA, "fresh", profile, args.out / "extra")
    (args.out / "inputs.json").write_text(json.dumps(HASHES, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()

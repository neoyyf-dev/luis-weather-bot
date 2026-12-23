"""Time-ordered daily high study. Run python -m scripts.intraday_replay --help."""

import argparse
import hashlib
import json
import math
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from statistics import mean

from backend.config import Settings
from backend.core.intraday import (
    HOURS,
    clean_book,
    decision,
    fit_beta,
    intraday_predict,
    predictors,
    rank,
    residual,
)
from backend.core.weather_signals import candidates
from backend.data.kalshi_markets import (
    TWC_SECONDARY_SHA256,
    TWC_START,
    parse_kalshi_event,
)
from backend.data.weather import (
    CITY_CONFIG,
    observations,
    parameters,
    parse_grid,
    predict,
)
from backend.data.weather_markets import utc_time
from scripts.intraday_stats import audit, blocks
from scripts.replay import order, scores, write

UTC = timezone.utc
FOCUS = {"denver": "KXHIGHDEN", "miami": "KXHIGHMIA"}
CONTROL = {"las_vegas": "KXHIGHTLV", "new_orleans": "KXHIGHTNOLA"}
TRANSFER = {"las_vegas": "denver", "new_orleans": "miami"}
START = date(2026, 10, 20)
END = date(2026, 12, 22)
CHECK = (date(2026, 11, 5), date(2026, 12, 17))
BASE = Settings.model_construct()
RULE = Settings.model_construct(
    WEATHER_STRATEGY="intraday", WEATHER_MIN_EDGE_THRESHOLD=0.03, WEATHER_MAX_ENTRY_PRICE=0.8
)
CAL_START = date(2026, 9, 22)


def read_source(folder, series, city):
    def read(path):
        return json.loads((folder / path).read_bytes())

    rate = read("fees_k.json")[series]
    if (
        rate["series"]["ticker"] != series
        or rate["series"]["fee_type"] != "quadratic"
        or rate["series"]["fee_multiplier"] != 1
        or rate["changes"]["series_fee_change_arr"]
    ):
        raise ValueError("Fee review required: " + series)
    grid = parse_grid(city, read("weather/" + series + ".json"))
    groups = defaultdict(list)
    for m in read("km/" + series + ".json"):
        groups[m["event_ticker"]].append(m)
    tape = {}
    for path in sorted((folder / "books").glob(series + "_*.json")):
        for book in json.loads(path.read_bytes()):
            ticker = book["market_ticker"]
            if ticker in tape:
                raise ValueError("Duplicate book " + ticker)
            tape[ticker] = {}
            for bar in book["candlesticks"]:
                t = bar["end_period_ts"]
                if t % 3600 or t in tape[ticker]:
                    raise ValueError("Unaligned or duplicate bar")
                tape[ticker][t] = bar
    return grid, groups, tape


def terminal(ladder, rows):
    if any(
        r["status"] != "finalized"
        or r["result"] not in ("yes", "no")
        or float(r["settlement_value_dollars"]) != int(r["result"] == "yes")
        or utc_time(r["settlement_ts"]) < utc_time(r["close_time"])
        for r in rows
    ):
        raise ValueError("Unsettled or non-binary event, reconcile before reporting")
    winners = [r["ticker"] for r in rows if r["result"] == "yes"]
    values = {r.get("expiration_value") for r in rows}
    if len(winners) != 1 or len(values) != 1:
        raise ValueError("Inconsistent event settlement")
    try:
        actual = float(next(iter(values)))
    except (TypeError, ValueError):
        actual = None
    if actual is not None:
        matched = [
            m.market_id
            for m in ladder
            if (m.low_f is None or actual >= m.low_f) and (m.high_f is None or actual <= m.high_f)
        ]
        if not actual.is_integer() or matched != winners:
            raise ValueError("Settlement high does not match winning bucket")
    return dict(
        winner=winners[0], actual=actual, settled=max(utc_time(r["settlement_ts"]) for r in rows)
    )


def quotes(ladder, tape, stamp):
    batch = []
    for m in ladder:
        row = tape.get(m.market_id, {}).get(int(stamp.timestamp()))
        if not row:
            continue
        a, b = [(row.get(k) or {}).get("close_dollars") for k in ("yes_ask", "yes_bid")]
        if a is None or b is None:
            continue
        a, b, v = float(a), float(b), float(row.get("volume_fp") or 0.0)
        if not (
            0 < b < a < 1
            and math.isfinite(v)
            and v >= 0
            and all(abs(x * 100 - round(100 * x)) < 1e-7 for x in (a, b))
        ):
            continue
        batch.append(
            replace(
                m,
                closed=False,
                yes_price=a,
                no_price=round(1 - b, 2),
                yes_size=v,
                no_size=v,
                volume=v,
            )
        )
    return batch


def stream(folder, sites, start, end):
    obs = observations((folder / "asos4.csv").read_text(encoding="utf-8-sig"))
    inputs = {c: read_source(folder, k, c) for c, k in sites.items()}
    for i in range((end - start).days + 1):
        day = start + timedelta(days=i)
        for city, series in sites.items():
            grid, groups, tape = inputs[city]
            mon = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()[day.month - 1]
            event = f"{series}-{day.year % 100:02}{mon}{day.day:02}"
            rows = groups[event]
            ladder = parse_kalshi_event(rows, city, research=city in CONTROL)
            if len(ladder) != 6 or ladder[0].station != CITY_CONFIG[city]["station"]:
                raise ValueError("Incomplete or unverified TWC event " + event)
            entries = []
            for h in HOURS:
                stamp = decision(city, day, h)
                if any(
                    not utc_time(m["open_time"]) < stamp < utc_time(m["close_time"])
                    or m.get("fee_waiver_expiration_time")
                    for m in rows
                ):
                    raise ValueError("Clock or fee mismatch " + event)
                entries.append((h, stamp, quotes(ladder, tape, stamp)))
            yield city, day, event, entries, grid, obs, terminal(ladder, rows)


def cut(day):
    return datetime.combine(day, time(), UTC)


def history_before(history, day):
    return [r for r in history if utc_time(r["settled"]) < cut(day) and r["date"] < str(day)][-45:]


def freeze(day, history, calibration):
    return dict(
        terms=TWC_SECONDARY_SHA256,
        fit_before=cut(day).isoformat(),
        beta=fit_beta(calibration, cut(day)),
        history={c: {str(h): history_before(history[c, h], day) for h in HOURS} for c in FOCUS},
    )


def walk(folder):
    history = defaultdict(list)
    calibration = []
    models = {}
    windows = []
    for city, day, event, entries, grid, obs, outcome in stream(folder, FOCUS, TWC_START, END):
        if day >= START and day not in models:
            models[day] = freeze(day, history, calibration)
        for hour, stamp, book in entries:
            prior = history_before(history[city, hour], day)
            fc = intraday_predict(city, day, hour, grid, obs, prior)
            old = None
            if hour == 12 and day >= date(2026, 10, 22):
                coeff = parameters()[CITY_CONFIG[city]["station"]]
                old = predict(city, day, grid, obs, coeff["bias"], coeff["sigma"])
            if day >= START:
                windows.append(
                    dict(
                        date=str(day),
                        city=city,
                        station=CITY_CONFIG[city]["station"],
                        event=event,
                        entry=stamp,
                        hour=hour,
                        fc=fc,
                        old=old,
                        quotes=book,
                        beta=models[day]["beta"],
                        nprior=len(prior),
                        **outcome,
                    )
                )
            if not fc:
                continue
            if outcome["actual"] is not None:
                history[city, hour].append(residual(fc, outcome["settled"], outcome["actual"]))
            if day >= CAL_START and len(prior) >= 12:
                for m in book:
                    if clean_book(m):
                        offset, x = predictors(m, fc, hour)
                        calibration.append(
                            dict(
                                event=event,
                                entry=stamp,
                                settled=outcome["settled"],
                                offset=offset,
                                x=x,
                                y=int(outcome["winner"] == m.market_id),
                            )
                        )
    forward = freeze(END + timedelta(days=1), history, calibration)
    forward.update(start="2026-12-24", end="2027-02-21")
    return windows, models, forward


def frozen_windows(folder, profile, sites, span, mapping):
    """Evaluate without updating the calibration or error distribution."""
    if utc_time(profile["fit_before"]) > cut(span[0]):
        raise ValueError("Profile trained after the holdout begins")
    windows = []
    for city, day, event, entries, grid, obs, outcome in stream(folder, sites, *span):
        for hour, stamp, book in entries:
            prior = profile["history"][mapping[city]][str(hour)]
            fc = intraday_predict(city, day, hour, grid, obs, prior)
            windows.append(
                dict(
                    date=str(day),
                    city=city,
                    station=CITY_CONFIG[city]["station"],
                    event=event,
                    entry=stamp,
                    hour=hour,
                    fc=fc,
                    old=None,
                    quotes=book,
                    beta=profile["beta"],
                    nprior=len(prior),
                    **outcome,
                )
            )
    return windows


def enrich(windows):
    for e in windows:
        e["options"] = {}
        if e["fc"] is None:
            continue
        args = (e["quotes"], e["fc"], e["hour"])
        for slip in range(4):
            e["options"]["main", slip] = rank(*args, e["beta"], slip, RULE)
        e["options"]["raw", 1] = rank(*args, None, 1, RULE)
        e["options"]["loose", 1] = rank(*args, e["beta"], 1, RULE, filtered=False)
        if e["old"] is not None:
            e["options"]["noon", 1] = candidates(e["quotes"], e["old"], 1, BASE)


def trade_row(e, s, slip):
    row = order(e, s, slip)
    row.update(
        hour=e["hour"],
        n_history=e["nprior"],
        weather_probability=e["fc"].probability(s.market.low_f, s.market.high_f),
        spread=round(s.market.yes_price + s.market.no_price - 1, 4),
    )
    if s.direction == "no":
        row["weather_probability"] = 1 - row["weather_probability"]
    return row


def simulate(windows, version="main", side="both", hour=None, slip=1, fixed=False):
    picked = set()
    ledger = []
    for e in sorted(windows, key=lambda x: (x["entry"], x["event"])):
        if e["event"] in picked or (hour is not None and e["hour"] != hour):
            continue
        options = e["options"].get((version, 1 if fixed else slip), [])
        selected = next(
            (s for s in options if s.actionable and side in ("both", s.direction)), None
        )
        if selected is None:
            continue
        target = e if version != "noon" else dict(e, fc=e["old"])
        row = trade_row(target, selected, slip)
        # Risk test uses only prior entries and settlements already available.
        if not fixed:
            open_orders = [t for t in ledger if t["settled"] > row["entry"]]
            reserved = sum(t["cost"] for t in open_orders)
            realized = [t for t in ledger if t["settled"] <= row["entry"]]
            daily = sum(t["pnl"] for t in realized if t["settled"][:10] == row["entry"][:10])
            cap = min(
                RULE.WEATHER_MAX_ALLOCATION,
                RULE.INITIAL_BANKROLL + sum(t["pnl"] for t in realized),
                RULE.DAILY_LOSS_LIMIT + daily,
            )
            if (
                len(open_orders) >= RULE.MAX_TOTAL_PENDING_TRADES
                or reserved + row["cost"] > cap + 1e-9
            ):
                continue
        picked.add(e["event"])
        ledger.append(row)
    return ledger


def scenario_report(windows, span, dest, frozen=None):
    scenarios = []
    ledgers = []

    def evaluate(key, sub, period=span, **kwargs):
        trades = simulate(sub, **kwargs)
        result = audit(trades, *period)
        scenarios.append(dict(scenario=key, **result))
        ledgers.extend(dict(scenario=key, **t) for t in trades)
        return trades

    primary = evaluate("main", windows)
    write(dest / "trades.csv", primary)
    write(dest / "weeks.csv", blocks(primary, *span))
    for city in sorted({e["city"] for e in windows}):
        evaluate(city, [e for e in windows if e["city"] == city])
    for slip in (0, 2, 3):
        evaluate(f"reselect_{slip}c", windows, slip=slip)
        fixed = evaluate(f"fixed_{slip}c", windows, slip=slip, fixed=True)
        if [(r["ticker"], r["side"]) for r in fixed] != [(r["ticker"], r["side"]) for r in primary]:
            raise ValueError("Repricing changed the ledger")
    for side in ("yes", "no"):
        evaluate(side, windows, side=side)
    for hour in HOURS:
        evaluate(f"{hour}:00", windows, hour=hour)
    evaluate("weather_only", windows, version="raw")
    evaluate("without_liquidity_filters", windows, version="loose")
    if span[0] == START:
        oldspan = (date(2026, 10, 22), END)
        earlier = [e for e in windows if e["date"] < str(oldspan[0])]
        later = [e for e in windows if e["date"] >= str(oldspan[0])]
        evaluate("gap_oct20_21", earlier, (START, date(2026, 10, 21)))
        evaluate("matched_intraday", later, oldspan)
        evaluate("matched_v1_noon", later, oldspan, version="noon")
        for c in FOCUS:
            sub = [e for e in later if e["city"] == c]
            evaluate("matched_intraday_" + c, sub, oldspan)
            evaluate("matched_v1_noon_" + c, sub, oldspan, version="noon")
        if frozen is not None:
            evaluate("diagnostic_frozen", frozen)
            evaluate(
                "diagnostic_frozen_matched",
                [e for e in frozen if e["date"] >= str(oldspan[0])],
                oldspan,
            )
            for c in FOCUS:
                evaluate("diagnostic_frozen_" + c, [e for e in frozen if e["city"] == c])
    write(dest / "scenarios.csv", scenarios)
    write(dest / "scenario_trades.csv", ledgers)
    return primary, scenarios


def diagnostics(windows, primary, dest):
    features = []
    candidates_all = []
    for e in windows:
        fc = e["fc"]
        features.append(
            dict(
                date=e["date"],
                city=e["city"],
                event=e["event"],
                hour=e["hour"],
                entry=e["entry"].isoformat(),
                observed_at=fc.observed_at.isoformat() if fc else None,
                actual=e["actual"],
                base=fc.raw if fc else None,
                model=fc.mean_high if fc else None,
                observed_high=fc.observed_high if fc else None,
                sd=fc.std_high if fc else None,
                prior=e["nprior"],
                quoted=len(e["quotes"]),
                liquid=sum(map(clean_book, e["quotes"])),
                old_noon=e["old"].mean_high if e["old"] else None,
                accepted=sum(s.actionable for s in e["options"].get(("main", 1), [])),
            )
        )
        for s in e["options"].get(("main", 1), []):
            candidates_all.append(dict(**trade_row(e, s, 1), eligible=s.actionable))
    write(dest / "forecasts.csv", features)
    write(dest / "candidates.csv", candidates_all)
    weather = []
    probabilities = []
    for city in ["all", *sorted({e["city"] for e in windows})]:
        fc = [
            f
            for f in features
            if city in ("all", f["city"]) and f["actual"] is not None and f["model"] is not None
        ]
        for hour in HOURS:
            items = [r for r in fc if r["hour"] == hour]
            if items:
                weather.append(
                    dict(
                        city=city,
                        hour=hour,
                        n=len(items),
                        raw_mae=mean(abs(r["base"] - r["actual"]) for r in items),
                        mae=mean(abs(r["model"] - r["actual"]) for r in items),
                        bias=mean(r["model"] - r["actual"] for r in items),
                    )
                )
        v1 = [r for r in fc if r["old_noon"] is not None and r["hour"] == 12]
        if v1:
            weather.append(
                dict(
                    city=city,
                    hour="matched_12",
                    n=len(v1),
                    raw_mae=mean(abs(r["base"] - r["actual"]) for r in v1),
                    mae=mean(abs(r["model"] - r["actual"]) for r in v1),
                    bias=mean(r["model"] - r["actual"] for r in v1),
                )
            )
            weather.append(
                dict(
                    city=city,
                    hour="v1_12",
                    n=len(v1),
                    raw_mae=mean(abs(r["base"] - r["actual"]) for r in v1),
                    mae=mean(abs(r["old_noon"] - r["actual"]) for r in v1),
                    bias=mean(r["old_noon"] - r["actual"] for r in v1),
                )
            )
        for sample, rows in (("candidates", candidates_all), ("executed", primary)):
            for side in ["both", "yes", "no"]:
                sub = [
                    r for r in rows if city in ("all", r["city"]) and side in ("both", r["side"])
                ]
                if not sub:
                    continue
                for model in ("weather_probability", "mid", "probability"):
                    probabilities.append(
                        dict(city=city, sample=sample, side=side, model=model, **scores(sub, model))
                    )
    write(dest / "weather.csv", weather)
    write(dest / "probability.csv", probabilities)
    return dict(
        windows=len(windows),
        valid_weather=sum(f["model"] is not None for f in features),
        clean_windows=sum(f["liquid"] > 0 for f in features),
        candidates=len(candidates_all),
        any_quote=sum(f["quoted"] for f in features),
        events=len({f["event"] for f in features}),
        active_events=len({r["event"] for r in candidates_all}),
    )


def depth_check(folder, windows, dest):
    """Separate observation at actual snapshot time, never used to fill the hourly test."""
    by_key = {(e["event"], e["hour"]): e for e in windows}
    checks = []
    for path in sorted(folder.glob("*.json")):
        r = json.loads(path.read_bytes())
        event, hour = path.stem.split("_")
        e = by_key[event, int(hour)]
        at = utc_time(r["entry"])
        lag = (at - e["entry"]).total_seconds()
        ladder = parse_kalshi_event(r["markets"], e["city"])
        if not ladder or ladder[0].slug != event:
            raise ValueError("Unmatched snapshot")
        vols = {m.market_id: m.volume for m in e["quotes"]}
        markets = [replace(m, volume=vols.get(m.market_id, 0)) for m in ladder]
        good = 0 <= lag < 300
        picks = rank(markets, e["fc"], e["hour"], e["beta"], 1, RULE) if good and e["fc"] else []
        s = next((p for p in picks if p.actionable), None)
        original = next((p for p in e["options"].get(("main", 1), []) if p.actionable), None)
        checks.append(
            dict(
                event=event,
                hour=hour,
                at=at.isoformat(),
                delay_s=round(lag, 2),
                timely=good,
                eligible_book_sides=len(picks),
                hourly=original.market.market_id + ":" + original.direction if original else "",
                snapshot=s.market.market_id + ":" + s.direction if s else "",
                observed_size=(s.market.yes_size if s.direction == "yes" else s.market.no_size)
                if s
                else None,
            )
        )
    write(dest / "snapshots.csv", checks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(exist_ok=True, parents=True)
    windows, profiles, forward = walk(args.data / "focus")
    holdout = frozen_windows(args.data / "controls", profiles[START], CONTROL, CHECK, TRANSFER)
    frozen = frozen_windows(
        args.data / "focus", profiles[START], FOCUS, (START, END), {c: c for c in FOCUS}
    )
    enrich(frozen)
    (args.out / "intraday_profile.json").write_text(
        json.dumps(forward, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf8"
    )
    write(
        args.out / "fit.csv",
        [
            dict(
                as_of=p["fit_before"],
                **{f"b{j}": v for j, v in enumerate(p["beta"])},
                latest_label=max(
                    r["settled"] for city in p["history"].values() for h in city.values() for r in h
                ),
            )
            for p in profiles.values()
        ],
    )
    for name, items, span in [("focus", windows, (START, END)), ("controls", holdout, CHECK)]:
        dest = args.out / name
        dest.mkdir(exist_ok=True)
        enrich(items)
        primary, results = scenario_report(items, span, dest, frozen if name == "focus" else None)
        counts = diagnostics(items, primary, dest)
        if name == "focus":
            depth_check(args.data / "snapshots", items, dest)
        summary = dict(period=list(map(str, span)), **counts, **results[0])
        (dest / "summary.json").write_text(
            json.dumps(summary, indent=2, allow_nan=False), encoding="utf8"
        )
        print(name, summary)
    digests = {
        p.relative_to(args.data).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for directory in ("focus", "controls", "snapshots")
        for p in sorted((args.data / directory).rglob("*"))
        if p.is_file()
    }
    (args.out / "sources.json").write_text(json.dumps(digests, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()

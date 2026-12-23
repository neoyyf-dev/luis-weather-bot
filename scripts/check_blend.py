"""Post-hoc probability diagnostic only. Never changes the paper strategy."""

import argparse
import json
from collections import defaultdict
from dataclasses import replace
from datetime import date
from pathlib import Path
from statistics import mean, stdev

from scripts.replay import (
    CFG,
    CUTOFF,
    HASHES,
    TRAIN_END,
    TWC_START,
    events,
    load,
    scores,
)


def weight(archive):
    # Each calibration date gets a station fit from earlier settled labels only.
    residuals = defaultdict(list)
    values = []
    for e in events(archive, (TWC_START, TRAIN_END), "archive", True):
        fc = e["forecast"]
        if fc is None or e["settled"] >= CUTOFF:
            continue
        prior = residuals[e["station"]]
        past = [err for settled, err in prior if settled < e["entry"]]
        if e["actual"] is not None:
            prior.append((e["settled"], e["actual"] - fc.adjusted))
        if fc.target_date < date(2026, 9, 22) or len(past) < 15:
            continue
        forecast = replace(fc, mean_high=fc.adjusted + mean(past), std_high=max(1.3, stdev(past)))
        # Six prices, counting only the YES probability once per binary market.
        for m in e["ladder"]:
            candles = json.loads(load(archive / "holdbook" / (m.market_id + ".json"), "archive"))
            bars = [b for b in candles if b["end_period_ts"] == int(e["entry"].timestamp())]
            if len(bars) != 1 or float(bars[0].get("volume") or 0) < CFG.WEATHER_CONTRACTS:
                continue
            a, b = (bars[0][k].get("close") for k in ("yes_ask", "yes_bid"))
            if a is None or b is None or not 0 < float(b) < float(a) < 1:
                continue
            mid = (float(a) + float(b)) / 2
            p = forecast.probability(m.low_f, m.high_f)
            values.append((p - mid, int(m.market_id == e["winner"]) - mid))
    w = sum(d * r for d, r in values) / sum(d * d for d, r in values)
    return len(values), min(1.0, max(0.0, w))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="Existing replay directory")
    args = parser.parse_args()
    n, w = weight(args.archive)
    output = {"calibration_count": n, "weather_weight": w, "midpoint_weight": 1 - w}
    import csv

    for label in ("primary", "extra"):
        path = args.out / label / "candidates.csv"
        if not path.exists():
            continue
        with path.open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        picks = {}
        for row in rows:
            row["win"] = int(row["win"])
            p = w * float(row["probability"]) + (1 - w) * float(row["mid"])
            row["blend"] = p
            edge = p - float(row["cost"]) / int(row["contracts"])
            if (
                edge >= CFG.WEATHER_MIN_EDGE_THRESHOLD
                and float(row["entry_price"]) <= CFG.WEATHER_MAX_ENTRY_PRICE
            ):
                key = row["event"]
                if key not in picks or picks[key][0] < edge:
                    picks[key] = (edge, row)
        output[label] = dict(**scores(rows, "blend"), qualified_events=len(picks))
    (args.out / "blend.json").write_text(json.dumps(output, indent=2), encoding="utf8")
    (args.out / "blend_inputs.json").write_text(json.dumps(HASHES, indent=2), encoding="utf8")
    print(json.dumps(output))


if __name__ == "__main__":
    main()

# Luis · Weather paper trading

The active strategy studies daily highs on five Kalshi markets. There is **no live order submission**. New accounts start paused. BTC scans, jobs and manual trades are disabled. The legacy BTC endpoints return HTTP 410. Old mixed-unit rows are preserved separately and never counted in weather results.

## Local setup

Use Python 3.12 and Node 20+. From the repository root, in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m unittest discover -s tests
.\.venv\Scripts\python -m uvicorn backend.api.main:app --host 127.0.0.1 --port 8000
```

In a second terminal run `cd frontend`, `npm ci` and `npm run dev`. Open the local Vite URL. The dashboard uses `http://localhost:8000` by default. Set `VITE_API_URL` for another backend and `FRONTEND_URL` for a non-local frontend origin. The controls are meant for local use. Protect them before exposing the service publicly.

No keys are needed. Use the defaults or copy `.env.example` to `.env`. Simulation cannot be turned into live trading by changing a flag. The scan button refreshes data. Entries require an active simulation and the first five minutes after **local noon** at the station. A paused account still reconciles open paper positions. Missing or unsupported data yields no position.

## Weather and trading rules

| Market | Station | Time zone |
|---|---|---|
| New York City | KNYC | America/New_York |
| Chicago | KMDW | America/Chicago |
| Miami | KMIA | America/New_York |
| Los Angeles | KLAX | America/Los_Angeles |
| Denver | KDEN | America/Denver |

* Validate The Weather Company primary and supplemental terms, event date, station, denomination and all six contiguous integer intervals. Reject any rule drift. Polymarket has separate contract and settlement adapters. Its simulation remains inactive pending a matching observation model and historical books.
* Take the mean hourly temperature from ECMWF IFS, GFS and ICON [previous-day runs](https://open-meteo.com/en/docs/previous-runs-api). Use a 24-hour local standard-time window. Allow six hours for publication. Use [IEM ASOS](https://mesonet.agron.iastate.edu/request/download.phtml) reports through 11:40 local, with the last report no more than 100 minutes old. Adjust the remaining peak by 60% of the latest observed error, retaining the day’s observed high before bias correction.
* Estimate the station mean residual and standard deviation (minimum 1.3°F) on finalized numeric labels only. Use Gaussian probability between half-degree boundaries. The profile in `backend/data/noon_profile.json` is frozen for reproducibility. Revalidate it on later seasons before relying on it.
* Buy at the selected side’s ask plus slippage. For NO the ask is one dollar less the YES bid. A ten-contract marketable order pays [Kalshi’s quadratic fee](https://kalshi.com/docs/kalshi-fee-schedule.pdf) at multiplier 1, rounded up to a full cent under the conservative [non-direct account convention](https://docs.kalshi.com/getting_started/fee_rounding). No rebates. Require net edge ≥8¢ and fill ≤70¢. Only the best qualifying side and bucket can open per city and day. No Kelly sizing.
* The ledger reserves cost and fee before new fills. Risk limits include outstanding reservations, the UTC daily realized loss limit, position count, and available cash. Reconcile by platform and exact market identifier on a confirmed binary payout. Ambiguous outcomes remain pending.

## Reproduce the historical study

The separate local evidence bundle includes `archive/` and `fresh/`. Raw archives are excluded from this Git branch. The input paths below assume both directories are next to the code directory.

```powershell
.\.venv\Scripts\python -m scripts.replay --archive ../archive --extra ../fresh --out ../recomputed
.\.venv\Scripts\python -m scripts.check_blend --archive ../archive --out ../recomputed
```

The first command trains 3 September–19 October 2026, using only labels finalized before 21 October UTC. It replays 22 October–17 December and optionally 18–22 December as a separate check. Required inputs are `km/{hist,}KXHIGH*.json`, `books/KXHIGH*_*.json`, `weather/KXHIGH*.json`, `asos4.csv`, and `fees_k.json`. The optional exploratory probability check also reads `holdbook/<ticker>.json`. It estimates a constrained weather weight using rolling forecasts and earlier settlements. It cannot change the paper strategy.

`trades.csv` is the primary one-cent scenario. See `coverage.csv`, `probabilities.csv`, `cities.csv`, `scenarios.csv` and `inputs.json` for exclusions, model scores, risk, fixed-order repricing, re-selection and source digests. YES-only, NO-only and both-side scenarios are alternatives. Never add them together. The replay uses the price at the end of the hour ending at local noon, with prior-hour volume as a liquidity proxy. The paper engine checks live displayed depth. Historical queue position, report revisions, exchange latency and fill quality are unknown. These are research simulations and do not establish profitability.

The older research and architecture notes describe earlier prototypes. The runtime above supersedes those descriptions.

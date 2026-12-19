# btc-vol-lab

Forecasting short-horizon realized volatility of the Binance BTCUSDT perpetual future, using order-book
microstructure and trade-flow features, and testing whether better forecasts survive costs in a
volatility-targeting strategy.

The project has two parts:

1. **A self-built 24/7 market-data recorder** running on two spare Android phones, with nightly sync,
   compaction and a cross-device merge. This part is complete and has been recording since 19 Nov 2026.
2. **A forecasting study** comparing a HAR-RV baseline with LightGBM under purged walk-forward evaluation.
   Baseline runs on historical exchange data are done; adding the self-recorded order-book features is in progress.

## Why phones?

The first recorder ran on a free Oracle Cloud instance, but its US region is blocked by Binance's futures API
(HTTP 451). Running it on my home PC was unreliable (network drops, and the process stopped once without notice).
Two spare Android phones turned out to be the cheapest reliable option: each runs the same Python recorder
under Termux, and they sit on **different WiFi networks**, so one network or device failure cannot stop both.

## Architecture

```
 Binance futures websocket (depth20@100ms, aggTrade)
        |                         |
   Phone 1 (Termux)          Phone 2 (Termux)          recorder/record.py: 1 s top-10 book snapshots
   home WiFi                 other WiFi                + every aggregate trade -> Parquet every 10 min
   runit service,            runit service,            reconnect with backoff, stall watchdog,
   Termux:Boot autostart     Termux:Boot autostart     hourly clock-offset probes vs Binance server time
        |                         |
   SSH over LAN              SSH over Tailscale
        \_________________________/
                     |
      Windows PC, scheduled 04:00 / 04:30      scripts/sync_phone.ps1: pull new files, verify sizes,
                     |                         delete on phone, retry, catch up on missed days
      scripts/compact_phone.py                 minute files -> one Parquet file per day and kind
                     |
      scripts/merge_phones.py                  union of both phones, dedup on Binance aggregate-trade id
                     |                         (trades) and exchange event time (book), clock correction
      vollab/ + run.py                         bars, features, models, walk-forward evaluation, backtest
```

## Data quality (19 Nov to 18 Dec 2026)

| | |
|---|---|
| Days recorded | 30 (20 with both phones, 10 with one phone) |
| Aggregate trades per day | median about 2.7 million, up to 12.8 million on volatile days |
| Book snapshots | about 86,000 per phone per day (1 per second) |
| Completeness check | Binance aggregate-trade ids are consecutive, so any missing id is a lost message |
| Two-phone days with **no missing trade id** | 19 of 20 |
| Largest single fill by phone 2 | 123,282 trades on 10 Dec that phone 1 had missed |
| Worst day | 5 Dec (one phone only, during a 3 to 5x volume spike): 4.8 % of trades lost |

The only material losses happened while one phone was offline, which is the case the second phone exists for.
Trade ids were added to the recorder on 25 Nov; earlier days can only be checked for time gaps.

## Forecasting: first results

Hourly bars from historical 1-minute klines, main run Nov 2023 to Oct 2026, development split only
(the final 20 % is held out and not yet evaluated). QLIKE is the standard volatility-forecast loss; lower is better.

| Horizon | Model | QLIKE | vs HAR | R² (log RV) |
|---|---|---|---|---|
| next hour | random walk | 0.369 | +30.2 % | 0.634 |
| next hour | HAR-RV | 0.283 | | 0.683 |
| next hour | LightGBM | **0.248** | **-12.2 %** | **0.725** |
| next 24 h | HAR-RV | **0.225** | | **0.485** |
| next 24 h | LightGBM | 0.242 | +7.6 % | 0.470 |

LightGBM beats HAR for the next hour but not for the next day, where HAR stays a hard baseline.
Next steps: add trade-flow, funding and open-interest features from Binance archives, then measure the
incremental value of the self-recorded order-book features (`gbm` vs `gbm_nobook` on the recorded period),
and finally run the held-out evaluation once.

## Guarding against self-deception

- **Held-out set**: the last 20 % of data is excluded from all development runs (`--final` runs it once).
- **Purged walk-forward**: `horizon` training rows before each test block are dropped to avoid target overlap.
- **No look-ahead test**: `tests/test_pipeline.py::test_no_lookahead` perturbs future data and checks that
  past features do not change.
- **Recording gaps**: returns spanning a recording gap are excluded from realized volatility; bars with less
  than 80 % coverage are dropped.
- **Device clocks**: phone clocks drift (about 0.1 s per day); hourly probes against Binance server time are
  used to convert receive times to exchange time.

## Repository layout

```
recorder/record.py          websocket recorder (book snapshots + aggregate trades -> Parquet)
scripts/phone*/             Bash setup and check scripts run on the phones over SSH (.cmd wrappers)
scripts/sync_phone.ps1      nightly pull, verify, delete-on-phone, compaction
scripts/compact_phone.py    minute files -> daily files
scripts/merge_phones.py     merge and deduplicate the two phones
scripts/clock_offset.py     device clock offset curve
scripts/download_klines.py  historical 1-minute klines
vollab/                     bars, historical archives, models (RW, HAR-RV, LightGBM), backtest
run.py                      command-line entry point
tests/                      pipeline tests incl. look-ahead check and a fake-exchange recorder test
deploy/                     original systemd deployment for a Linux server (unused, see above)
```

## Running it

```bash
pip install -r requirements.txt
python -m pytest -q tests
python scripts/download_klines.py --start 2023-11 --end 2026-10
python run.py bars-klines --bar 1h --out data/bars_1h.parquet
python run.py evaluate --bars data/bars_1h.parquet --windows 1,24,168               # next hour
python run.py evaluate --bars data/bars_1h.parquet --windows 1,24,168 --horizon 24  # next day
```

Phone hosts and users are read from `scripts/phones.local.json` and `scripts/phones.local.cmd`, which are not
committed; copy the `phones.example.*` files and fill them in. Recorded data is not included in the repository.

A longer development log in Chinese is in [README.zh.md](README.zh.md).

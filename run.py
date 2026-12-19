"""CLI for the volatility pipeline. See README.md for the workflow."""
import argparse
from pathlib import Path

import pandas as pd

from vollab import backtest, bars, hist, models

pd.set_option("display.width", 160, "display.float_format", "{:.4f}".format)


def _save(df, path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path)
    print(f"wrote {path}  ({len(df)} rows, {df.index[0]} -> {df.index[-1]})")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("bars-raw", help="recorder output -> bars")
    a.add_argument("--data", default="data/raw"); a.add_argument("--bar", default="5min")
    a.add_argument("--out", default="data/bars_5min.parquet")
    a = sub.add_parser("bars-klines", help="Binance 1m kline csv -> bars")
    a.add_argument("--dir", default="data/klines"); a.add_argument("--bar", default="1h")
    a.add_argument("--out", default="data/bars_1h.parquet")
    a = sub.add_parser("hist", help="Binance archives (aggTrades, funding, OI) -> bars")
    a.add_argument("--start", required=True, help="YYYY-MM"); a.add_argument("--end", required=True, help="YYYY-MM")
    a.add_argument("--bar", default="5min"); a.add_argument("--symbol", default="BTCUSDT")
    a.add_argument("--cache", default="data/hist"); a.add_argument("--out", default="data/bars_hist_5min.parquet")
    a = sub.add_parser("combine", help="recorder bars + history-only columns")
    a.add_argument("--raw-bars", default="data/bars_5min.parquet"); a.add_argument("--hist", default="data/bars_hist_5min.parquet")
    a.add_argument("--out", default="data/bars_combined_5min.parquet")
    a = sub.add_parser("evaluate", help="RW vs HAR vs LightGBM")
    a.add_argument("--bars", required=True); a.add_argument("--horizon", type=int, default=1)
    a.add_argument("--windows", default="1,12,288", help="HAR windows in bars (short,mid,long)")
    a.add_argument("--holdout", type=float, default=0.2)
    a.add_argument("--final", action="store_true", help="score the untouched holdout (do once!)")
    a.add_argument("--out", default="results")
    a = sub.add_parser("backtest", help="vol-targeting backtest from saved forecasts")
    a.add_argument("--bars", required=True); a.add_argument("--pred", required=True)
    a.add_argument("--model", default="har"); a.add_argument("--horizon", type=int, default=1)
    a.add_argument("--target", type=float, default=0.4); a.add_argument("--max-lev", type=float, default=2.0)
    a.add_argument("--cost-bps", type=float, default=5.0)
    args = p.parse_args()

    if args.cmd == "bars-raw":
        _save(bars.bars_from_raw(args.data, args.bar), args.out)
    elif args.cmd == "bars-klines":
        _save(bars.bars_from_klines(args.dir, args.bar), args.out)
    elif args.cmd == "hist":
        _save(hist.build(args.start, args.end, args.bar, args.symbol, args.cache), args.out)
    elif args.cmd == "combine":
        _save(hist.combine(pd.read_parquet(args.raw_bars), pd.read_parquet(args.hist)), args.out)
    elif args.cmd == "evaluate":
        windows = tuple(int(x) for x in args.windows.split(","))
        met, pred = models.evaluate(pd.read_parquet(args.bars), args.horizon, windows,
                                    args.holdout, args.final)
        tag = f"h{args.horizon}_{'holdout' if args.final else 'dev'}"
        print(f"\n{tag}: {met.attrs['n_test']} forecasts, {met.attrs['test_start']} -> {met.attrs['test_end']}")
        print(met)
        Path(args.out).mkdir(parents=True, exist_ok=True)
        met.to_csv(f"{args.out}/metrics_{tag}.csv")
        _save(pred, f"{args.out}/pred_{tag}.parquet")
    elif args.cmd == "backtest":
        pred = pd.read_parquet(args.pred)
        res = backtest.vol_target(pd.read_parquet(args.bars), pred[f"{args.model}_rv"], args.horizon,
                                  args.target, args.max_lev, args.cost_bps)
        print(res)


if __name__ == "__main__":
    main()

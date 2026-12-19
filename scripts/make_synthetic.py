"""Write fake recorder output (stochastic-volatility price, vol-dependent spread/depth)
so the pipeline can be tested without market data. NOT for research conclusions."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd


def make(out, days=4, levels=10, seed=0, start="2026-11-01"):
    rng = np.random.default_rng(seed)
    n = days * 86400
    m = n // 60
    lv = np.zeros(m)
    eps = rng.normal(0, 0.05, m)
    for i in range(1, m):
        lv[i] = 0.995 * lv[i - 1] + eps[i]
    lv += 0.4 * np.sin(2 * np.pi * np.arange(m) / 1440)
    rel = np.exp(np.repeat(lv, 60))               # vol relative to base
    r = 1.07e-4 * rel * rng.standard_normal(n)    # ~60% annualised base
    mid = np.round(70000 * np.exp(np.cumsum(r)), 1)
    ts = (pd.Timestamp(start, tz="UTC").value // 10**6) + np.arange(n) * 1000
    half = 0.05 * (1 + np.floor(2 * rel * rng.random(n)))
    book = {"ts": ts, "event_ts": ts - 20}
    for side, sgn in (("bid", -1), ("ask", 1)):
        for i in range(levels):
            book[f"{side}_px_{i}"] = mid + sgn * (half + 0.1 * i)
            book[f"{side}_sz_{i}"] = rng.exponential(5 / rel) + 0.001
    book = pd.DataFrame(book)
    cnt = rng.poisson(2 * rel)
    idx = np.repeat(np.arange(n), cnt)
    trades = pd.DataFrame({"ts": ts[idx] + rng.integers(0, 1000, len(idx)), "price": mid[idx],
                           "qty": rng.exponential(0.05, len(idx)),
                           "is_buyer_maker": rng.random(len(idx)) < 0.5}).sort_values("ts")
    for kind, df in (("book", book), ("trades", trades)):
        day = pd.to_datetime(df["ts"], unit="ms").dt.strftime("%Y-%m-%d")
        for d, part in df.groupby(day):
            p = Path(out, kind, f"date={d}")
            p.mkdir(parents=True, exist_ok=True)
            part.to_parquet(p / f"{kind}-{part['ts'].iloc[0]}.parquet", index=False)
    return mid, ts


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--out", default="data/synthetic"); a.add_argument("--days", type=int, default=4)
    args = a.parse_args()
    make(args.out, args.days)
    print("wrote", args.out)

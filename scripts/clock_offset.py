"""How far the phone's clock was ahead of Binance, every 10 minutes since recording began.

Inputs, both from the recorder's own data under --data:
  1. trades recv_ts - event_ts. Its lower envelope (1% quantile per 10 min) equals
     clock offset + minimum network latency. That latency floor barely moves, so the
     envelope tracks changes of the offset to about 1 ms, all the way back to day one.
  2. clock probes (*/clock, recorded since 2026-11-25): direct measurements against
     Binance serverTime. They fix the absolute level: floor = median(envelope - probe).
     Without probes, pass --latency-floor (ms) instead.

Output CSV, one row per 10 minutes:
  t_ms        bucket midpoint, ms since epoch (exchange time; local differs by < 1 s)
  t_utc       the same as text
  envelope_ms 1% quantile of recv_ts - event_ts
  offset_ms   phone clock minus Binance clock (positive = phone fast): envelope_ms - floor,
              after a 50-minute rolling median that removes short congestion bumps
              (never across a clock step)
  n_trades    trades in the bucket (envelopes from fewer than 200 are flagged unreliable)

Exchange time of phone-local timestamps x (book.ts, recv_ts), as int ms:
  x - np.interp(x, curve.t_ms, curve.offset_ms)
(using local x on the t_ms axis is fine: the offset changes ~0.1 ms per second)

Usage:
  python scripts/clock_offset.py --data data --out data/clock_offset_phone.csv
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

BUCKET = "10min"
MIN_TRADES = 200
STEP_MS = 50  # consecutive envelopes further apart than this = the clock was stepped


def day_files(data, kind):
    """One file set per UTC day: the merged daily file if it exists, else the raw files."""
    days = {}
    for d in sorted((data / "raw_phone" / kind).glob("date=*")):
        days[d.name] = sorted(d.glob("*.parquet"))
    for d in sorted((data / "phone_daily" / kind).glob("date=*")):
        days[d.name] = sorted(d.glob("*.parquet"))
    return [f for name in sorted(days) for f in days[name]]


def load(files, cols):
    parts = [pq.read_table(f, columns=cols).to_pandas() for f in files]
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=cols)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", type=Path, default=Path("data"))
    ap.add_argument("--out", type=Path, default=Path("data/clock_offset_phone.csv"))
    ap.add_argument("--latency-floor", type=float, help="ms; overrides the probe calibration")
    a = ap.parse_args()

    tr = load(day_files(a.data, "trades"), ["event_ts", "recv_ts"]).dropna().astype("int64")
    d = tr.recv_ts - tr.event_ts
    t = pd.to_datetime(tr.event_ts, unit="ms").dt.floor(BUCKET)
    g = d.groupby(t)
    env = pd.DataFrame({"envelope_ms": g.quantile(0.01), "n_trades": g.size()})
    env.index = env.index + pd.Timedelta(BUCKET) / 2
    env["t_ms"] = env.index.as_unit("ms").asi8
    print(f"trades: {len(tr):,} rows, {env.index[0]} .. {env.index[-1]}, {len(env)} buckets")

    jumps = env.envelope_ms.diff()
    for ts, j in jumps[jumps.abs() > STEP_MS].items():
        print(f"clock step of {j:+.0f} ms around {ts} UTC")
    segment = (jumps.abs() > STEP_MS).cumsum()
    smooth = env.envelope_ms.groupby(segment).transform(
        lambda x: x.rolling(5, center=True, min_periods=1).median())

    if a.latency_floor is not None:
        floor, how = a.latency_floor, "given"
    else:
        probes = load(day_files(a.data, "clock"), ["ts", "offset_ms", "rtt_ms"])
        if probes.empty:
            raise SystemExit("no clock probes under --data yet; pass --latency-floor")
        good = env[env.n_trades >= MIN_TRADES]
        env_at = np.interp(probes.ts, good.t_ms, smooth[good.index], left=np.nan, right=np.nan)
        probes["floor"] = env_at - probes.offset_ms
        probes = probes.dropna()
        probes = probes[probes.rtt_ms <= probes.rtt_ms.quantile(0.5)]  # the cleanest half
        if probes.empty:
            raise SystemExit("no clock probe falls inside the recorded trades; pass --latency-floor")
        floor = float(probes.floor.median())
        how = f"median of {len(probes)} probes, spread {probes.floor.min():.0f}..{probes.floor.max():.0f} ms"
    print(f"latency floor {floor:.1f} ms ({how})")

    env["offset_ms"] = (smooth - floor).round(1)
    env["t_utc"] = env.index.strftime("%Y-%m-%d %H:%M:%S")
    env.loc[env.n_trades < MIN_TRADES, "offset_ms"] = np.nan
    out = env[["t_ms", "t_utc", "envelope_ms", "offset_ms", "n_trades"]]
    out.to_csv(a.out, index=False)

    last = out.dropna().iloc[-1]
    day = out.dropna()
    day = day[day.t_ms >= last.t_ms - 86_400_000]
    rate = np.polyfit((day.t_ms - day.t_ms.iloc[0]) / 86_400_000, day.offset_ms, 1)[0]
    print(f"offset at {last.t_utc} UTC: {last.offset_ms:+.0f} ms; last 24 h drift {rate:+.0f} ms/day")
    print(f"wrote {a.out} ({len(out)} rows)")


if __name__ == "__main__":
    main()

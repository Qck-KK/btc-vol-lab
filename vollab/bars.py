"""Turn raw recorder output or Binance 1m klines into fixed-frequency bars.

Every bar frame has a UTC DatetimeIndex (bar start) and at least:
  rv  - realized variance inside the bar (sum of squared log returns)
  ret - log return over the bar
plus whatever features the source can provide.
"""
from pathlib import Path

import numpy as np
import pandas as pd

KLINE_COLS = ["open_time", "open", "high", "low", "close", "volume", "close_time",
              "quote_volume", "count", "taker_buy_volume", "taker_buy_quote_volume", "ignore"]


def load_raw(data_dir, kind):
    files = sorted(Path(data_dir, kind).glob("date=*/*.parquet"))
    if not files:
        raise FileNotFoundError(f"no {kind} parquet files under {data_dir}")
    df = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)
    df = df.drop_duplicates("ts" if kind == "book" else None).sort_values("ts")
    df.index = pd.to_datetime(df["ts"], unit="ms", utc=True)
    return df


def bars_from_raw(data_dir, bar="5min", levels=5, min_cov=0.8, max_gap_s=5):
    book = load_raw(data_dir, "book")
    levels = min(levels, sum(c.startswith("bid_px_") for c in book.columns))
    bp, bs, ap, as_ = (book[f"{k}_0"] for k in ("bid_px", "bid_sz", "ask_px", "ask_sz"))
    mid = (bp + ap) / 2
    f = pd.DataFrame(index=book.index)
    r = np.log(mid).diff()
    gap = book.index.to_series().diff().dt.total_seconds()
    f["r"] = r.where(gap <= max_gap_s)  # do not count jumps across recording gaps
    f["r2"] = f["r"] ** 2
    f["spread_bps"] = (ap - bp) / mid * 1e4
    f["depth_bid"] = sum(book[f"bid_px_{i}"] * book[f"bid_sz_{i}"] for i in range(levels))
    f["depth_ask"] = sum(book[f"ask_px_{i}"] * book[f"ask_sz_{i}"] for i in range(levels))
    f["imb_l1"] = (bs - as_) / (bs + as_)
    f["imb_top"] = (f["depth_bid"] - f["depth_ask"]) / (f["depth_bid"] + f["depth_ask"])
    # Order-flow imbalance at L1 (Cont, Kukanov & Stoikov 2014), on 1s snapshots.
    pbp, pbs, pap, pas = bp.shift(), bs.shift(), ap.shift(), as_.shift()
    ofi = (bp >= pbp) * bs - (bp <= pbp) * pbs - (ap <= pap) * as_ + (ap >= pap) * pas
    f["ofi"] = (ofi / (bs + as_).rolling(60, min_periods=1).mean()).where(gap <= max_gap_s)

    g = f.resample(bar)
    bars = pd.DataFrame({
        "rv": g["r2"].sum(), "ret": g["r"].sum(), "n_snap": g["r"].count(),
        "spread_bps": g["spread_bps"].mean(),
        "depth_bid": g["depth_bid"].mean(), "depth_ask": g["depth_ask"].mean(),
        "imb_l1": g["imb_l1"].mean(), "imb_top": g["imb_top"].mean(),
        "ofi": g["ofi"].sum(), "ofi_abs": g["ofi"].apply(lambda x: x.abs().sum()),
    })
    step = gap.median()
    bars["cov"] = bars.pop("n_snap") / (pd.Timedelta(bar).total_seconds() / step)

    try:
        tr = load_raw(data_dir, "trades")
        buy = tr["qty"].where(~tr["is_buyer_maker"], 0.0)  # taker is the buyer
        t = pd.DataFrame({"volume": tr["qty"], "buy": buy}).resample(bar).sum()
        t["n_trades"] = tr["qty"].resample(bar).count()
        t["tfi"] = ((2 * t["buy"] - t["volume"]) / t["volume"]).fillna(0.0)
        bars = bars.join(t.drop(columns="buy"), how="left").fillna({"volume": 0, "n_trades": 0, "tfi": 0})
    except FileNotFoundError:
        pass
    bars.index = bars.index.as_unit("ns")
    return bars[bars["cov"] >= min_cov].drop(columns="cov")


def load_klines(kline_dir):
    files = sorted(Path(kline_dir).glob("*.csv"))
    if not files:
        raise FileNotFoundError(f"no kline csv files under {kline_dir}")
    parts = []
    for fp in files:
        d = pd.read_csv(fp, header=None, names=KLINE_COLS, dtype=str)
        d = d[d["open_time"].str.isdigit()]  # some archives ship a header row
        parts.append(d.astype(float))
    k = pd.concat(parts, ignore_index=True).drop_duplicates("open_time").sort_values("open_time")
    unit = "us" if k["open_time"].iloc[0] > 1e14 else "ms"
    k.index = pd.to_datetime(k["open_time"].astype("int64"), unit=unit, utc=True)
    return k


def bars_from_klines(kline_dir, bar="1h", min_cov=0.9):
    k = load_klines(kline_dir)
    r = np.log(k["close"]).diff()
    gap = k.index.to_series().diff().dt.total_seconds()
    r = r.where(gap <= 60)
    g = pd.DataFrame({"r": r, "r2": r ** 2, "volume": k["volume"], "n_trades": k["count"],
                      "buy": k["taker_buy_volume"],
                      "pk": np.log(k["high"] / k["low"]) ** 2 / (4 * np.log(2))}).resample(bar)
    bars = pd.DataFrame({"rv": g["r2"].sum(), "ret": g["r"].sum(), "n": g["r"].count(),
                         "volume": g["volume"].sum(), "n_trades": g["n_trades"].sum(),
                         "buy": g["buy"].sum(), "parkinson": g["pk"].sum()})
    bars["tfi"] = ((2 * bars.pop("buy") - bars["volume"]) / bars["volume"]).fillna(0.0)
    cov = bars.pop("n") / (pd.Timedelta(bar).total_seconds() / 60)
    bars.index = bars.index.as_unit("ns")
    return bars[cov >= min_cov]

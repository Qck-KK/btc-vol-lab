"""Long-history bars from Binance public archives (data.binance.vision, USDT-M futures):
aggTrades -> rv / volume / trade-flow, fundingRate -> funding, metrics -> open interest & ratios.

Raw archives are streamed, reduced to bars and deleted; only small bar files are cached,
so re-runs are cheap. Set BINANCE_VISION to point at a mirror (or file:// dir in tests).
"""
import json
import os
import shutil
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

AGG = ["agg_trade_id", "price", "quantity", "first_trade_id", "last_trade_id", "transact_time", "is_buyer_maker"]
FUND = ["calc_time", "funding_interval_hours", "last_funding_rate"]
MET = ["create_time", "symbol", "sum_open_interest", "sum_open_interest_value",
       "count_toptrader_long_short_ratio", "sum_toptrader_long_short_ratio",
       "count_long_short_ratio", "sum_taker_long_short_vol_ratio"]
# Per binance-public-data issue #491: daily metrics files dated on/after this day label a
# snapshot with the START of its 5-minute period (value observed at label + 5min); earlier
# files label it with the time it was observed. Getting this wrong leaks 5 minutes of future.
METRICS_RELABEL = pd.Timestamp("2026-06-25", tz="UTC")
HIST_ONLY = ["big_share", "funding", "funding_paid", "oi_chg", "ls_ratio", "top_ls_ratio"]


def _base():
    return os.getenv("BINANCE_VISION", "https://data.binance.vision/data/futures/um").rstrip("/")


def _download(url):
    """Download to a temp file; return its path, or None if the archive does not exist."""
    tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    try:
        with urllib.request.urlopen(url, timeout=300) as r:
            shutil.copyfileobj(r, tmp)
        tmp.close()
        return tmp.name
    except urllib.error.URLError as e:
        tmp.close()
        os.unlink(tmp.name)
        if getattr(e, "code", None) == 404 or url.startswith("file:"):
            return None
        raise


def _read(path, names, **kw):
    zf = zipfile.ZipFile(path)
    name = zf.namelist()[0]
    with zf.open(name) as f:
        has_header = f.readline()[:1].isalpha()
    return pd.read_csv(zf.open(name), header=None, names=names, skiprows=int(has_header), **kw)


def _reduce_trades(path, big_usd):
    """aggTrades csv -> one row per traded second (last price and volume sums)."""
    parts = []
    cols = ["price", "quantity", "transact_time", "is_buyer_maker"]
    for ch in _read(path, AGG, usecols=cols, chunksize=2_000_000):
        t = ch["transact_time"].to_numpy()
        if t[0] > 1e14:  # microseconds
            t = t // 1000
        maker = ch["is_buyer_maker"].astype(str).str.lower().eq("true").to_numpy()
        q, p = ch["quantity"].to_numpy(float), ch["price"].to_numpy(float)
        df = pd.DataFrame({"sec": t // 1000, "price": p, "volume": q, "buy": q * ~maker,
                           "big": q * (p * q >= big_usd), "n_trades": 1})
        parts.append(df.groupby("sec", sort=True).agg(
            price=("price", "last"), volume=("volume", "sum"), buy=("buy", "sum"),
            big=("big", "sum"), n_trades=("n_trades", "sum")))
    s = pd.concat(parts)
    return s.groupby(level=0, sort=True).agg(
        {"price": "last", "volume": "sum", "buy": "sum", "big": "sum", "n_trades": "sum"})


def _sec_to_bars(s, bar):
    r = np.log(s["price"]).diff()
    df = pd.DataFrame({"rv": r ** 2, "ret": r, "volume": s["volume"], "buy": s["buy"],
                       "big": s["big"], "n_trades": s["n_trades"]})
    df.index = pd.to_datetime(s.index, unit="s", utc=True)
    b = df.resample(bar).sum()
    b["tfi"] = ((2 * b.pop("buy") - b["volume"]) / b["volume"]).fillna(0.0)
    b["big_share"] = (b.pop("big") / b["volume"]).fillna(0.0)
    return b


def _trade_bars(symbol, period, kind, bar, big_usd, cache):
    cp = Path(cache, f"trades_{bar}", f"{symbol}-{period}.parquet")
    if cp.exists():
        return pd.read_parquet(cp)
    z = _download(f"{_base()}/{kind}/aggTrades/{symbol}/{symbol}-aggTrades-{period}.zip")
    if z is None:
        return None
    try:
        b = _sec_to_bars(_reduce_trades(z, big_usd), bar)
    finally:
        os.unlink(z)
    cp.parent.mkdir(parents=True, exist_ok=True)
    b.to_parquet(cp)
    return b


def _funding(symbol, months, log):
    parts = []
    for m in months:
        z = _download(f"{_base()}/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{m}.zip")
        if z is None:
            continue
        d = _read(z, FUND)
        os.unlink(z)
        parts.append(pd.Series(d["last_funding_rate"].to_numpy(float),
                               index=pd.to_datetime(d["calc_time"], unit="ms", utc=True)))
    f = pd.concat(parts).sort_index() if parts else pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
    if _base().startswith("https"):  # best effort: recent settlements not yet in the archive
        try:
            start = int(f.index[-1].timestamp() * 1000) + 1 if len(f) else 0
            url = f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={symbol}&startTime={start}&limit=1000"
            with urllib.request.urlopen(url, timeout=30) as r:
                rows = json.load(r)
            if rows:
                f = pd.concat([f, pd.Series([float(x["fundingRate"]) for x in rows],
                                            index=pd.to_datetime([x["fundingTime"] for x in rows], unit="ms", utc=True))])
        except Exception as e:  # noqa: BLE001
            log(f"funding REST top-up skipped: {e!r}")
    return f[~f.index.duplicated()].sort_index()


def _metrics_day(symbol, day, cache):
    cp = Path(cache, "metrics", f"{symbol}-{day:%Y-%m-%d}.parquet")
    if cp.exists():
        return pd.read_parquet(cp)
    z = _download(f"{_base()}/daily/metrics/{symbol}/{symbol}-metrics-{day:%Y-%m-%d}.zip")
    if z is None:
        return None
    d = _read(z, MET)
    os.unlink(z)
    ct = d["create_time"]
    t = pd.to_datetime(ct, unit="ms", utc=True) if pd.api.types.is_numeric_dtype(ct) else pd.to_datetime(ct, utc=True)
    if day >= METRICS_RELABEL:
        t = t + pd.Timedelta("5min")
    out = pd.DataFrame({"oi": d["sum_open_interest"].to_numpy(float),
                        "ls_ratio": d["count_long_short_ratio"].to_numpy(float),
                        "top_ls_ratio": d["sum_toptrader_long_short_ratio"].to_numpy(float)},
                       index=pd.DatetimeIndex(t, name="known_at"))
    cp.parent.mkdir(parents=True, exist_ok=True)
    out.to_parquet(cp)
    return out


def build(start, end, bar="5min", symbol="BTCUSDT", cache="data/hist", big_usd=1e5, log=print):
    """start/end: 'YYYY-MM' inclusive. Months without a monthly archive fall back to daily files."""
    today = pd.Timestamp.now(tz="UTC").normalize()
    months = [str(m) for m in pd.period_range(start, end, freq="M")]
    days = [d for d in pd.date_range(f"{start}-01", pd.Period(end, "M").end_time.normalize(), freq="D", tz="UTC")
            if d < today]
    parts = []
    for m in months:
        b = _trade_bars(symbol, m, "monthly", bar, big_usd, cache)
        if b is not None:
            parts.append(b)
            log(f"trades {m}: {len(b)} bars")
            continue
        got = 0
        for d in (d for d in days if f"{d:%Y-%m}" == m):
            b = _trade_bars(symbol, f"{d:%Y-%m-%d}", "daily", bar, big_usd, cache)
            if b is not None:
                parts.append(b)
                got += 1
        log(f"trades {m}: no monthly archive, {got} daily files")
    if not parts:
        raise RuntimeError("no aggTrades archives found for the requested range")
    bars = pd.concat(parts).sort_index()
    bars = bars[~bars.index.duplicated()]

    f = _funding(symbol, months, log)
    paid = f.groupby(f.index.floor(bar)).sum()
    bars["funding_paid"] = paid.reindex(bars.index).fillna(0.0)  # charged to a long held into this bar
    bars["funding"] = paid.reindex(bars.index).ffill()           # last settled rate, known by bar end
    log(f"funding: {len(f)} settlements")

    met = [x for x in (_metrics_day(symbol, d, cache) for d in days) if x is not None]
    if met:
        met = pd.concat(met).sort_index()
        met = met[~met.index.duplicated(keep="last")]
        # a snapshot observed at T is known at the end of the bar that contains (T - 1ms)
        g = met.groupby((met.index - pd.Timedelta("1ms")).floor(bar)).last().reindex(bars.index)
        bars["oi_chg"] = np.log(g["oi"]).diff()
        bars["ls_ratio"], bars["top_ls_ratio"] = g["ls_ratio"], g["top_ls_ratio"]
    log(f"metrics: {len(met)} snapshots")
    bars.index = bars.index.as_unit("ns")
    return bars


def combine(raw_bars, hist_bars):
    """Recorder bars (with order-book features) + history-only columns for the same timestamps."""
    f1, f2 = (b.index.to_series().diff().median() for b in (raw_bars, hist_bars))
    if f1 != f2:
        raise ValueError(f"bar sizes differ: recorder {f1} vs history {f2}")
    extra = [c for c in HIST_ONLY if c in hist_bars.columns and c not in raw_bars.columns]
    out = raw_bars.join(hist_bars[extra], how="left")
    if "funding_paid" in out:
        out["funding_paid"] = out["funding_paid"].fillna(0.0)
    return out

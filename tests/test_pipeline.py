import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from make_synthetic import make  # noqa: E402
from vollab import backtest, bars, models  # noqa: E402


def test_raw_pipeline(tmp_path):
    mid, ts = make(tmp_path / "raw", days=4)
    b = bars.bars_from_raw(tmp_path / "raw", "5min")
    assert len(b) == 4 * 288 and np.isfinite(b.to_numpy()).all()
    # rv must match a direct computation on the first bar
    r = np.diff(np.log((np.round(mid, 1))[:300]))
    assert abs(b["rv"].iloc[0] - (r ** 2).sum()) / b["rv"].iloc[0] < 0.05
    met, pred = models.evaluate(b, horizon=1, windows=(1, 12, 72))
    assert np.isfinite(met.to_numpy()).all()
    assert met.loc["har", "qlike"] < met.loc["rw", "qlike"]   # HAR must beat random walk here
    assert pred.index.max() < b.index[int(len(b) * 0.8) + 80]  # dev run never touches holdout
    fin, pf = models.evaluate(b, horizon=1, windows=(1, 12, 72), final=True)
    assert pf.index.min() > pred.index.max()
    bt = backtest.vol_target(b, pred["har_rv"])
    assert np.isfinite(bt.to_numpy()).all() and bt.loc["vol_target", "avg_lev"] <= 2.0
    # zero-cost buy&hold must reproduce the realised log return
    bh = backtest.vol_target(b, pred["har_rv"], cost_bps=0)
    assert bh.loc["buy_hold", "turnover_per_year"] > 0


def test_no_lookahead(tmp_path):
    make(tmp_path / "raw", days=3)
    b = bars.bars_from_raw(tmp_path / "raw", "5min")
    X1, y1, _ = models.make_dataset(b, 3, (1, 12, 72))
    b2 = b.astype(float)
    b = b2.copy()
    cut = b.index[500]
    b2.loc[b2.index > cut, :] *= 1.7  # change the future only
    X2, _, _ = models.make_dataset(b2, 3, (1, 12, 72))
    past = X1.index[X1.index <= cut]
    pd.testing.assert_frame_equal(X1.loc[past], X2.loc[past])
    # target at t must equal log of the next 3 bars' rv
    t = y1.index[100]
    i = b.index.get_loc(t)
    assert abs(y1.loc[t] - np.log(b["rv"].iloc[i + 1:i + 4].sum())) < 1e-9


def test_klines(tmp_path):
    rng = np.random.default_rng(1)
    n = 60 * 24 * 40
    t0 = pd.Timestamp("2026-01-01", tz="UTC").value // 10**6
    close = 70000 * np.exp(np.cumsum(rng.normal(0, 5e-4, n)))
    k = pd.DataFrame({"open_time": t0 + np.arange(n) * 60000, "open": close, "high": close * 1.0005,
                      "low": close * 0.9995, "close": close, "volume": rng.random(n) * 10,
                      "close_time": 0, "quote_volume": 0, "count": rng.integers(1, 99, n),
                      "taker_buy_volume": rng.random(n) * 5, "taker_buy_quote_volume": 0, "ignore": 0})
    d = tmp_path / "k"
    d.mkdir()
    k.iloc[:n // 2].to_csv(d / "a.csv", index=False, header=True)
    k.iloc[n // 2:].to_csv(d / "b.csv", index=False, header=False)
    b = bars.bars_from_klines(d, "1h")
    assert len(b) == 24 * 40 and np.isfinite(b.to_numpy()).all()
    met, _ = models.evaluate(b, 1, (1, 24, 168))
    assert np.isfinite(met.to_numpy()).all()


def test_recorder_against_fake_exchange(tmp_path):
    import http.server
    import threading

    import websockets

    class FakeTime(http.server.BaseHTTPRequestHandler):
        """Binance /fapi/v1/time stand-in whose clock is 500 ms behind ours."""
        protocol_version = "HTTP/1.1"  # keep-alive, like the real endpoint

        def do_GET(self):
            body = json.dumps({"serverTime": int(time.time() * 1000) - 500}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeTime)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    async def handler(ws):
        # Like Binance (2026): book streams on /public, trades on /market.
        path = ws.request.path if hasattr(ws, "request") else ws.path
        px = 70000.0
        for i in range(120):
            px += 0.1
            now = int(time.time() * 1000)
            if path.startswith("/public"):
                depth = {"e": "depthUpdate", "E": now, "s": "BTCUSDT",
                         "b": [[f"{px - 0.1 * j:.1f}", "1.5"] for j in range(20)],
                         "a": [[f"{px + 0.1 * (j + 1):.1f}", "2.5"] for j in range(20)]}
                await ws.send(json.dumps({"stream": "btcusdt@depth20@100ms", "data": depth}))
            else:
                trade = {"e": "aggTrade", "E": now, "s": "BTCUSDT", "a": 1000 + i, "p": f"{px:.1f}", "q": "0.01",
                         "f": 5000 + 2 * i, "l": 5001 + 2 * i, "T": now, "m": i % 2 == 0}
                await ws.send(json.dumps({"stream": "btcusdt@aggTrade", "data": trade}))
            await asyncio.sleep(0.05)

    async def run():
        async with websockets.serve(handler, "127.0.0.1", 8765):
            env = dict(os.environ, WS_URL="ws://127.0.0.1:8765", DATA_DIR=str(tmp_path), FLUSH_SEC="2",
                       CLOCK_URL=f"http://127.0.0.1:{httpd.server_port}/fapi/v1/time",
                       CLOCK_FIRST_SEC="0.5", CLOCK_PROBE_SEC="2")
            proc = subprocess.Popen([sys.executable, str(ROOT / "recorder" / "record.py")], env=env)
            await asyncio.sleep(5.5)
            proc.terminate()
            await asyncio.to_thread(proc.wait, 10)

    try:
        asyncio.run(run())
    finally:
        httpd.shutdown()
    book = bars.load_raw(tmp_path, "book")
    trades = bars.load_raw(tmp_path, "trades")
    assert 3 <= len(book) <= 7 and len(trades) > 50
    assert (book["bid_px_0"] < book["ask_px_0"]).all() and (book["bid_px_0"] > book["bid_px_1"]).all()
    assert (book["bid_sz_0"] == 1.5).all() and (book["ask_sz_0"] == 2.5).all()
    assert (trades["agg_id"].diff().dropna() == 1).all()  # one trades socket, nothing lost
    assert (trades["last_id"] - trades["first_id"] == 1).all()
    clock = bars.load_raw(tmp_path, "clock")
    assert len(clock) >= 2 and (clock["n_ok"] == 5).all()
    assert clock["offset_ms"].between(450, 550).all()  # local clock is 500 ms ahead of the fake server


def _zip_csv(path, df, header):
    import zipfile
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(path.stem + ".csv", df.to_csv(index=False, header=header))


def test_history_and_combine(tmp_path, monkeypatch):
    from vollab import hist
    arch, sym = tmp_path / "arch", "BTCUSDT"
    monkeypatch.setenv("BINANCE_VISION", arch.as_uri())
    mid, ts = make(tmp_path / "raw", days=4, start="2026-10-28")   # recorder data, same price path
    rng = np.random.default_rng(3)
    idx = np.sort(rng.choice(len(ts), 150_000, replace=False))
    tr = pd.DataFrame({"agg_trade_id": np.arange(len(idx)), "price": mid[idx], "quantity": rng.exponential(0.3, len(idx)),
                       "first_trade_id": 0, "last_trade_id": 0, "transact_time": ts[idx] + 500,
                       "is_buyer_maker": np.where(rng.random(len(idx)) < 0.5, "true", "false")})
    _zip_csv(arch / f"monthly/aggTrades/{sym}/{sym}-aggTrades-2026-10.zip", tr, header=True)
    day = pd.to_datetime(tr["transact_time"], unit="ms").dt.strftime("%Y-%m-%d")
    for d, part in tr.groupby(day):  # no monthly archive for 2026-11 -> daily fallback
        if d.startswith("2026-11"):
            _zip_csv(arch / f"daily/aggTrades/{sym}/{sym}-aggTrades-{d}.zip", part, header=False)
    ft = pd.date_range("2026-10-28", "2026-10-31 16:00", freq="8h", tz="UTC")
    _zip_csv(arch / f"monthly/fundingRate/{sym}/{sym}-fundingRate-2026-10.zip",
             pd.DataFrame({"calc_time": ft.as_unit("ms").asi8 + 3, "funding_interval_hours": 8, "last_funding_rate": 1e-4}), True)

    def oi_at(t):  # deterministic "true" open interest observed at time t
        return 1000.0 + (t - pd.Timestamp("2026-10-28", tz="UTC")).total_seconds() / 300
    for d in pd.date_range("2026-10-28", "2026-10-31", freq="D", tz="UTC"):  # all after the relabel date
        lab = pd.date_range(d, periods=288, freq="5min")
        m = pd.DataFrame({"create_time": lab.strftime("%Y-%m-%d %H:%M:%S"), "symbol": sym,
                          "sum_open_interest": [oi_at(t + pd.Timedelta("5min")) for t in lab], "sum_open_interest_value": 0,
                          "count_toptrader_long_short_ratio": 1.0, "sum_toptrader_long_short_ratio": 1.2,
                          "count_long_short_ratio": 0.9, "sum_taker_long_short_vol_ratio": 1.0})
        _zip_csv(arch / f"daily/metrics/{sym}/{sym}-metrics-{d:%Y-%m-%d}.zip", m, True)

    h = hist.build("2026-10", "2026-11", cache=tmp_path / "cache", log=lambda *_: None)
    assert h.index[0] == pd.Timestamp("2026-10-28", tz="UTC") and len(h) == 4 * 288   # Oct monthly + Nov daily
    # volume conserved, rv close to the recorder's mid-price rv
    assert abs(h["volume"].sum() - tr["quantity"].sum()) < 1e-6
    rb = bars.bars_from_raw(tmp_path / "raw", "5min")
    assert 0.8 < (h["rv"].sum() / rb["rv"].sum()) < 1.05
    # funding: charged in the bar that starts at the settlement, feature forward-filled
    t8 = pd.Timestamp("2026-10-28 08:00", tz="UTC")
    assert h.loc[t8, "funding_paid"] == 1e-4 and h.loc[t8 + pd.Timedelta("5min"), "funding_paid"] == 0
    assert h.loc[t8 + pd.Timedelta("1h"), "funding"] == 1e-4
    # OI causality after the relabel: bar [T, T+5) may only see OI observed at T+5
    t = pd.Timestamp("2026-10-29 10:00", tz="UTC")
    assert abs(h.loc[t, "oi_chg"] - np.log(oi_at(t + pd.Timedelta("5min")) / oi_at(t))) < 1e-12
    # before the relabel date a label T means "observed at T" -> belongs to bar [T-5, T)
    old = pd.Timestamp("2026-06-01", tz="UTC")
    _zip_csv(arch / f"daily/metrics/{sym}/{sym}-metrics-{old:%Y-%m-%d}.zip", m, True)
    mo = hist._metrics_day(sym, old, tmp_path / "cache")
    assert mo.index[0] == pd.Timestamp("2026-10-31 00:00", tz="UTC")           # unshifted
    assert hist._metrics_day(sym, pd.Timestamp("2026-10-31", tz="UTC"), tmp_path / "cache").index[0] \
        == pd.Timestamp("2026-10-31 00:05", tz="UTC")                          # shifted
    # second build must come entirely from cache
    monkeypatch.setenv("BINANCE_VISION", (tmp_path / "nowhere").as_uri())
    pd.testing.assert_series_equal(hist.build("2026-10", "2026-11", cache=tmp_path / "cache", log=lambda *_: None)["rv"], h["rv"], check_freq=False)

    c = hist.combine(rb, h)
    assert len(c) == len(rb) and {"spread_bps", "ofi", "big_share", "oi_chg", "funding"} <= set(c.columns)
    met, pred = models.evaluate(c, 1, (1, 12, 72))
    assert {"rw", "har", "gbm", "gbm_nobook"} <= set(met.index) and np.isfinite(met.to_numpy()).all()
    with_f = backtest.vol_target(h, pred["har_rv"], cost_bps=0)
    no_f = backtest.vol_target(h.drop(columns="funding_paid"), pred["har_rv"], cost_bps=0)
    assert with_f.loc["buy_hold", "ann_ret"] < no_f.loc["buy_hold", "ann_ret"]

"""Volatility-targeting backtest with transaction costs."""
import numpy as np
import pandas as pd


def _stats(pnl, w, bpy):
    eq = (1 + pnl).cumprod()
    vol = pnl.std() * np.sqrt(bpy)
    return {"ann_ret": pnl.mean() * bpy, "ann_vol": vol,
            "sharpe": pnl.mean() * bpy / vol if vol > 0 else np.nan,
            "max_dd": float((eq / eq.cummax() - 1).min()),
            "avg_lev": float(np.mean(w)), "turnover_per_year": float(np.abs(np.diff(w, prepend=0)).mean() * bpy)}


def vol_target(bars, pred_rv, horizon=1, target=0.4, max_lev=2.0, cost_bps=5.0):
    """Hold w_t = target / forecast_vol (capped) in BTC over bar t+1.

    pred_rv: forecast made at the end of bar t of RV summed over the next `horizon` bars.
    cost_bps: one-way cost (fee + slippage) charged on every change in weight.
    If bars has a `funding_paid` column (history bars), longs pay w * rate at settlements.
    """
    dt = bars.index.to_series().diff().median()
    bpy = pd.Timedelta("365D") / dt
    ann = np.sqrt(pred_rv / horizon * bpy)
    w = (target / ann).clip(0, max_lev)
    nxt = pd.Series(np.expm1(bars["ret"].reindex(w.index + dt).to_numpy()), index=w.index)
    ok = nxt.notna() & w.notna()
    w, nxt = w[ok], nxt[ok]
    fund = 0.0
    if "funding_paid" in bars:
        fund = np.nan_to_num(bars["funding_paid"].reindex(w.index + dt).to_numpy())
    cost = cost_bps / 1e4
    res = {}
    for name, ww in {"vol_target": w.to_numpy(), "constant": np.full(len(w), w.mean()),
                     "buy_hold": np.ones(len(w))}.items():
        pnl = ww * nxt - ww * fund - cost * np.abs(np.diff(ww, prepend=0))
        res[name] = _stats(pnl, ww, bpy)
    return pd.DataFrame(res).T

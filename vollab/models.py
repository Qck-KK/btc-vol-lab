"""HAR-RV baseline, LightGBM challenger, purged walk-forward evaluation."""
import numpy as np
import pandas as pd

EPS = 1e-12
BOOK_COLS = {"spread_bps", "depth_bid", "depth_ask", "imb_l1", "imb_top", "ofi", "ofi_abs"}
LOG_COLS = {"volume", "n_trades", "depth_bid", "depth_ask", "spread_bps", "ofi_abs", "parkinson"}


def make_dataset(bars, horizon=1, windows=(1, 12, 288)):
    """Features known at the end of bar t; target = log RV summed over bars t+1..t+horizon."""
    freq = bars.index.to_series().diff().median()
    full = bars.reindex(pd.date_range(bars.index[0], bars.index[-1], freq=freq))
    rv = full["rv"].clip(lower=EPS)
    X = pd.DataFrame(index=full.index)
    for w in windows:
        X[f"har_{w}"] = np.log(rv.rolling(w, min_periods=max(1, int(0.8 * w))).mean())
    har_cols = list(X.columns)
    mid_w = windows[min(1, len(windows) - 1)]
    for c in full.columns.difference(["rv", "ret", "funding_paid"]):
        v = np.log(full[c].clip(lower=EPS)) if c in LOG_COLS else full[c]
        X[c] = v
        X[f"{c}_m{mid_w}"] = v.rolling(mid_w, min_periods=max(1, int(0.8 * mid_w))).mean()
    X["abs_ret"] = full["ret"].abs()
    hour = X.index.hour + X.index.minute / 60
    X["tod_sin"], X["tod_cos"] = np.sin(2 * np.pi * hour / 24), np.cos(2 * np.pi * hour / 24)
    y = np.log(rv.rolling(horizon, min_periods=horizon).sum().shift(-horizon)).rename("y")
    ds = pd.concat([X, y], axis=1).dropna(subset=[*har_cols, "y"])  # GBM handles NaN extras
    return ds.drop(columns="y"), ds["y"], har_cols


def fit_har(Xtr, ytr, Xte):
    A = np.column_stack([np.ones(len(Xtr)), Xtr])
    beta, *_ = np.linalg.lstsq(A, ytr, rcond=None)
    resid = ytr - A @ beta
    return np.column_stack([np.ones(len(Xte)), Xte]) @ beta, resid.var()


def fit_gbm(Xtr, ytr, Xte):
    import lightgbm as lgb
    m = lgb.LGBMRegressor(n_estimators=300, learning_rate=0.03, num_leaves=15,
                          min_child_samples=50, subsample=0.8, subsample_freq=1,
                          colsample_bytree=0.8, reg_lambda=1.0, verbose=-1, random_state=0)
    m.fit(Xtr, ytr)
    return m.predict(Xte), (ytr - m.predict(Xtr)).var()


def walk_forward(X, y, fit, start, end, n_blocks, gap):
    """Expanding-window forecasts for rows [start, end). `gap` rows are purged before each
    test block because the target of row t looks `horizon` bars ahead."""
    mu, s2 = np.full(end - start, np.nan), np.full(end - start, np.nan)
    edges = np.linspace(start, end, n_blocks + 1).astype(int)
    for a, b in zip(edges[:-1], edges[1:]):
        if b == a:
            continue
        tr = max(a - gap, 1)
        mu[a - start:b - start], s2[a - start:b - start] = fit(X[:tr], y[:tr], X[a:b])
    return mu, s2


def qlike(rv, f):
    x = rv / f
    return float(np.mean(x - np.log(x) - 1))


def evaluate(bars, horizon=1, windows=(1, 12, 288), holdout=0.2, final=False, n_blocks=10):
    """final=False: walk-forward on the development part only (iterate here).
    final=True : fit once on development data, score the untouched holdout (do this once)."""
    X, y, har_cols = make_dataset(bars, horizon, windows)
    n, n_dev = len(y), int(len(y) * (1 - holdout))
    start, end, blocks = (n_dev, n, 1) if final else (n_dev // 2, n_dev, n_blocks)
    yv = y.to_numpy()
    out = pd.DataFrame({"y": yv[start:end]}, index=y.index[start:end])
    out["rw"] = X[har_cols[0]].to_numpy()[start:end] + np.log(horizon)
    out["rw_rv"] = np.exp(out["rw"])
    models = {"har": (fit_har, X[har_cols].to_numpy())}
    try:
        import lightgbm  # noqa: F401
        models["gbm"] = (fit_gbm, X.to_numpy())
        book = [c for c in X.columns if c.split("_m")[0] in BOOK_COLS or c in BOOK_COLS]
        if book:  # ablation: same model without order-book features
            models["gbm_nobook"] = (fit_gbm, X.drop(columns=book).to_numpy())
    except ImportError:
        print("lightgbm not installed - skipping gbm")
    for name, (fit, Xn) in models.items():
        mu, s2 = walk_forward(Xn, yv, fit, start, end, blocks, horizon)
        out[name] = mu
        out[f"{name}_rv"] = np.exp(mu + 0.5 * s2)  # lognormal bias correction
    rv = np.exp(out["y"])
    rows = {}
    for m in ["rw", *models]:
        err = out["y"] - out[m]
        rows[m] = {"qlike": qlike(rv, out[f"{m}_rv"]), "mse_log": float((err ** 2).mean()),
                   "r2_log": float(1 - (err ** 2).sum() / ((out["y"] - out["y"].mean()) ** 2).sum())}
    met = pd.DataFrame(rows).T
    met["qlike_vs_har_%"] = (met["qlike"] / met.loc["har", "qlike"] - 1) * 100
    met.attrs.update(n_test=len(out), test_start=str(out.index[0]), test_end=str(out.index[-1]))
    return met, out

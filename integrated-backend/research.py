"""
Does Sparkle's reading of company documents predict returns, and does using it help a portfolio?

1. Calibration. Every earnings-call and annual-report score becomes an event,
   dated when the document was public. Its forward return over HORIZON trading
   days, minus the Nifty 50's, is the outcome. Each score type's information
   coefficient (IC: rank correlation of score with outcome) is measured only
   from events whose outcome was known by the as-of date, so it can be used
   walk-forward without looking ahead.

2. Calibrated views. Grinold's rule turns an IC into an expected return:
   alpha = IC x volatility x standardised score. Each score type's IC is shrunk
   toward zero by its own t-statistic (an IC with |t| < 1 counts for nothing),
   and the view's Black-Litterman uncertainty shrinks as the evidence grows.

3. Backtest. Monthly rebalancing over the Nifty 50 with the same long-only
   optimiser as the Portfolio page, comparing the index, equal weight, the
   market-implied optimiser, fixed (uncalibrated) Sparkle views and calibrated
   views, net of trading costs.
"""
import calendar
import math
from datetime import date, datetime
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

TRADING_DAYS = 252
HORIZON = 63                 # trading days, about three months: one earnings cycle
RISK_AVERSION = 2.5
TAU = 0.05
SHRINKAGE = 0.2
FIXED_VIEW_SCALE = 0.1       # the Portfolio page's uncalibrated rule, for comparison
COST = 0.0015                # per rupee traded, one way: brokerage, STT and slippage
CAP = 0.10                   # most in one stock in the backtest
MAX_T2 = 9.0                 # cap on a view's evidence weight (t-statistic squared)

# Score types tested. Titles as they appear in the reports.
CANDIDATES: List[Tuple[str, str]] = [
    ("EC", "Investment Synthesis"),
    ("EC", "Overall Sentiment"),
    ("EC", "Speaker Sentiment"),
    ("EC", "Financial Metrics"),
    ("EC", "Q&A Transparency"),
    ("EC", "Risk Intelligence"),
    ("AR", "Investment Synthesis"),
    ("AR", "Financial Metrics"),
    ("AR", "Capital Structure"),
    ("AR", "Management Discussion"),
]
DOC_LABEL = {"EC": "Earnings call", "AR": "Annual report", "SR": "Sparkle Report"}
MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()


def source_name(doc_type: str, title: str) -> str:
    return f"{DOC_LABEL.get(doc_type, doc_type)}: {title}"


def available_date(doc_type: str, period: str) -> Optional[date]:
    """When a document can be assumed public. Conservative: the end of its month,
    and for an annual report the end of August after the financial year."""
    p = period.strip().upper()
    if doc_type == "SR":
        try:
            return datetime.strptime(period, "%Y-%m-%d").date()
        except ValueError:
            return None
    if len(p) == 5 and p[:3] in MONTHS and p[3:].isdigit():
        y, m = 2000 + int(p[3:]), MONTHS.index(p[:3]) + 1
        return date(y, m, calendar.monthrange(y, m)[1])
    if p.startswith("FY") and p[2:].isdigit():
        return date(2000 + int(p[2:]), 8, 31)
    return None


def build_events(docs: Dict[tuple, dict], folder_to_symbol: Dict[str, str]) -> pd.DataFrame:
    """One row per (stock, document, score type) with the date it became public."""
    wanted = set(CANDIDATES)
    rows = []
    for (folder, doc_type, period), data in docs.items():
        symbol = folder_to_symbol.get(folder)
        when = available_date(doc_type, period)
        if not symbol or not when:
            continue
        for sec in (data.get("sections") or {}).values():
            if not isinstance(sec, dict):
                continue
            title, score = sec.get("title"), sec.get("score")
            if (doc_type, title) in wanted and isinstance(score, (int, float)) and math.isfinite(score):
                rows.append({"symbol": symbol, "doc_type": doc_type, "period": period, "date": pd.Timestamp(when),
                             "source": source_name(doc_type, title), "score": float(score)})
    return pd.DataFrame(rows, columns=["symbol", "doc_type", "period", "date", "source", "score"])


def add_forward_returns(events: pd.DataFrame, prices: pd.DataFrame, benchmark: str, horizon: int = HORIZON) -> pd.DataFrame:
    """Excess return over the benchmark from the first trading day after the document
    was public to `horizon` trading days later. Outcomes not yet known stay NaN."""
    idx = prices.index
    out = events.copy()
    entry_pos = idx.searchsorted(out["date"].values, side="right")
    exit_pos = entry_pos + horizon
    fwd, exit_dates = [], []
    for sym, e, x in zip(out["symbol"], entry_pos, exit_pos):
        if sym not in prices.columns or x >= len(idx):
            fwd.append(np.nan)
            exit_dates.append(pd.NaT)
            continue
        p0, p1 = prices[sym].iloc[e], prices[sym].iloc[x]
        b0, b1 = prices[benchmark].iloc[e], prices[benchmark].iloc[x]
        ok = all(np.isfinite(v) and v > 0 for v in (p0, p1, b0, b1))
        fwd.append((p1 / p0 - b1 / b0) if ok else np.nan)
        exit_dates.append(idx[x])
    out["fwd_excess"] = fwd
    out["known_on"] = exit_dates
    return out


def _spearman(a: np.ndarray, b: np.ndarray) -> float:
    ra = pd.Series(a).rank().values
    rb = pd.Series(b).rank().values
    if ra.std() == 0 or rb.std() == 0:
        return float("nan")
    return float(np.corrcoef(ra, rb)[0, 1])


def shrunk_ic(ic: float, t: float) -> float:
    """Shrink an IC toward zero by its own evidence: |t| <= 1 gives 0."""
    if not math.isfinite(ic) or not math.isfinite(t) or abs(t) <= 1:
        return 0.0
    return ic * (1 - 1 / t ** 2)


def calibrate(events: pd.DataFrame, as_of: pd.Timestamp, min_events: int = 20) -> Dict[str, dict]:
    """Per score type: IC from events whose outcome was known by `as_of`."""
    out = {}
    known = events[events["known_on"].notna() & (events["known_on"] <= as_of) & events["fwd_excess"].notna()]
    for doc_type, title in CANDIDATES:
        name = source_name(doc_type, title)
        e = known[known["source"] == name]
        n = len(e)
        if n < min_events:
            out[name] = {"source": name, "n": n, "ic": None, "se": None, "t": None, "used_ic": 0.0}
            continue
        ic = _spearman(e["score"].values, e["fwd_excess"].values)
        se = 1 / math.sqrt(n - 1)
        t = ic / se if math.isfinite(ic) else float("nan")
        out[name] = {"source": name, "n": n, "ic": round(ic, 4) if math.isfinite(ic) else None,
                     "se": round(se, 4), "t": round(t, 2) if math.isfinite(t) else None,
                     "used_ic": round(shrunk_ic(ic, t), 4)}
    return out


def latest_scores(events: pd.DataFrame, as_of: pd.Timestamp) -> pd.DataFrame:
    """Each stock's most recent public score per score type, as of a date."""
    e = events[events["date"] < as_of]
    if e.empty:
        return pd.DataFrame(columns=["symbol", "source", "score"])
    return e.sort_values("date").groupby(["symbol", "source"], as_index=False).last()[["symbol", "source", "score"]]


def calibrated_views(events: pd.DataFrame, calibration: Dict[str, dict], as_of: pd.Timestamp) -> Dict[str, dict]:
    """Per stock: expected excess return per unit of its own volatility (annual), and
    how much evidence backs it. Scores are standardised within each score type."""
    latest = latest_scores(events, as_of)
    per_stock: Dict[str, List[Tuple[float, float]]] = {}
    for source, grp in latest.groupby("source"):
        cal = calibration.get(source) or {}
        used, t = cal.get("used_ic") or 0.0, cal.get("t") or 0.0
        if not used or len(grp) < 3:
            continue
        sd = grp["score"].std(ddof=0)
        if not sd:
            continue
        z = (grp["score"] - grp["score"].mean()) / sd
        horizon_years = HORIZON / TRADING_DAYS
        # Grinold: horizon alpha = IC x sigma_h x z; annualised, sigma_h = sigma x sqrt(h).
        for sym, zi in zip(grp["symbol"], z):
            per_stock.setdefault(sym, []).append((used * float(zi) / math.sqrt(horizon_years), min(t * t, MAX_T2)))
    return {s: {"alpha_per_vol": round(sum(a for a, _ in v) / len(v), 5),
                "evidence": round(sum(c for _, c in v) / len(v), 3),
                "sources": len(v)} for s, v in per_stock.items()}


def fixed_views(events: pd.DataFrame, as_of: pd.Timestamp) -> Dict[str, dict]:
    """The uncalibrated rule: average score, standardised, 10% of volatility per sd."""
    latest = latest_scores(events, as_of)
    if latest.empty:
        return {}
    avg = latest.groupby("symbol")["score"].mean()
    count = latest.groupby("symbol")["score"].count()
    sd = avg.std(ddof=0) or 1
    z = (avg - avg.mean()) / sd
    n_sources = len(CANDIDATES)
    return {s: {"alpha_per_vol": FIXED_VIEW_SCALE * float(z[s]), "evidence": float(count[s]) / n_sources} for s in avg.index}


# ---------- optimiser (mirrors frontend/features/portfolio-intelligence/domain/optimizer.ts) ----------

def shrunk_covariance(daily: np.ndarray, shrinkage: float = SHRINKAGE) -> np.ndarray:
    """daily: T x n returns. Annualised, off-diagonals shrunk toward zero."""
    S = np.cov(daily, rowvar=False, ddof=1) * TRADING_DAYS
    S = np.atleast_2d(S)
    D = np.diag(np.diag(S))
    return (1 - shrinkage) * S + shrinkage * D


def market_weights(caps: Iterable[Optional[float]]) -> np.ndarray:
    c = np.array([x if x is not None and np.isfinite(x) and x > 0 else np.nan for x in caps], dtype=float)
    fill = np.nanmean(c) if np.isfinite(c).any() else 1.0
    c = np.where(np.isfinite(c), c, fill)
    return c / c.sum()


def black_litterman(pi: np.ndarray, cov: np.ndarray, alpha: np.ndarray, omega: np.ndarray) -> np.ndarray:
    """Absolute views q = pi + alpha on the stocks where omega is finite."""
    idx = np.where(np.isfinite(omega) & (alpha != 0))[0]
    if idx.size == 0:
        return pi.copy()
    A = TAU * cov[np.ix_(idx, idx)] + np.diag(omega[idx])
    y = np.linalg.solve(A, alpha[idx])
    return pi + TAU * cov[:, idx] @ y


def project_capped_simplex(v: np.ndarray, cap: float) -> np.ndarray:
    """Exact Euclidean projection onto {0 <= w <= cap, sum w = 1} by breakpoint search."""
    n = v.size
    u = max(cap, 1 / n)
    bps = np.sort(np.concatenate([v, v - u]))
    # np.minimum/np.maximum: same as np.clip but without its per-call overhead (this runs ~10^5 times per backtest).
    sums = np.minimum(np.maximum(v[None, :] - bps[:, None], 0.0), u).sum(axis=1)   # decreasing in tau
    k = np.searchsorted(-sums, -1.0)                                  # first breakpoint with sum <= 1
    if k == 0:
        tau = bps[0]
    elif k >= len(bps):
        tau = bps[-1]
    else:
        t0, t1, s0, s1 = bps[k - 1], bps[k], sums[k - 1], sums[k]
        tau = t0 + (s0 - 1) * (t1 - t0) / (s0 - s1) if s0 != s1 else t1
    w = np.minimum(np.maximum(v - tau, 0.0), u)
    return w / w.sum()


def mean_variance(mu: np.ndarray, cov: np.ndarray, lam: float, cap: float, start=None, L=None, iters=400) -> np.ndarray:
    n = mu.size
    L = L or float(np.linalg.eigvalsh(cov)[-1])
    w = project_capped_simplex(np.full(n, 1 / n) if start is None else start, cap)
    z, t = w.copy(), 1.0
    for _ in range(iters):
        g = cov @ z - lam * mu
        nxt = project_capped_simplex(z - g / L, cap)
        t_next = (1 + math.sqrt(1 + 4 * t * t)) / 2
        z = nxt + ((t - 1) / t_next) * (nxt - w)
        moved = np.abs(nxt - w).max()
        w, t = nxt, t_next
        if moved < 1e-6:  # 0.0001% of the portfolio; tighter changes no reported figure, only doubles the time
            break
    return w


def sharpe(w: np.ndarray, mu: np.ndarray, cov: np.ndarray) -> float:
    vol = math.sqrt(max(float(w @ cov @ w), 0))
    return float(w @ mu) / vol if vol > 0 else 0.0


def max_sharpe(mu: np.ndarray, cov: np.ndarray, cap: float) -> np.ndarray:
    L = float(np.linalg.eigvalsh(cov)[-1])
    if mu.max() <= 0:
        return mean_variance(mu, cov, 0.0, cap, L=L)
    scale = L / (mu.max() - mu.min() or 1e-3)
    grid = [-3 + 4.5 * k / 15 for k in range(16)]
    best, best_s, w = None, -np.inf, None
    for x in grid:
        w = mean_variance(mu, cov, scale * 10 ** x, cap, start=w, L=L)
        s = sharpe(w, mu, cov)
        if s > best_s:
            best, best_s, best_x = w, s, x
    # Golden-section refinement around the best grid point.
    a, b = best_x - 0.3, best_x + 0.3
    g = (math.sqrt(5) - 1) / 2
    f = lambda x: mean_variance(mu, cov, scale * 10 ** x, cap, start=best, L=L)
    c, d = b - g * (b - a), a + g * (b - a)
    wc, wd = f(c), f(d)
    for _ in range(12):
        if sharpe(wc, mu, cov) > sharpe(wd, mu, cov):
            b, d, wd = d, c, wc
            c = b - g * (b - a)
            wc = f(c)
        else:
            a, c, wc = c, d, wd
            d = a + g * (b - a)
            wd = f(d)
    for cand in (wc, wd):
        if sharpe(cand, mu, cov) > best_s:
            best, best_s = cand, sharpe(cand, mu, cov)
    return best


def optimal_weights(daily: np.ndarray, caps, views: Optional[Dict[int, dict]], cap: float = CAP,
                    objective: str = "maxSharpe") -> np.ndarray:
    # numpy 2.0 with macOS Accelerate raises spurious matmul warnings; the result is checked below.
    with np.errstate(all="ignore"):
        w = _optimal_weights(daily, caps, views, cap, objective)
    if not np.all(np.isfinite(w)) or abs(w.sum() - 1) > 1e-6:
        return project_capped_simplex(market_weights(caps), cap)
    return w


def _optimal_weights(daily, caps, views, cap, objective):
    cov = shrunk_covariance(daily)
    if objective == "minVariance":
        return mean_variance(np.zeros(cov.shape[0]), cov, 0.0, cap)
    pi = RISK_AVERSION * cov @ market_weights(caps)
    mu = pi
    if views:
        vol = np.sqrt(np.diag(cov))
        alpha = np.zeros_like(pi)
        omega = np.full_like(pi, np.inf)
        for i, v in views.items():
            if v.get("evidence", 0) > 0 and v.get("alpha_per_vol"):
                alpha[i] = v["alpha_per_vol"] * vol[i]
                omega[i] = TAU * cov[i, i] / v["evidence"]
        mu = black_litterman(pi, cov, alpha, omega)
    return max_sharpe(mu, cov, cap)


# ---------- backtest ----------

STRATEGIES = [
    ("nifty", "Nifty 50 index"),
    ("equal", "Equal weight"),
    ("minvar", "Optimiser: lowest risk"),
    ("market", "Optimiser: market-implied"),
    ("fixed", "Optimiser + Sparkle views (fixed)"),
    ("calibrated", "Optimiser + Sparkle views (calibrated)"),
]


def _metrics(values: pd.Series, bench: pd.Series, turnover: float, years: float, rf: float) -> dict:
    rets = values.pct_change().dropna()
    total = float(values.iloc[-1] / values.iloc[0] - 1)
    cagr = (1 + total) ** (1 / years) - 1 if years > 0 and total > -1 else float("nan")
    vol = float(rets.std(ddof=1) * math.sqrt(TRADING_DAYS))
    dd = float((values / values.cummax() - 1).min())
    monthly = values.resample("ME").last().pct_change().dropna()
    bench_m = bench.resample("ME").last().pct_change().dropna()
    both = pd.concat([monthly, bench_m], axis=1, join="inner").dropna()
    beat = float((both.iloc[:, 0] > both.iloc[:, 1]).mean()) if len(both) else float("nan")
    return {"total_return": round(total, 4), "cagr": round(cagr, 4), "volatility": round(vol, 4),
            "sharpe": round((cagr - rf) / vol, 3) if vol > 0 else None, "max_drawdown": round(dd, 4),
            "turnover": round(turnover / years, 3) if years > 0 else None,
            "months_beating_index": round(beat, 3) if math.isfinite(beat) else None}


def run_backtest(prices: pd.DataFrame, benchmark: str, caps_now: Dict[str, float], events: pd.DataFrame,
                 rf: float = 0.065, lookback: int = TRADING_DAYS, cap: float = CAP, cost: float = COST) -> dict:
    """prices: daily closes for the stocks and the benchmark. events: with forward returns."""
    prices = prices.ffill()
    symbols = [s for s in prices.columns if s != benchmark and prices[s].iloc[:lookback].notna().sum() > lookback * 0.8]
    px = prices[symbols]
    rets = px.pct_change()
    idx = prices.index
    month_starts = [i for i in range(lookback, len(idx)) if i == lookback or idx[i].month != idx[i - 1].month]
    if len(month_starts) < 3:
        raise ValueError("not enough history for a backtest")

    last_px = px.iloc[-1]
    n = len(symbols)
    value = {k: 1.0 for k, _ in STRATEGIES}
    weights = {k: np.zeros(n) for k, _ in STRATEGIES}
    turnover = {k: 0.0 for k, _ in STRATEGIES}
    curves = {k: [] for k, _ in STRATEGIES}
    holdings_log = []
    start, end = month_starts[0], len(idx) - 1
    bench_px = prices[benchmark]

    for m, i in enumerate(month_starts):
        as_of = idx[i]
        window = rets.iloc[i - lookback + 1:i + 1].fillna(0).values
        # Market caps on the day: today's cap scaled by the price change since (share counts held fixed).
        caps = [caps_now.get(s, np.nan) * px[s].iloc[i] / last_px[s] if caps_now.get(s) and last_px[s] > 0 else np.nan
                for s in symbols]
        col = {s: j for j, s in enumerate(symbols)}
        cal = calibrate(events, as_of)
        cv = {col[s]: v for s, v in calibrated_views(events, cal, as_of).items() if s in col}
        fv = {col[s]: v for s, v in fixed_views(events, as_of).items() if s in col}
        targets = {
            "equal": np.full(n, 1 / n),
            "minvar": optimal_weights(window, caps, None, cap, "minVariance"),
            "market": optimal_weights(window, caps, None, cap),
            "fixed": optimal_weights(window, caps, fv, cap),
            "calibrated": optimal_weights(window, caps, cv, cap),
        }
        for k, target in targets.items():
            traded = float(np.abs(target - weights[k]).sum()) if m else 1.0
            turnover[k] += traded / 2 if m else 0.0
            value[k] *= 1 - cost * traded
            weights[k] = target
        holdings_log.append({"date": as_of.strftime("%Y-%m-%d"), "views_used": len(cv),
                             "top_calibrated": [symbols[j] for j in np.argsort(-targets["calibrated"])[:5]]})

        nxt = month_starts[m + 1] if m + 1 < len(month_starts) else end + 1
        for d in range(i + 1, nxt):
            r = rets.iloc[d].fillna(0).values
            for k in targets:
                grown = weights[k] * (1 + r)
                port = grown.sum()
                value[k] *= port
                weights[k] = grown / port
            value["nifty"] = float(bench_px.iloc[d] / bench_px.iloc[start])
            for k, _ in STRATEGIES:
                curves[k].append((idx[d], value[k]))

    years = (end - start) / TRADING_DAYS
    bench_series = pd.Series({d: v for d, v in curves["nifty"]})
    out = []
    for k, label in STRATEGIES:
        s = pd.Series({d: v for d, v in curves[k]})
        s = pd.concat([pd.Series({idx[start]: 1.0}), s])
        out.append({"id": k, "label": label,
                    "metrics": _metrics(s, pd.concat([pd.Series({idx[start]: 1.0}), bench_series]), turnover[k], years, rf),
                    "curve": [{"date": d.strftime("%Y-%m-%d"), "value": round(float(v), 4)} for d, v in s.iloc[::5].items()]
                    + [{"date": s.index[-1].strftime("%Y-%m-%d"), "value": round(float(s.iloc[-1]), 4)}]})
        if k == "nifty":
            out[-1]["metrics"]["months_beating_index"] = None
    return {"start": idx[start].strftime("%Y-%m-%d"), "end": idx[end].strftime("%Y-%m-%d"),
            "rebalances": len(month_starts), "stocks": n, "strategies": out, "log": holdings_log,
            "assumptions": {"cap": cap, "cost_per_side": cost, "lookback_days": lookback, "horizon_days": HORIZON,
                            "risk_free": rf, "risk_aversion": RISK_AVERSION, "tau": TAU, "shrinkage": SHRINKAGE}}


def event_summary(events: pd.DataFrame) -> dict:
    known = events["fwd_excess"].notna()
    return {"events": int(len(events)), "with_outcome": int(known.sum()),
            "documents": int(events.drop_duplicates(["symbol", "doc_type", "period"]).shape[0]),
            "first": events["date"].min().strftime("%Y-%m-%d") if len(events) else None,
            "last": events["date"].max().strftime("%Y-%m-%d") if len(events) else None}

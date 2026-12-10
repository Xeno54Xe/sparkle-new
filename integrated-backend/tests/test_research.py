"""Signal calibration and backtest maths, on synthetic data with known answers."""
from datetime import date

import numpy as np
import pandas as pd
import pytest

import research as rs


def test_documents_are_dated_conservatively():
    assert rs.available_date("EC", "FEB26") == date(2026, 2, 28)
    assert rs.available_date("EC", "FEB24") == date(2024, 2, 29)
    assert rs.available_date("AR", "FY25") == date(2025, 8, 31)
    assert rs.available_date("SR", "2026-10-17") == date(2026, 10, 17)
    assert rs.available_date("EC", "Q3") is None


def _prices(days=400, seed=0):
    idx = pd.bdate_range("2024-01-01", periods=days)
    rng = np.random.default_rng(seed)
    cols = {f"S{i}": 100 * np.cumprod(1 + rng.normal(0.0004, 0.012, days)) for i in range(6)}
    cols["IDX"] = 100 * np.cumprod(1 + rng.normal(0.0003, 0.008, days))
    return pd.DataFrame(cols, index=idx)


def test_forward_returns_start_after_publication_and_wait_for_the_outcome():
    px = _prices()
    ev = pd.DataFrame([
        {"symbol": "S0", "doc_type": "EC", "period": "x", "date": px.index[10], "source": "a", "score": 50},
        {"symbol": "S1", "doc_type": "EC", "period": "y", "date": px.index[-5], "source": "a", "score": 50},
    ])
    out = rs.add_forward_returns(ev, px, "IDX", horizon=20)
    e, x = 11, 31   # first trading day after the 10th, then 20 trading days on
    expected = px["S0"].iloc[x] / px["S0"].iloc[e] - px["IDX"].iloc[x] / px["IDX"].iloc[e]
    assert out["fwd_excess"].iloc[0] == pytest.approx(expected)
    assert out["known_on"].iloc[0] == px.index[x]
    assert np.isnan(out["fwd_excess"].iloc[1]) and pd.isna(out["known_on"].iloc[1])


def _events(n=120, ic_sign=1, seed=1):
    rng = np.random.default_rng(seed)
    score = rng.uniform(40, 90, n)
    fwd = ic_sign * (score - 65) / 200 + rng.normal(0, 0.02, n)
    src = rs.source_name("EC", "Overall Sentiment")
    dates = pd.date_range("2025-01-31", periods=n, freq="D")
    return pd.DataFrame({"symbol": [f"S{i % 6}" for i in range(n)], "doc_type": "EC", "period": "p",
                         "date": dates, "source": src, "score": score, "fwd_excess": fwd,
                         "known_on": dates + pd.Timedelta(days=90)})


def test_calibration_finds_a_real_signal_and_only_uses_known_outcomes():
    ev = _events()
    src = rs.source_name("EC", "Overall Sentiment")
    cal = rs.calibrate(ev, pd.Timestamp("2030-01-01"))[src]
    assert cal["n"] == 120 and cal["ic"] > 0.5 and cal["t"] > 5 and 0 < cal["used_ic"] <= cal["ic"]
    early = rs.calibrate(ev, ev["known_on"].iloc[30])[src]
    assert early["n"] < 120
    assert rs.calibrate(ev, ev["known_on"].iloc[5])[src]["used_ic"] == 0.0  # too few outcomes yet
    flipped = rs.calibrate(_events(ic_sign=-1), pd.Timestamp("2030-01-01"))[src]
    assert flipped["used_ic"] < 0


def test_weak_evidence_is_shrunk_to_nothing():
    assert rs.shrunk_ic(0.08, 0.9) == 0.0
    assert rs.shrunk_ic(0.08, 2.0) == pytest.approx(0.06)
    assert rs.shrunk_ic(float("nan"), 3) == 0.0


def test_calibrated_views_rank_stocks_by_score_and_respect_the_sign():
    ev = _events()
    cal = rs.calibrate(ev, pd.Timestamp("2030-01-01"))
    views = rs.calibrated_views(ev, cal, pd.Timestamp("2030-01-01"))
    latest = rs.latest_scores(ev, pd.Timestamp("2030-01-01")).set_index("symbol")["score"]
    best, worst = latest.idxmax(), latest.idxmin()
    assert views[best]["alpha_per_vol"] > 0 > views[worst]["alpha_per_vol"]
    assert rs.calibrated_views(ev, {}, pd.Timestamp("2030-01-01")) == {}


def test_projection_and_tangency_portfolio():
    w = rs.project_capped_simplex(np.array([5, 1, 0.2, -3.0]), 0.4)
    assert w.sum() == pytest.approx(1) and w.max() <= 0.4 + 1e-12 and w[0] == pytest.approx(0.4)
    cov = np.diag([0.04, 0.01])
    mu = np.array([0.1, 0.05])
    w = rs.max_sharpe(mu, cov, 1.0)
    assert w == pytest.approx([1 / 3, 2 / 3], abs=5e-3)
    assert rs.mean_variance(np.zeros(2), cov, 0, 1.0) == pytest.approx([0.2, 0.8], abs=1e-4)


def test_no_views_gives_back_the_market_portfolio():
    rng = np.random.default_rng(3)
    daily = rng.normal(0, 0.01, (252, 3)) + rng.normal(0, 0.006, (252, 1))
    w = rs.optimal_weights(daily, [3, 2, 1], None, cap=1.0)
    assert w == pytest.approx([0.5, 1 / 3, 1 / 6], abs=1e-2)


def test_backtest_runs_and_reports_every_strategy():
    px = _prices(days=420)
    ev = rs.add_forward_returns(_events().drop(columns=["fwd_excess", "known_on"]), px, "IDX", horizon=20)
    bt = rs.run_backtest(px, "IDX", {f"S{i}": 1e12 for i in range(6)}, ev, lookback=150, cap=0.4)
    ids = [s["id"] for s in bt["strategies"]]
    assert ids == [k for k, _ in rs.STRATEGIES]
    nifty = bt["strategies"][0]
    assert nifty["metrics"]["months_beating_index"] is None
    assert nifty["curve"][-1]["value"] == pytest.approx(px["IDX"].iloc[-1] / px["IDX"].iloc[150], rel=1e-3)
    assert bt["rebalances"] >= 10 and all(s["curve"][0]["value"] == 1.0 for s in bt["strategies"])


def test_research_endpoints(client, monkeypatch):
    import main
    idx = pd.bdate_range("2024-01-01", periods=520)
    rng = np.random.default_rng(7)
    cols = {t: 100 * np.cumprod(1 + rng.normal(0.0003, 0.012, len(idx))) for t in list(main.HEATMAP_TICKERS.values())[:12]}
    cols[main.portfolio_analytics.BENCHMARK] = 100 * np.cumprod(1 + rng.normal(0.0003, 0.008, len(idx)))
    closes = pd.DataFrame(cols, index=idx)
    raw = pd.concat({"Close": closes}, axis=1)
    monkeypatch.setattr(main, "yf_download_cached", lambda *a, **k: raw)
    for job in ("calibration", "research"):
        main.precomputer.jobs[job].value = None
        main.precomputer.jobs[job].updated_at = 0.0
    views = client.get("/portfolio/views").json()
    assert views["calibration"]["summary"]["events"] > 0
    assert {s["source"] for s in views["calibration"]["sources"]} >= {rs.source_name("EC", "Overall Sentiment")}
    bt = client.get("/research/backtest").json()
    assert [s["id"] for s in bt["strategies"]] == [k for k, _ in rs.STRATEGIES]
    assert bt["calibration"]["history"] and bt["rebalances"] == len(bt["calibration"]["history"])

from __future__ import annotations

import os

# On Vercel (serverless) there is no long-lived process for the precompute
# thread, and only /tmp is writable, so use request-time caching and keep
# yfinance's cache under /tmp.
if os.environ.get("VERCEL"):
    os.environ.setdefault("SPARKLE_PRECOMPUTE", "0")
    os.environ.setdefault("XDG_CACHE_HOME", "/tmp/.cache")

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from stock_service import get_stock_history, get_stock_price, NoDataError, YF_LOCK
from technical_service import get_indicators, get_candlestick_pattern, get_crossovers
from signal_service import generate_signal
from financial_service import get_stock_info, get_financials, get_estimates
from stocks import TICKERS as HEATMAP_TICKERS, NAMES as HEATMAP_NAMES, SECTORS as HEATMAP_SECTORS
from stocks import STOCKS, find_stock
import stock_news
import portfolio_analytics
import research
import ask_knowledge
from precompute import Precomputer
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Optional
import json
import math
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import yfinance as yf
import pandas as pd

if os.environ.get("VERCEL"):
    try:
        os.makedirs("/tmp/.cache/py-yfinance", exist_ok=True)
        yf.set_tz_cache_location("/tmp/.cache/py-yfinance")
    except Exception:
        pass
from datetime import date, datetime, timedelta, timezone

precomputer = Precomputer()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    precomputer.start()
    yield
    precomputer.stop()


app = FastAPI(title="SparkleAI Investment Backend", version="4.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ═══ CDN CACHING ═══
# On Vercel every cold instance starts with empty in-memory caches, so a heavy
# page (heatmap, screener, portfolio) used to be rebuilt from Yahoo on most
# requests (8-12 s). Vercel's edge honours s-maxage, so successful GET answers
# are cached there and refreshed in the background (stale-while-revalidate).
# A new deployment starts with an empty edge cache, so report files that ship
# with the deploy can be cached for longer. On a plain server these headers do
# nothing harmful. First matching prefix wins; 0 means do not cache.
CACHE_RULES = (
    ("/precompute/", 0, 0),
    ("/market/", 60, 600),
    ("/news/stock/", 900, 3600),
    ("/news", 300, 1800),
    ("/portfolio/", 1800, 86400),
    ("/research/", 6 * 3600, 86400),
    ("/price/", 60, 300),
    ("/history/", 60, 600),
    ("/full/", 60, 600),
    ("/technical/", 60, 600),
    ("/signal/", 60, 600),
    ("/stock-complete/", 60, 600),
    ("/ask/snapshot/", 60, 600),
    ("/stock-info/", 3600, 86400),
    ("/financials/", 3600, 86400),
    ("/estimates/", 3600, 86400),
    ("/reports/", 300, 3600),  # "new" badges depend on today's date
    ("/fundamental/", 3600, 86400),
    ("/sparkle/", 3600, 86400),
    ("/metrics/", 3600, 86400),
    ("/all-metrics", 3600, 86400),
    ("/companies", 3600, 86400),
    ("/ask/", 3600, 86400),
    ("/data/", 3600, 86400),
)


def cache_header(path: str) -> Optional[str]:
    for prefix, max_age, swr in CACHE_RULES:
        if path.startswith(prefix):
            return f"public, max-age=0, s-maxage={max_age}, stale-while-revalidate={swr}" if max_age else None
    return None


@app.middleware("http")
async def cdn_cache_headers(request: Request, call_next):
    response = await call_next(request)
    # Errors (4xx/5xx) are never cached, and endpoints mark a fallback answer "no-store" themselves.
    if request.method != "GET" or response.status_code != 200 or "cache-control" in response.headers:
        return response
    header = cache_header(request.url.path)
    if not header:
        return response
    if response.headers.get("content-type", "").startswith("application/json"):
        # Several endpoints answer {"error": ...} with status 200; those must not be cached.
        body = b"".join([chunk async for chunk in response.body_iterator])
        if len(body) < 4096 and _is_error_body(body):
            header = "no-store"
        response = Response(content=body, status_code=response.status_code,
                            headers=dict(response.headers), media_type=response.media_type)
    response.headers["Cache-Control"] = header
    # Vercel's edge rewrites Cache-Control on the way out, so repeat it for the
    # frontend proxy, which re-applies it to cache on its own edge.
    response.headers["X-Sparkle-Cache"] = header
    return response


def _is_error_body(body: bytes) -> bool:
    try:
        data = json.loads(body)
    except ValueError:
        return False
    return isinstance(data, dict) and bool(data.get("error"))


@app.exception_handler(NoDataError)
async def no_data_handler(_request: Request, exc: NoDataError):
    return JSONResponse(status_code=404, content={"error": str(exc)})


EARNINGS_OUTPUTS = os.path.join(os.path.dirname(__file__), "outputs")
if os.path.exists(EARNINGS_OUTPUTS):
    app.mount("/data", StaticFiles(directory=EARNINGS_OUTPUTS), name="earnings-data")


def find_company_folder(company: str) -> Optional[str]:
    """Find the exact outputs folder for a company by exact then case-insensitive match."""
    if not os.path.isdir(EARNINGS_OUTPUTS):
        return None
    needle = company.lower().replace("_", " ").strip()
    partial = None
    for entry in sorted(os.listdir(EARNINGS_OUTPUTS)):
        if not os.path.isdir(os.path.join(EARNINGS_OUTPUTS, entry)):
            continue
        entry_lower = entry.lower()
        if entry_lower == needle:
            return entry          # exact match wins immediately
        if partial is None and (needle in entry_lower or entry_lower in needle):
            partial = entry
    return partial


def clean_nans(obj):
    """Recursively replace NaN/Inf floats with None for JSON compliance."""
    if isinstance(obj, dict):
        return {k: clean_nans(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [clean_nans(v) for v in obj]
    elif isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    return obj


# yfinance's multi-ticker download shares global state and is not safe to run
# concurrently; the dashboard fires several market calls at once. Serialise the
# downloads and cache each (tickers, period) result briefly.
_yf_lock = YF_LOCK
_yf_cache: dict = {}
YF_CACHE_TTL = 60  # seconds


def yf_download_cached(tickers, period: str, ttl: int = YF_CACHE_TTL):
    key = (tuple(tickers), period)
    now = time.time()
    hit = _yf_cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    with _yf_lock:
        hit = _yf_cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        raw = yf.download(
            list(tickers),
            period=period,
            interval="1d",
            auto_adjust=True,
            progress=False,
            threads=False,
        )
        if raw is not None and not raw.empty:
            _yf_cache[key] = (time.time(), raw)
        return raw


# A stock page asks for /price, /full and /history within a second or two;
# keep each ticker's history briefly so they share one download.
_hist_cache: dict = {}
HISTORY_CACHE_TTL = 60  # seconds


def stock_history_cached(ticker: str, period: str = "1y"):
    key = (ticker.upper(), period)
    now = time.time()
    hit = _hist_cache.get(key)
    if hit and now - hit[0] < HISTORY_CACHE_TTL:
        return hit[1].copy()
    df = get_stock_history(ticker, period=period)  # raises NoDataError, never cached
    if len(_hist_cache) > 500:
        for k in [k for k, (ts, _) in _hist_cache.items() if now - ts >= HISTORY_CACHE_TTL]:
            _hist_cache.pop(k, None)
    _hist_cache[key] = (time.time(), df)
    return df.copy()


# ═══ HEATMAP DATA ═══

# The stock list (HEATMAP_TICKERS / NAMES / SECTORS) comes from stocks.py.


def compute_heatmap():
    """Fetch live price changes for all Nifty 50 stocks in one batch yfinance call."""
    try:
        ticker_list = list(HEATMAP_TICKERS.values())
        raw = yf_download_cached(ticker_list, "5d")

        # yfinance returns MultiIndex (field, ticker) for multiple tickers
        if isinstance(raw.columns, pd.MultiIndex):
            close_df = raw["Close"].dropna(how="all")
        else:
            return clean_nans({"stocks": [], "error": "Unexpected data format"})

        result = []
        for symbol, yf_ticker in HEATMAP_TICKERS.items():
            try:
                if yf_ticker not in close_df.columns:
                    continue
                prices = close_df[yf_ticker].dropna()
                if len(prices) < 2:
                    continue
                prev = float(prices.iloc[-2])
                curr = float(prices.iloc[-1])
                if prev == 0:
                    continue
                change_pct = ((curr - prev) / prev) * 100
                result.append({
                    "symbol": symbol,
                    "name": HEATMAP_NAMES.get(symbol, symbol),
                    "sector": HEATMAP_SECTORS.get(symbol, "Other"),
                    "price": round(curr, 2),
                    "change_pct": round(change_pct, 2),
                })
            except Exception:
                continue

        # Sort by sector then symbol for consistent grouping
        result.sort(key=lambda x: (x["sector"], x["symbol"]))

        return clean_nans({
            "stocks": result,
            "timestamp": datetime.now().isoformat(),
            "count": len(result),
        })
    except Exception as e:
        return {"error": str(e), "stocks": [], "count": 0}


def compute_indices():
    """Fetch live data for Nifty 50, Sensex, and Bank Nifty."""
    try:
        tickers = {
            "NIFTY 50":   "^NSEI",
            "SENSEX":     "^BSESN",
            "BANK NIFTY": "^NSEBANK",
        }
        raw = yf_download_cached(list(tickers.values()), "5d")
        if isinstance(raw.columns, pd.MultiIndex):
            close_df = raw["Close"].dropna(how="all")
        else:
            return {"error": "Unexpected format", "indices": []}

        result = []
        symbols = ["N", "S", "B"]
        for (name, yf_sym), sym in zip(tickers.items(), symbols):
            try:
                prices = close_df[yf_sym].dropna()
                if len(prices) < 2:
                    continue
                prev = float(prices.iloc[-2])
                curr = float(prices.iloc[-1])
                change_pct = ((curr - prev) / prev) * 100
                change_abs = curr - prev
                result.append({
                    "symbol": sym,
                    "name": name,
                    "value": round(curr, 2),
                    "change_pct": round(change_pct, 2),
                    "change_abs": round(change_abs, 2),
                    "is_positive": change_pct >= 0,
                })
            except Exception:
                continue

        return clean_nans({"indices": result, "timestamp": datetime.now().isoformat()})
    except Exception as e:
        return {"error": str(e), "indices": []}


def compute_most_active():
    """Fetch top 5 most actively traded Nifty 50 stocks by volume."""
    try:
        ticker_list = list(HEATMAP_TICKERS.values())
        raw = yf_download_cached(ticker_list, "5d")
        if not isinstance(raw.columns, pd.MultiIndex):
            return {"error": "Unexpected format", "stocks": []}

        close_df  = raw["Close"].dropna(how="all")
        volume_df = raw["Volume"].dropna(how="all")

        stocks = []
        for symbol, yf_ticker in HEATMAP_TICKERS.items():
            try:
                if yf_ticker not in close_df.columns or yf_ticker not in volume_df.columns:
                    continue
                prices  = close_df[yf_ticker].dropna()
                volumes = volume_df[yf_ticker].dropna()
                if len(prices) < 2 or len(volumes) < 1:
                    continue
                prev = float(prices.iloc[-2])
                curr = float(prices.iloc[-1])
                vol  = float(volumes.iloc[-1])
                if prev == 0:
                    continue
                change_pct = ((curr - prev) / prev) * 100
                stocks.append({
                    "symbol": symbol,
                    "name": HEATMAP_NAMES.get(symbol, symbol),
                    "price": round(curr, 2),
                    "change_pct": round(change_pct, 2),
                    "is_positive": change_pct >= 0,
                    "volume": vol,
                    "volume_fmt": f"{vol/1e7:.1f}Cr" if vol >= 1e7 else f"{vol/1e5:.1f}L",
                })
            except Exception:
                continue

        stocks.sort(key=lambda x: x["volume"], reverse=True)
        top5 = stocks[:5]
        for i, s in enumerate(top5, 1):
            s["rank"] = i
            del s["volume"]  # don't expose raw volume float

        return clean_nans({"stocks": top5, "timestamp": datetime.now().isoformat()})
    except Exception as e:
        return {"error": str(e), "stocks": []}


def compute_screener():
    """
    Compute live technical screener for all Nifty 50 stocks.
    Downloads 1 year of OHLCV in one batch, runs full indicator + signal
    pipeline per stock.
    """
    try:
        ticker_list = list(HEATMAP_TICKERS.values())
        raw = yf_download_cached(ticker_list, "1y")

        if not isinstance(raw.columns, pd.MultiIndex):
            return {"error": "Unexpected data format", "stocks": [], "count": 0}

        stocks = []
        for symbol, yf_ticker in HEATMAP_TICKERS.items():
            try:
                df = pd.DataFrame({
                    "Open":   raw["Open"][yf_ticker],
                    "High":   raw["High"][yf_ticker],
                    "Low":    raw["Low"][yf_ticker],
                    "Close":  raw["Close"][yf_ticker],
                    "Volume": raw["Volume"][yf_ticker],
                }).dropna()

                if len(df) < 55:   # need ≥50 rows for SMA50
                    continue

                indicators = get_indicators(df)
                indicators["candle"] = get_candlestick_pattern(df)
                indicators["crossovers"] = get_crossovers(df)
                sig = generate_signal(indicators)

                curr = float(df["Close"].iloc[-1])
                prev = float(df["Close"].iloc[-2])
                change_pct = ((curr - prev) / prev) * 100 if prev else 0

                sma50  = indicators.get("SMA50")  or 0
                sma200 = indicators.get("SMA200") or 0
                vs_sma50  = round(((curr - sma50)  / sma50)  * 100, 2) if sma50  else None
                vs_sma200 = round(((curr - sma200) / sma200) * 100, 2) if sma200 else None

                macd_bullish = (indicators.get("MACD") or 0) > (indicators.get("MACDSignal") or 0)

                stocks.append({
                    "symbol":        symbol,
                    "name":          HEATMAP_NAMES.get(symbol, symbol),
                    "sector":        HEATMAP_SECTORS.get(symbol, "Other"),
                    "price":         round(curr, 2),
                    "change_pct":    round(change_pct, 2),
                    "is_positive":   change_pct >= 0,
                    "signal":        sig["signal"],
                    "overall_score": sig["overall_score"],
                    "scores":        sig["scores"],
                    "counts":        sig["counts"],
                    "rsi":           indicators.get("RSI"),
                    "macd_bullish":  macd_bullish,
                    "adx":           indicators.get("ADX"),
                    "vs_sma50":      vs_sma50,
                    "vs_sma200":     vs_sma200,
                    "candle":        indicators.get("candle", {}).get("latest"),
                    "candle_type":   indicators.get("candle", {}).get("type"),
                    "volume_20d_avg": round(float(df["Volume"].tail(20).mean()), 0),
                })
            except Exception:
                continue

        stocks.sort(key=lambda x: x["overall_score"], reverse=True)

        return clean_nans({
            "stocks":    stocks,
            "count":     len(stocks),
            "timestamp": datetime.now().isoformat(),
            "cached":    False,
            "cache_age_s": 0,
        })

    except Exception as e:
        return {"error": str(e), "stocks": [], "count": 0}


# ═══ PRECOMPUTED MARKET ENDPOINTS ═══
# Built in the background (see precompute.py) so these answer instantly.

def _has(key):
    return lambda r: isinstance(r, dict) and not r.get("error") and bool(r.get(key))


precomputer.register("indices", compute_indices, _has("indices"), open_every=60, closed_every=600)
precomputer.register("heatmap", compute_heatmap, _has("stocks"), open_every=60, closed_every=600)
precomputer.register("most_active", compute_most_active, _has("stocks"), open_every=60, closed_every=600)
precomputer.register("screener", compute_screener, _has("stocks"), open_every=300, closed_every=1800)


def serve_job(name: str, response: Response):
    """precomputer.serve, but a result that is not good (an error, nothing built yet) is never CDN-cached."""
    result, age = precomputer.serve(name)
    if not precomputer.jobs[name].is_good(result):
        response.headers["Cache-Control"] = "no-store"
    return result, age


# ═══ PORTFOLIO ANALYTICS ═══
# Real factor scores, betas, alphas, daily returns and cointegrated pairs for
# the Portfolio page (see portfolio_analytics.py). Prices move slowly enough
# at this horizon that refreshing every 30-60 minutes is plenty.

def _fundamentals_for(symbol: str) -> dict:
    info = get_stock_info(HEATMAP_TICKERS[symbol])
    return (info or {}).get("metrics") or {}


def compute_portfolio_analytics():
    try:
        tickers = list(HEATMAP_TICKERS.values()) + [portfolio_analytics.BENCHMARK]
        raw = yf_download_cached(tickers, "2y", ttl=1800)
        if raw is None or raw.empty or not isinstance(raw.columns, pd.MultiIndex):
            return {"error": "No price history from Yahoo Finance"}
        closes = raw["Close"].dropna(how="all")
        with ThreadPoolExecutor(max_workers=8) as pool:
            fundamentals = dict(zip(HEATMAP_TICKERS, pool.map(_fundamentals_for, HEATMAP_TICKERS)))
        result = portfolio_analytics.build_analytics(closes, fundamentals, HEATMAP_TICKERS, HEATMAP_SECTORS)
        result["timestamp"] = datetime.now().isoformat()
        return clean_nans(result)
    except Exception as e:
        return {"error": str(e)}


precomputer.register("portfolio", compute_portfolio_analytics, _has("stocks"), open_every=1800, closed_every=3600)


@app.get("/portfolio/analytics")
def get_portfolio_analytics(response: Response):
    return serve_job("portfolio", response)[0]


# Report scores that say something about future value, rather than about the
# past price (which the market-implied returns already reflect).
VIEW_SOURCES = (
    ("EC", "Investment Synthesis", "Latest earnings call"),
    ("AR", "Investment Synthesis", "Latest annual report"),
    ("SR", "Valuation", "Sparkle Report valuation"),
    ("SR", "Analyst views", "Sparkle Report analyst views"),
)


@app.get("/portfolio/views")
def get_portfolio_views(response: Response):
    """One Sparkle conviction score (0-100, 50 = neutral) per stock, for Black-Litterman views."""
    views = {}
    for symbol in HEATMAP_TICKERS:
        scores = knowledge.scores(symbol)
        parts = []
        for doc_type, section, label in VIEW_SOURCES:
            entry = ((scores.get(doc_type) or {}).get("scores") or {}).get(section)
            if entry and isinstance(entry.get("score"), (int, float)):
                parts.append({"source": label, "period": scores[doc_type]["period"],
                              "score": round(float(entry["score"]), 1), "label": entry.get("label")})
        if parts:
            views[symbol] = {"score": round(sum(p["score"] for p in parts) / len(parts), 1),
                             "sources": parts, "coverage": round(len(parts) / len(VIEW_SOURCES), 2)}
    cal, _ = serve_job("calibration", response)  # no calibration yet: don't cache, so it fills in
    calibrated = (cal or {}).get("views") or {}
    for symbol, v in views.items():
        if symbol in calibrated:
            v["calibrated"] = calibrated[symbol]
    return {"views": views, "neutral": 50, "sources": [s[2] for s in VIEW_SOURCES],
            "calibration": {k: cal.get(k) for k in ("as_of", "horizon_days", "sources", "summary")} if cal and not cal.get("error") else None}


# ---------- Research: do Sparkle's document scores predict returns? (see research.py) ----------

def _research_inputs():
    tickers = list(HEATMAP_TICKERS.values()) + [portfolio_analytics.BENCHMARK]
    raw = yf_download_cached(tickers, "3y", ttl=6 * 3600)
    if raw is None or raw.empty or not isinstance(raw.columns, pd.MultiIndex):
        raise RuntimeError("No price history from Yahoo Finance")
    closes = raw["Close"].dropna(how="all").rename(columns={t: s for s, t in HEATMAP_TICKERS.items()}).ffill()
    events = research.build_events(knowledge.load().docs, knowledge.folder_to_symbol)
    return closes, research.add_forward_returns(events, closes, portfolio_analytics.BENCHMARK)


def compute_calibration():
    try:
        closes, events = _research_inputs()
        as_of = closes.index[-1]
        cal = research.calibrate(events, as_of)
        return clean_nans({
            "as_of": as_of.strftime("%Y-%m-%d"),
            "horizon_days": research.HORIZON,
            "summary": research.event_summary(events),
            "sources": list(cal.values()),
            "views": research.calibrated_views(events, cal, as_of + pd.Timedelta(days=1)),
        })
    except Exception as e:
        return {"error": str(e)}


def compute_research():
    try:
        closes, events = _research_inputs()
        analytics, _ = precomputer.serve("portfolio")
        caps = {s: v.get("market_cap") for s, v in ((analytics or {}).get("stocks") or {}).items()}
        bt = research.run_backtest(closes, portfolio_analytics.BENCHMARK, caps, events)
        cal = research.calibrate(events, closes.index[-1])
        # How the calibration looked at each rebalance: evidence accumulating over time.
        history = []
        for entry in bt["log"]:
            c = research.calibrate(events, pd.Timestamp(entry["date"]))
            history.append({"date": entry["date"], "views_used": entry["views_used"],
                            "ic": {k: v["used_ic"] for k, v in c.items()}})
        bt["calibration"] = {"as_of": closes.index[-1].strftime("%Y-%m-%d"), "horizon_days": research.HORIZON,
                             "summary": research.event_summary(events), "sources": list(cal.values()),
                             "history": history}
        bt["timestamp"] = datetime.now().isoformat()
        return clean_nans(bt)
    except Exception as e:
        return {"error": str(e)}


precomputer.register("calibration", compute_calibration, _has("sources"), open_every=6 * 3600, closed_every=12 * 3600)
precomputer.register("research", compute_research, _has("strategies"), open_every=6 * 3600, closed_every=12 * 3600)


@app.get("/research/backtest")
def get_research_backtest(response: Response):
    return serve_job("research", response)[0]


@app.get("/market/heatmap")
def get_market_heatmap(response: Response):
    return serve_job("heatmap", response)[0]


@app.get("/market/indices")
def get_market_indices(response: Response):
    return serve_job("indices", response)[0]


@app.get("/market/most-active")
def get_most_active(response: Response):
    return serve_job("most_active", response)[0]


@app.get("/market/screener")
def get_screener(response: Response):
    result, age = serve_job("screener", response)
    if age is None:
        return result
    return {**result, "cached": True, "cache_age_s": int(age)}


@app.get("/precompute/status")
def precompute_status():
    """What is ready, how old it is and the last error; for checking the background job."""
    return precomputer.status()


@app.get("/")
def home():
    companies = 0
    analyses = 0
    if os.path.isdir(EARNINGS_OUTPUTS):
        for company in os.listdir(EARNINGS_OUTPUTS):
            company_path = os.path.join(EARNINGS_OUTPUTS, company)
            if not os.path.isdir(company_path):
                continue
            companies += 1
            for cat in ("EC", "AR"):
                cat_path = os.path.join(company_path, cat)
                if os.path.isdir(cat_path):
                    analyses += sum(os.path.isdir(os.path.join(cat_path, p)) for p in os.listdir(cat_path))
    return {"message": "SparkleAI v4.0", "companies": companies, "total_analyses": analyses}


# ═══ TECHNICAL ═══

@app.get("/price/{ticker}")
def price(ticker: str):
    return _cached("price", ticker, get_stock_price, ttl=PRICE_CACHE_TTL)

HISTORY_PERIODS = {"1mo", "3mo", "6mo", "1y", "2y", "5y"}


@app.get("/history/{ticker}")
def price_history(ticker: str, period: str = "3mo"):
    """Daily OHLCV rows, newest first."""
    if period not in HISTORY_PERIODS:
        period = "3mo"
    df = stock_history_cached(ticker, period=period)
    rows = []
    prev_close = None
    for idx, r in df.iterrows():
        close = float(r["Close"])
        rows.append({
            "date": idx.strftime("%Y-%m-%d"),
            "open": round(float(r["Open"]), 2),
            "high": round(float(r["High"]), 2),
            "low": round(float(r["Low"]), 2),
            "close": round(close, 2),
            "volume": int(r["Volume"]) if r["Volume"] == r["Volume"] else 0,
            "change_pct": round((close - prev_close) / prev_close * 100, 2) if prev_close else None,
        })
        prev_close = close
    rows.reverse()
    return clean_nans({"symbol": ticker, "period": period, "rows": rows})


@app.get("/technical/{ticker}")
def technical_analysis(ticker: str):
    df = stock_history_cached(ticker)
    indicators = get_indicators(df)
    indicators["candle"] = get_candlestick_pattern(df)
    indicators["crossovers"] = get_crossovers(df)
    return clean_nans(indicators)

@app.get("/signal/{ticker}")
def signal(ticker: str):
    df = stock_history_cached(ticker)
    indicators = get_indicators(df)
    indicators["candle"] = get_candlestick_pattern(df)
    indicators["crossovers"] = get_crossovers(df)
    return clean_nans(generate_signal(indicators))

@app.get("/full/{ticker}")
def full_analysis(ticker: str):
    df = stock_history_cached(ticker)
    indicators = get_indicators(df)
    indicators["candle"] = get_candlestick_pattern(df)
    indicators["crossovers"] = get_crossovers(df)
    sig = generate_signal(indicators)
    return clean_nans({"indicators": indicators, "signal": sig})


# ═══ FUNDAMENTAL (Earnings Call Data) ═══

@app.get("/fundamental/manifest")
def get_manifest():
    p = os.path.join(EARNINGS_OUTPUTS, "manifest.json")
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"error": "Manifest not found"}

_MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def _period_sort_key(period: str):
    """Chronological key for period folders like 'NOV25' (EC) or 'FY25' (AR)."""
    p = period.upper()
    m = re.fullmatch(r"([A-Z]{3})(\d{2})", p)
    if m and m.group(1) in _MONTHS:
        return (int(m.group(2)), _MONTHS[m.group(1)])
    m = re.fullmatch(r"FY(\d{2,4})", p)
    if m:
        return (int(m.group(1)[-2:]), 13)
    return (-1, 0)


@app.get("/fundamental/{company}/list")
def list_company_reports(company: str):
    """Return available Earnings Calls (EC) and Annual Reports (AR) for a company."""
    folder = find_company_folder(company)
    if not folder:
        return {"company": company, "earnings_calls": [], "annual_reports": []}

    def _periods(cat: str):
        path = os.path.join(EARNINGS_OUTPUTS, folder, cat)
        if not os.path.isdir(path):
            return []
        return sorted(
            [p for p in os.listdir(path) if os.path.isdir(os.path.join(path, p))],
            key=_period_sort_key,
            reverse=True,
        )

    return {
        "company": folder,
        "earnings_calls": [{"period": p, "label": p} for p in _periods("EC")],
        "annual_reports":  [{"period": p, "label": p} for p in _periods("AR")],
    }

@app.get("/fundamental/{company}/{category}/{period}")
def get_beginner_analysis(company: str, category: str, period: str):
    """Return beginner.json for outputs/{company}/{category}/{period}/.
    category must be EC or AR — guard against the old {quarter_fy} catch-all
    routing here by checking the value."""
    if category.upper() not in ("EC", "AR"):
        return {"error": f"Unknown category '{category}' (expected EC or AR)"}
    folder = find_company_folder(company)
    if not folder:
        return {"error": f"Company '{company}' not found"}
    cat = category.upper()
    fp = os.path.join(EARNINGS_OUTPUTS, folder, cat, period, "beginner.json")
    if not os.path.exists(fp):
        return {"error": f"No data for {company} / {category} / {period}"}
    with open(fp, "r", encoding="utf-8") as f:
        return json.load(f)

@app.get("/fundamental/{company}")
def get_company_analyses(company: str):
    p = os.path.join(EARNINGS_OUTPUTS, "manifest.json")
    if not os.path.exists(p):
        return {"error": "Manifest not found"}
    with open(p, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    results = [e for e in manifest.get("analyses", []) if company.lower() in e.get("company", "").lower()]
    results.sort(key=lambda x: (x.get("fiscal_year") or "", x.get("quarter") or ""), reverse=True)
    return {"company": company, "total": len(results), "analyses": results}

def _legacy_quarter_analysis(company: str, quarter_fy: str):
    """Shared logic for the old quarter-based analysis lookup."""
    company_folder = company.replace(" ", "_")
    output_dir = os.path.join(EARNINGS_OUTPUTS, company_folder, quarter_fy)
    if not os.path.exists(output_dir):
        output_dir = os.path.join(EARNINGS_OUTPUTS, company, quarter_fy)
    if not os.path.exists(output_dir):
        return {"error": f"No analysis found for {company} {quarter_fy}"}
    result = {}
    files = {"esg": "esg_analysis.json", "sentiment": "sentiment_analysis.json",
             "speaker": "speaker_analysis.json", "summary": "summary_analysis.json",
             "metrics": "metrics.json"}
    for key, filename in files.items():
        filepath = os.path.join(output_dir, filename)
        if os.path.exists(filepath):
            with open(filepath, "r", encoding="utf-8") as f:
                result[key] = json.load(f)
    report_path = os.path.join(output_dir, "summary_report.md")
    if os.path.exists(report_path):
        with open(report_path, "r", encoding="utf-8") as f:
            result["report_markdown"] = f.read()
    manifest_path = os.path.join(EARNINGS_OUTPUTS, "manifest.json")
    if os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        for entry in manifest.get("analyses", []):
            ef = entry.get("company", "").replace(" ", "_")
            eq = (entry.get("quarter") or "") + "_" + (entry.get("fiscal_year") or "")
            if ef == company_folder and eq == quarter_fy:
                result["headline"] = entry.get("headline", {})
                result["quarter"] = entry.get("quarter")
                result["fiscal_year"] = entry.get("fiscal_year")
                break
    return result

@app.get("/fundamental/{company}/{quarter_fy}")
def get_quarter_analysis(company: str, quarter_fy: str):
    return _legacy_quarter_analysis(company, quarter_fy)


# ═══ SPARKLE REPORTS (fortnightly, generated by sparkle_backend_sr --sparkle) ═══
# outputs/{Company}/SR/{YYYY-MM-DD}/sparkle.json

_SR_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _sparkle_dir(company: str):
    folder = find_company_folder(company)
    if not folder:
        return None, None
    return folder, os.path.join(EARNINGS_OUTPUTS, folder, "SR")


def _read_sparkle(sr_dir: str, date: str):
    fp = os.path.join(sr_dir, date, "sparkle.json")
    if not os.path.exists(fp):
        return None
    with open(fp, "r", encoding="utf-8") as f:
        return json.load(f)


@app.get("/sparkle/{company}/list")
def list_sparkle_reports(company: str):
    """Every Sparkle Report for a company, newest first, with headline and section scores for trends."""
    folder, sr_dir = _sparkle_dir(company)
    if not folder or not os.path.isdir(sr_dir):
        return {"company": folder or company, "reports": []}
    reports = []
    for date in sorted((d for d in os.listdir(sr_dir) if _SR_DATE.match(d)), reverse=True):
        data = _read_sparkle(sr_dir, date)
        if not data:
            continue
        reports.append({
            "date": date,
            "headline": (data.get("summary") or {}).get("headline"),
            "scores": data.get("scores") or {},
            "has_pdf": os.path.exists(os.path.join(sr_dir, date, "report.pdf")),
        })
    return clean_nans({"company": folder, "reports": reports})


@app.get("/sparkle/{company}/{date}")
def get_sparkle_report(company: str, date: str):
    """One Sparkle Report by date, or the newest with date=latest."""
    folder, sr_dir = _sparkle_dir(company)
    if not folder or not os.path.isdir(sr_dir):
        return JSONResponse(status_code=404, content={"error": f"No Sparkle Reports for '{company}' yet"})
    if date == "latest":
        dates = sorted((d for d in os.listdir(sr_dir) if _SR_DATE.match(d)), reverse=True)
        if not dates:
            return JSONResponse(status_code=404, content={"error": f"No Sparkle Reports for '{company}' yet"})
        date = dates[0]
    if not _SR_DATE.match(date):
        return JSONResponse(status_code=400, content={"error": "Date must look like YYYY-MM-DD or 'latest'"})
    data = _read_sparkle(sr_dir, date)
    if data is None:
        return JSONResponse(status_code=404, content={"error": f"No Sparkle Report for '{company}' on {date}"})
    data["pdf_url"] = (f"/data/{urllib.parse.quote(folder)}/SR/{date}/report.pdf"
                       if os.path.exists(os.path.join(sr_dir, date, "report.pdf")) else None)
    return clean_nans(data)


# ═══ REPORTS LIST ═══

@app.get("/reports/list")
def list_reports():
    """Recursively scan outputs/ for report.pdf files and return metadata + URL."""
    reports = []
    if not os.path.isdir(EARNINGS_OUTPUTS):
        return {"total": 0, "reports": []}
    for company in sorted(os.listdir(EARNINGS_OUTPUTS)):
        company_path = os.path.join(EARNINGS_OUTPUTS, company)
        if not os.path.isdir(company_path):
            continue
        for category in ("EC", "AR"):
            cat_path = os.path.join(company_path, category)
            if not os.path.isdir(cat_path):
                continue
            for period in sorted(os.listdir(cat_path)):
                period_path = os.path.join(cat_path, period)
                if not os.path.isdir(period_path):
                    continue
                if os.path.exists(os.path.join(period_path, "report.pdf")):
                    pdf_url = f"/data/{urllib.parse.quote(company)}/{category}/{urllib.parse.quote(period)}/report.pdf"
                    reports.append({
                        "company_name": company,
                        "category": category,
                        "period": period,
                        "pdf_url": pdf_url,
                    })
    return {"total": len(reports), "reports": reports}


# ═══ NEW: METRICS ENDPOINTS ═══

@app.get("/metrics/{company}")
def get_company_metrics(company: str):
    p = os.path.join(EARNINGS_OUTPUTS, "all_metrics.json")
    if not os.path.exists(p):
        return {"error": "all_metrics.json not found"}
    with open(p, "r", encoding="utf-8") as f:
        all_data = json.load(f)
    results = [e for e in all_data if company.lower() in e.get("company", "").lower()]
    results.sort(key=lambda x: (x.get("fiscal_year") or "", x.get("quarter") or ""), reverse=True)
    return {"company": company, "total": len(results), "quarters": results}

@app.get("/metrics/{company}/{quarter_fy}")
def get_quarter_metrics(company: str, quarter_fy: str):
    cf = company.replace(" ", "_")
    p = os.path.join(EARNINGS_OUTPUTS, cf, quarter_fy, "metrics.json")
    if not os.path.exists(p):
        p = os.path.join(EARNINGS_OUTPUTS, company, quarter_fy, "metrics.json")
    if not os.path.exists(p):
        return {"error": f"No metrics for {company} {quarter_fy}"}
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)

@app.get("/all-metrics")
def get_all_metrics():
    p = os.path.join(EARNINGS_OUTPUTS, "all_metrics.json")
    if not os.path.exists(p):
        return {"error": "all_metrics.json not found"}
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)

@app.get("/companies")
def get_all_companies():
    p = os.path.join(EARNINGS_OUTPUTS, "manifest.json")
    if not os.path.exists(p):
        return {"error": "Manifest not found"}
    with open(p, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    companies = {}
    for entry in manifest.get("analyses", []):
        name = entry.get("company", "")
        if name not in companies:
            companies[name] = {"name": name, "folder": name.replace(" ", "_"), "quarters": [], "latest_headline": None}
        qfy = f"{entry.get('quarter') or ''}_{entry.get('fiscal_year') or ''}"
        companies[name]["quarters"].append(qfy)
        if companies[name]["latest_headline"] is None:
            companies[name]["latest_headline"] = entry.get("headline", {})
    result = sorted(companies.values(), key=lambda x: x["name"])
    return {"total": len(result), "companies": result}


# ═══ FINANCIAL DATA (yfinance) ═══

# Company fundamentals change at most daily but each Yahoo call takes seconds,
# so keep results for a while. Errors are not cached.
_fund_cache: dict = {}
FUND_CACHE_TTL = 600
PRICE_CACHE_TTL = 30


def _cached(kind: str, ticker: str, fn, ttl: int = FUND_CACHE_TTL):
    key = (kind, ticker.upper())
    hit = _fund_cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    value = clean_nans(fn(ticker))
    if isinstance(value, dict) and not value.get("error"):
        _fund_cache[key] = (time.time(), value)
    return value


@app.get("/stock-info/{ticker}")
def stock_info(ticker: str):
    return _cached("info", ticker, get_stock_info)

@app.get("/financials/{ticker}")
def financials(ticker: str):
    return _cached("financials", ticker, get_financials)

@app.get("/estimates/{ticker}")
def estimates(ticker: str):
    return _cached("estimates", ticker, get_estimates)

@app.get("/stock-complete/{ticker}")
def stock_complete(ticker: str):
    info = get_stock_info(ticker)
    try:
        df = stock_history_cached(ticker)
        ind = get_indicators(df)
        ind["candle"] = get_candlestick_pattern(df)
        ind["crossovers"] = get_crossovers(df)
        technical = {"indicators": ind, "signal": generate_signal(ind)}
    except Exception as e:
        technical = {"error": str(e)}
    try:
        fin = get_financials(ticker)
    except Exception as e:
        fin = {"error": str(e)}
    try:
        est = get_estimates(ticker)
    except Exception as e:
        est = {"error": str(e)}
    return clean_nans({"info": info, "technical": technical, "financials": fin, "estimates": est})


# ═══ NEWS ENDPOINT (Google News RSS — category-based) ═══

def parse_time_ago(pub_date_str):
    try:
        dt = datetime.strptime(pub_date_str.strip(), "%a, %d %b %Y %H:%M:%S %Z")
        dt = dt.replace(tzinfo=timezone.utc)
        diff = datetime.now(timezone.utc) - dt
        mins = int(diff.total_seconds() / 60)
        if mins < 60:
            return f"{mins} min ago"
        hours = mins // 60
        if hours < 24:
            return f"{hours} hr ago"
        days = hours // 24
        return f"{days}d ago"
    except Exception:
        return "recently"

def parse_pub_date(pub_date_str):
    """Returns datetime object or None"""
    try:
        dt = datetime.strptime(pub_date_str.strip(), "%a, %d %b %Y %H:%M:%S %Z")
        return dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None

def fetch_rss(query, category, count=2):
    try:
        # Add 'when:1d' to force results from last 24 hours
        full_query = f"{query} when:1d"
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(full_query)}&hl=en-IN&gl=IN&ceid=IN:en"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        response = urllib.request.urlopen(req, timeout=8)
        xml_data = response.read().decode("utf-8")
        root = ET.fromstring(xml_data)

        articles = []
        seen_titles = set()
        now = datetime.now(timezone.utc)

        for item in root.findall(".//item"):
            if len(articles) >= count:
                break
            title = item.findtext("title", "")
            link = item.findtext("link", "")
            pub_date = item.findtext("pubDate", "")
            source_match = re.search(r" - (.+)$", title)
            source = source_match.group(1) if source_match else "Google News"
            clean_title = re.sub(r" - [^-]+$", "", title).strip()

            # Skip old articles (older than 48 hours)
            dt = parse_pub_date(pub_date)
            if dt:
                age_hours = (now - dt).total_seconds() / 3600
                if age_hours > 48:
                    continue

            # Skip duplicates
            title_key = clean_title[:50].lower()
            if title_key in seen_titles:
                continue
            seen_titles.add(title_key)

            articles.append({
                "title": clean_title,
                "link": link,
                "source": source,
                "time": parse_time_ago(pub_date),
                "category": category,
                "_dt": dt,
            })
        return articles
    except Exception:
        return []

def compute_news():
    try:
        categories = [
            ("stock market India today Nifty Sensex", "Market", 2),
            ("RBI SEBI policy regulation India today", "Policy", 1),
            ("India company quarterly results earnings today", "Earnings", 1),
            ("IT banking pharma auto sector stocks India today", "Sector", 1),
            ("crude oil gold commodity price India today", "Commodities", 1),
            ("FII DII buying selling India stocks today", "Market", 1),
            ("IPO listing India stock exchange today", "Market", 1),
        ]

        # Fetch the feeds in parallel; results keep the category order.
        with ThreadPoolExecutor(max_workers=len(categories)) as pool:
            feeds = list(pool.map(lambda c: fetch_rss(*c), categories))

        all_articles = []
        seen = set()
        for items in feeds:
            for item in items:
                key = item["title"][:50].lower()
                if key not in seen:
                    seen.add(key)
                    all_articles.append(item)

        # Sort by most recent first
        all_articles.sort(key=lambda x: x.get("_dt") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)

        # Remove internal _dt field before returning
        for a in all_articles:
            a.pop("_dt", None)

        return {"articles": all_articles[:8], "count": len(all_articles[:8])}
    except Exception as e:
        return {"articles": [], "error": str(e)}


precomputer.register("news", compute_news, _has("articles"), open_every=300, closed_every=300)


@app.get("/news")
def get_news(response: Response):
    return serve_job("news", response)[0]


# ═══ STOCK NEWS ═══

_stock_news_cache: dict = {}
STOCK_NEWS_TTL = 900        # 15 minutes
STOCK_NEWS_EMPTY_TTL = 300  # a quiet feed is checked again sooner


@app.get("/news/stock/{symbol}")
def get_stock_news(symbol: str):
    """Last week's headlines that name this company, newest first, each with a rough tone."""
    stock = find_stock(symbol)
    if not stock:
        return JSONResponse(status_code=404, content={"error": f"'{symbol}' is not in the covered stock list"})
    key = stock["symbol"]
    hit = _stock_news_cache.get(key)
    if hit and time.time() - hit[0] < (STOCK_NEWS_TTL if hit[1]["articles"] else STOCK_NEWS_EMPTY_TTL):
        return hit[1]
    result = stock_news.stock_news(stock)
    if not result.get("error"):
        _stock_news_cache[key] = (time.time(), result)
    elif hit:
        return hit[1]  # feed down: keep showing the last good headlines
    return result


# ═══ NEW-REPORT BADGES ═══

SPARKLE_NEW_DAYS = 14   # a Sparkle Report is "new" for one fortnightly cycle
REGISTRY_NEW_DAYS = 14  # an EC/AR report is "new" this long after the generator finished it
REGISTRY_FILE = os.path.join(EARNINGS_OUTPUTS, "registry.json")  # optional copy of the generator's registry

_fresh_cache: dict = {"ts": 0.0, "day": None, "value": None}
FRESH_CACHE_TTL = 300


def _ec_month(period: str):
    m = re.fullmatch(r"([A-Z]{3})(\d{2})", period.upper())
    if m and m.group(1) in _MONTHS:
        return 2000 + int(m.group(2)), _MONTHS[m.group(1)]
    return None


def _registry_finished():
    """{(folder, 'EC'|'AR', period): finished date} from outputs/registry.json, if present."""
    if not os.path.exists(REGISTRY_FILE):
        return {}
    try:
        with open(REGISTRY_FILE, encoding="utf-8") as f:
            entries = json.load(f)
    except Exception:
        return {}
    out = {}
    for e in (entries.values() if isinstance(entries, dict) else entries):
        if not isinstance(e, dict):
            continue
        steps = e.get("steps") or {}
        done = (steps.get("beginner") or {}) if (steps.get("beginner") or {}).get("status") == "success" else {}
        ts = done.get("timestamp")
        if not (ts and e.get("stock") and e.get("period") and e.get("doc_type")):
            continue
        try:
            finished = datetime.fromisoformat(ts.replace("Z", "+00:00")).date()
        except ValueError:
            continue
        out[(e["stock"], e["doc_type"].upper(), str(e["period"]).upper())] = finished
    return out


def compute_fresh_reports(today: date) -> dict:
    """New reports per stock symbol.

    - Sparkle Report: dated within the last SPARKLE_NEW_DAYS days.
    - Earnings call / annual report: finished by the generator within
      REGISTRY_NEW_DAYS (needs outputs/registry.json). Without the registry an
      earnings call counts as new when it was filed this month or last month.
    """
    finished = _registry_finished()
    this_month = (today.year, today.month)
    last_month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
    symbols = {}
    for stock in STOCKS:
        folder = stock.get("folder")
        if not folder or not os.path.isdir(os.path.join(EARNINGS_OUTPUTS, folder)):
            continue
        base = os.path.join(EARNINGS_OUTPUTS, folder)
        found = []

        sr_dir = os.path.join(base, "SR")
        if os.path.isdir(sr_dir):
            dates = sorted((d for d in os.listdir(sr_dir)
                            if _SR_DATE.match(d) and os.path.exists(os.path.join(sr_dir, d, "sparkle.json"))),
                           reverse=True)
            if dates:
                try:
                    d = date.fromisoformat(dates[0])
                except ValueError:
                    d = None
                if d and timedelta(0) <= today - d <= timedelta(days=SPARKLE_NEW_DAYS):
                    found.append({"kind": "sparkle", "label": "Sparkle Report", "period": dates[0]})

        for cat, kind, label in (("EC", "ec", "Earnings call"), ("AR", "ar", "Annual report")):
            cat_dir = os.path.join(base, cat)
            if not os.path.isdir(cat_dir):
                continue
            periods = sorted((p for p in os.listdir(cat_dir) if os.path.isdir(os.path.join(cat_dir, p))),
                             key=_period_sort_key, reverse=True)
            for period in periods:
                done = finished.get((folder, cat, period.upper()))
                if done is not None:
                    is_new = timedelta(0) <= today - done <= timedelta(days=REGISTRY_NEW_DAYS)
                else:
                    is_new = cat == "EC" and _ec_month(period) in (this_month, last_month)
                if is_new:
                    found.append({"kind": kind, "label": label, "period": period})
                    break  # the newest new one is enough for a badge

        if found:
            symbols[stock["symbol"]] = found
    return {
        "as_of": today.isoformat(),
        "rules": {"sparkle_days": SPARKLE_NEW_DAYS, "registry_days": REGISTRY_NEW_DAYS,
                  "registry": os.path.exists(REGISTRY_FILE)},
        "symbols": symbols,
    }


@app.get("/reports/fresh")
def get_fresh_reports():
    """Which stocks have a new Sparkle Report, earnings-call or annual-report analysis."""
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()  # IST
    c = _fresh_cache
    if c["value"] is not None and c["day"] == today and time.time() - c["ts"] < FRESH_CACHE_TTL:
        return c["value"]
    value = compute_fresh_reports(today)
    c.update(ts=time.time(), day=today, value=value)
    return value



# ═══ ASK SPARKLE ═══
# Compact, model-friendly views of the app's data for the Ask Sparkle
# assistant (frontend/app/api/ask). Each answer stays small so a language
# model can read several in one turn.

knowledge = ask_knowledge.Knowledge(EARNINGS_OUTPUTS, {s["folder"]: s["symbol"] for s in STOCKS})


@app.get("/ask/catalog")
def ask_catalog():
    """Which companies have which reports."""
    return {"companies": knowledge.catalog()}


@app.get("/ask/search")
def ask_search(q: str, company: Optional[str] = None, doc_type: Optional[str] = None, limit: int = 6):
    limit = max(1, min(int(limit), 10))
    if doc_type and doc_type.upper() not in ask_knowledge.DOC_TYPES:
        doc_type = None
    return {"query": q, "results": knowledge.search(q[:300], company=company, doc_type=doc_type, limit=limit)}


@app.get("/ask/report")
def ask_report(company: str, doc_type: str = "EC", period: Optional[str] = None, sections: Optional[str] = None):
    wanted = [x.strip() for x in sections.split(",") if x.strip()] if sections else None
    return clean_nans(knowledge.report(company, doc_type, period, wanted))


def _technical_summary(ticker: str) -> dict:
    data = full_analysis(ticker)
    ind, sig = data.get("indicators") or {}, data.get("signal") or {}
    keep = ("price", "RSI", "MACD", "MACDSignal", "ADX", "SMA50", "SMA200", "EMA20", "stochK", "MFI")
    return {
        "signal": sig.get("signal"),
        "score": sig.get("overall_score"),
        "indicator_votes": sig.get("counts"),
        "category_scores": sig.get("scores"),
        "indicators": {k: (round(ind[k], 2) if isinstance(ind.get(k), (int, float)) else ind.get(k)) for k in keep if k in ind},
        "candle": (ind.get("candle") or {}).get("latest"),
        "crossovers": {k: v.get("status") for k, v in (ind.get("crossovers") or {}).items() if isinstance(v, dict)},
    }


SNAPSHOT_BUDGET_S = 12

@app.get("/ask/snapshot/{symbol}")
def ask_snapshot(symbol: str):
    """Everything worth knowing about one listed stock in one small payload."""
    stock = find_stock(symbol)
    if not stock:
        return {"error": f"{symbol} is not one of the Nifty 50 stocks SparkleAI covers."}
    ticker = stock["yahoo"]

    def safe(fn):
        try:
            return clean_nans(fn())
        except Exception as e:  # one failing source must not sink the others
            return {"error": str(e)}

    def one_year():
        r = stock_history_cached(ticker, "1y")["Close"].pct_change().dropna()
        m = stock_history_cached(portfolio_analytics.BENCHMARK, "1y")["Close"].pct_change().dropna()
        st = portfolio_analytics.stock_stats(r, m)
        return {k: round(v, 4) for k, v in st.items()}

    # Yahoo occasionally stalls a request for 30s or more. Give the sources a
    # shared time budget and answer with whatever arrived; a slow source is
    # reported as unavailable instead of holding up the whole answer.
    pool = ThreadPoolExecutor(max_workers=4)
    futures = {
        "price": pool.submit(safe, lambda: _cached("price", ticker, get_stock_price, ttl=PRICE_CACHE_TTL)),
        "info": pool.submit(safe, lambda: _cached("info", ticker, get_stock_info)),
        "tech": pool.submit(safe, lambda: _technical_summary(ticker)),
        "year": pool.submit(safe, one_year),
    }
    deadline = time.time() + SNAPSHOT_BUDGET_S
    got = {}
    for key, fut in futures.items():
        try:
            got[key] = fut.result(timeout=max(0.1, deadline - time.time()))
        except Exception:
            got[key] = {"error": "Data source was too slow to answer; try again shortly."}
    pool.shutdown(wait=False)
    price, info, tech, year = got["price"], got["info"], got["tech"], got["year"]

    # Factor ranks need all 50 stocks; include them when that run is cached.
    analytics = precomputer.jobs["portfolio"].value or {}
    factors = ((analytics.get("stocks") or {}).get(stock["symbol"]) or {}).get("factors")
    return clean_nans({
        "symbol": stock["symbol"],
        "name": stock["name"],
        "sector": stock["sector"],
        "price": price,
        "fundamentals": (info or {}).get("metrics") if isinstance(info, dict) and not info.get("error") else info,
        "industry": (info or {}).get("industry") if isinstance(info, dict) else None,
        "fifty_two_week": {k: ((info or {}).get("price") or {}).get(k) for k in ("fifty_two_week_low", "fifty_two_week_high")}
        if isinstance(info, dict) and not info.get("error") else None,
        "technical": tech,
        "one_year_vs_nifty50": {**year, "note": "ret_1y and vol annualised; beta and Jensen's alpha vs the Nifty 50 at 6.5% risk-free"}
        if isinstance(year, dict) and not year.get("error") else year,
        "factor_percentiles": factors,
        "report_scores": knowledge.scores(stock["folder"]),
        "links": {"stock_page": f"/stock/{stock['symbol']}", "intelligence": f"/stock/{stock['symbol']}/intelligence",
                  "sparkle_report": f"/stock/{stock['symbol']}/sparkle"},
    })

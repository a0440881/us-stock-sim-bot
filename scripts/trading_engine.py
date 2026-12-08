import json
import math
import os
import re
from datetime import datetime, timezone, timedelta
import yfinance as yf
import pandas as pd

TZ_ASIA = timezone(timedelta(hours=8))
NOW = datetime.now(TZ_ASIA)
TODAY_STR = NOW.strftime("%Y-%m-%d")
IS_SATURDAY = NOW.weekday() == 5

WATCHLIST_TICKERS = [
    "NVDA", "MSFT", "GOOGL", "AAPL", "TSLA",
    "MU", "ISRG", "BAC", "KO", "SPY"
]
MAX_POS_PCT = 0.20
STOP_LOSS_PCT = -0.07
TRAIL_ACTIVATE = 0.12
TRAIL_DROP = 0.05

DATA_PATH = "public/data.json"
HTML_PATH = "public/index.html"


def safe_num(val, digits=2, default=0.0):
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return round(f, digits)
    except Exception:
        return default


def calc_rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(window=period).mean()
    loss = (-delta.clip(upper=0)).rolling(window=period).mean()
    rs = gain / loss.replace(0, float("nan"))
    rsi = 100 - (100 / (1 + rs))
    valid_rsi = rsi.dropna()
    if valid_rsi.empty:
        return 50.0
    return safe_num(valid_rsi.iloc[-1], 1, 50.0)


def load_data():
    if not os.path.exists(DATA_PATH):
        return {
            "lastUpdated": TODAY_STR,
            "cash": 100000.00,
            "navHistory": [{"date": TODAY_STR, "nav": 100000.00}],
            "watchlist": [],
            "positions": [],
            "trades": [],
            "weeklyReview": {
                "weekLabel": "初始建倉週",
                "summary": "系統已部署完成，開始追蹤美股並執行自動建倉。",
                "goodDecisions": ["嚴格執行純美股現股與單一標的 20% 上限"],
                "badDecisions": ["尚無交易紀錄"],
                "improvements": ["持續追蹤均線動能與移動停利表現"]
            }
        }
    with open(DATA_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def analyze_market():
    results = []
    price_map = {}
    for ticker in WATCHLIST_TICKERS:
        df = yf.download(ticker, period="6mo", interval="1d", progress=False)
        if df is None or df.empty:
            continue
        close = df["Close"].squeeze().dropna()
        if len(close) < 50:
            continue

        curr_price = safe_num(close.iloc[-1], 2)
        ma20 = safe_num(close.rolling(20).mean().dropna().iloc[-1], 2)
        ma50 = safe_num(close.rolling(50).mean().dropna().iloc[-1], 2)
        rsi = calc_rsi(close, 14)

        if curr_price <= 0 or ma20 <= 0 or ma50 <= 0:
            continue

        price_map[ticker] = curr_price

        if curr_price > ma20 and ma20 > ma50 and 50 <= rsi <= 70:
            status = "BUY"
            reason = f"多頭排列且動能健康(RSI {rsi})"
        elif curr_price > ma50 and rsi < 75:
            status = "HOLD"
            reason = f"守穩50MA中期支撐({ma50})"
        elif rsi < 32 and curr_price < ma20:
            status = "DIP"
            reason = f"RSI超賣達{rsi}，進入抄底觀察區"
        elif curr_price < ma20 and ma20 < ma50:
            status = "AVOID"
            reason = "均線空頭排列，避開下行風險"
        else:
            status = "WATCH"
            reason = f"區間震盪整理中(RSI {rsi})"

        results.append({
            "ticker": ticker,
            "price": curr_price,
            "ma20": ma20,
            "ma50": ma50,
            "rsi": rsi,
            "status": status,
            "reason": reason
        })
    return results, price_map


def run_engine():
    data = load_data()
    watchlist, price_map = analyze_market()
    data["watchlist"] = watchlist
    data["lastUpdated"] = TODAY_STR

    cash = safe_num(data.get("cash", 100000.0), 2, 100000.0)
    positions = data.get("positions", [])
    trades = data.get("trades", [])

    remaining_positions = []
    for pos in positions:
        tk = pos["ticker"]
        curr = price_map.get(tk, safe_num(pos["currentPrice"], 2))
        pos["currentPrice"] =

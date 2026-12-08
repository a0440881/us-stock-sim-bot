import json
import math
import os
import re
from datetime import datetime, timezone, timedelta
import yfinance as yf

TZ = timezone(timedelta(hours=8))
NOW = datetime.now(TZ)
TODAY = NOW.strftime("%Y-%m-%d")
IS_SAT = NOW.weekday() == 5

TICKERS = [
    "NVDA", "MSFT", "GOOGL", "AAPL", "TSLA",
    "MU", "ISRG", "BAC", "KO", "SPY"
]
MAX_PCT = 0.20
SL_PCT = -0.07
TP_ACT = 0.12
TP_DROP = 0.05

DATA_FILE = "public/data.json"
HTML_FILE = "public/index.html"


def snum(val, d=2, default=0.0):
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return round(f, d)
    except Exception:
        return default


def get_rsi(series, p=14):
    diff = series.diff()
    up = diff.clip(lower=0).rolling(p).mean()
    dn = (-diff.clip(upper=0)).rolling(p).mean()
    rs = up / dn.replace(0, float("nan"))
    rsi = (100 - (100 / (1 + rs))).dropna()
    if rsi.empty:
        return 50.0
    return snum(rsi.iloc[-1], 1, 50.0)


def load_db():
    if not os.path.exists(DATA_FILE):
        return {
            "lastUpdated": TODAY,
            "cash": 100000.00,
            "navHistory": [
                {"date": TODAY, "nav": 100000.00}
            ],
            "watchlist": [],
            "positions": [],
            "trades": [],
            "weeklyReview": {}
        }
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def scan_market():
    res = []
    pmap = {}
    for tk in TICKERS:
        df = yf.download(
            tk, period="6mo", interval="1d",
            progress=False
        )
        if df is None or df.empty:
            continue
        c = df["Close"].squeeze().dropna()
        if len(c) < 50:
            continue

        px = snum(c.iloc[-1], 2)
        m20 = snum(c.rolling(20).mean().iloc[-1], 2)
        m50 = snum(c.rolling(50).mean().iloc[-1], 2)
        rsi = get_rsi(c, 14)

        if px <= 0 or m20 <= 0 or m50 <= 0:
            continue
        pmap[tk] = px

        if px > m20 > m50 and 50 <= rsi <= 70:
            st = "BUY"
            rsn = f"多頭排列且動能健康(RSI {rsi})"
        elif px > m50 and rsi < 75:
            st = "HOLD"
            rsn = f"守穩50MA中期支撐({m50})"
        elif rsi < 32 and px < m20:
            st = "DIP"
            rsn = f"RSI超賣達{rsi}，抄底觀察"
        elif px < m20 and m20 < m50:
            st = "AVOID"
            rsn = "均線空頭排列，避開風險"
        else:
            st = "WATCH"
            rsn = f"區間震盪整理中(RSI {rsi})"

        res.append({
            "ticker": tk,
            "price": px,
            "ma20": m20,
            "ma50": m50,
            "rsi": rsi,
            "status": st,
            "reason": rsn
        })
    return res, pmap


def main():
    db = load_db()
    wlist, pmap = scan_market()
    db["watchlist"] = wlist
    db["lastUpdated"] = TODAY

    cash = snum(db.get("cash", 100000.0), 2)
    pos_list = db.get("positions", [])
    trades = db.get("trades", [])

    kept = []
    for p in pos_list:
        tk = p["ticker"]
        old_px = snum(p["currentPrice"], 2)
        px = pmap.get(tk, old_px)
        p["currentPrice"] = px
        hi = snum(p.get("highestPrice", px), 2)
        p["highestPrice"] = max(hi, px)

        cost = p["avgCost"]
        pnl_pct = (px - cost) / cost
        max_pct = (p["highestPrice"] - cost) / cost
        dd = (px - p["highestPrice"]) / p["highestPrice"]

        note = None
        if pnl_pct <= SL_PCT:
            note = f"觸發硬停損({pnl_pct*100:.1f}%)"
        elif max_pct >= TP_ACT and dd <= -TP_DROP:
            note = f"觸發移動停利(回撤{dd*100:.1f}%)"

        if note:
            val = round(p["shares"] * px, 2)
            pnl = round((px - cost) * p["shares"], 2)
            cash = round(cash + val, 2)
            trades.insert(0, {
                "date": TODAY,
                "action": "SELL",
                "ticker": tk,
                "shares": p["shares"],
                "price": px,
                "pnl": pnl,
                "note": note
            })
        else:
            kept.append(p)

    pos_list = kept
    held = {p["ticker"] for p in pos_list}
    sval = sum(
        p["shares"] * p["currentPrice"]
        for p in pos_list
    )
    nav = round(cash + sval, 2)

    for it in

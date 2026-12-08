import json, math, os, re
from datetime import datetime, timezone, timedelta
import yfinance as yf

TZ = timezone(timedelta(hours=8))
NOW = datetime.now(TZ)
TODAY = NOW.strftime("%Y-%m-%d")
TICKERS = ["NVDA", "MSFT", "GOOGL", "AAPL", "TSLA", "MU", "ISRG", "BAC", "KO", "SPY"]
DATA_FILE = "public/data.json"
HTML_FILE = "public/index.html"

def snum(val, d=2, default=0.0):
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else round(f, d)
    except Exception:
        return default

def get_rsi(series, p=14):
    diff = series.diff()
    up = diff.clip(lower=0).rolling(p).mean()
    dn = (-diff.clip(upper=0)).rolling(p).mean()
    rsi = (100 - (100 / (1 + up / dn.replace(0, float("nan"))))).dropna()
    return 50.0 if rsi.empty else snum(rsi.iloc[-1], 1, 50.0)

def main():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            db = json.load(f)
    else:
        db = {"cash": 100000.0, "navHistory": [], "positions": [], "trades": []}

    wlist, pmap = [], {}
    for tk in TICKERS:
        tkr = yf.Ticker(tk)
        hist = tkr.history(period="6mo", interval="1d", auto_adjust=False)
        if hist is None or hist.empty:
            continue
        c = hist["Close"].dropna()
        if len(c) < 50:
            continue
        live_px = snum(getattr(tkr.fast_info, "last_price", 0.0))
        px = live_px if live_px > 0 else snum(c.iloc[-1])
        c.iloc[-1] = px
        m20, m50, rsi = snum(c.rolling(20).mean().iloc[-1]), snum(c.rolling(50).mean().iloc[-1]), get_rsi(c)
        if px <= 0 or m20 <= 0 or m50 <= 0:
            continue
        pmap[tk] = px
        if px > m20 > m50 and 50 <= rsi <= 70:
            st, rsn = "BUY", f"多頭排列動能健康(RSI {rsi})"
        elif px > m50 and rsi < 75:
            st, rsn = "HOLD", f"守穩50MA中期支撐({m50})"
        elif rsi < 32 and px < m20:
            st, rsn = "DIP", f"RSI超賣達{rsi}，抄底觀察"
        elif px < m20 and m20 < m50:
            st, rsn = "AVOID", "均線空頭排列，避開風險"
        else:
            st, rsn = "WATCH", f"區間震盪整理(RSI {rsi})"
        wlist.append({"ticker": tk, "price": px, "ma20": m20, "ma50": m50, "rsi": rsi, "status": st, "reason": rsn})

    cash = snum(db.get("cash", 100000.0))
    pos_list, trades, kept = db.get("positions", []), db.get("trades", []), []
    for p in pos_list:
        tk, cost = p["ticker"], p["avgCost"]
        px = pmap.get(tk, snum(p["currentPrice"]))
        p["currentPrice"], p["highestPrice"] = px, max(snum(p.get("highestPrice", px)), px)
        pnl_pct, max_pct, dd = (px - cost) / cost, (p["highestPrice"] - cost) / cost, (px - p["highestPrice"]) / p["highestPrice"]
        note = f"觸發硬停損({pnl_pct*100:.1f}%)" if pnl_pct <= -0.07 else (f"觸發移動停利(回撤{dd*100:.1f}%)" if max_pct >= 0.12 and dd <= -0.05 else None)
        if note:
            cash = round(cash + p["shares"] * px, 2)
            trades.insert(0, {"date": TODAY, "action": "SELL", "ticker": tk, "shares": p["shares"], "price": px, "pnl": round((px - cost) * p["shares"], 2), "note": note})
        else:
            kept.append(p)

    pos_list = kept
    held = {p["ticker"] for p in pos_list}
    nav = round(cash + sum(p["shares"] * p["currentPrice"] for p in pos_list), 2)
    for it in wlist:
        tk = it["ticker"]
        if it["status"] == "BUY" and tk != "SPY" and tk not in held:
            bud = min(nav * 0.20, cash)
            sh = int(bud // it["price"]) if bud >= it["price"] * 2 else 0
            if sh > 0:
                cash = round(cash - sh * it["price"], 2)
                pos_list.append({"ticker": tk, "shares": sh, "avgCost": it["price"], "currentPrice": it["price"], "highestPrice": it["price"]})
                held.add(tk)
                trades.insert(0, {"date": TODAY, "action": "BUY", "ticker": tk, "shares": sh, "price": it["price"], "pnl": 0.0, "note": it["reason"]})

    nav = round(cash + sum(p["shares"] * p["currentPrice"] for p in pos_list), 2)
    hist = [h for h in db.get("navHistory", []) if h["date"] != TODAY] + [{"date": TODAY, "nav": nav}]
    ret = ((nav - 100000.0) / 100000.0) * 100
    cpct = (cash / nav) * 100 if nav > 0 else 100.0
    db.update({
        "lastUpdated": TODAY, "cash": cash, "watchlist": wlist, "positions": pos_list, "trades": trades[:50], "navHistory": hist[-90:],
        "weeklyReview": {
            "weekLabel": f"週度覆盤 ({TODAY})",
            "summary": f"總淨值 ${nav:,.2f}（報酬 {ret:+.2f}%），持有 {len(pos_list)} 檔，現金 {cpct:.1f}%。",
            "goodDecisions": ["嚴格執行20%單一倉位上限與純現股風控", "空頭標的自動歸類避開，過濾逆勢風險"],
            "badDecisions": ["震盪市道中觀望標的尚未出現突破買點"],
            "improvements": ["每週六自動校準RSI門檻與移動停利參數"]
        }
    })

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        f.write(json.dumps(db, ensure_ascii=False, indent=2, allow_nan=False))
    if os.path.exists(HTML_FILE):
        with open(HTML_FILE, "r", encoding="utf-8") as f:
            html = f.read()
        emb = json.dumps(db, ensure_ascii=False, allow_nan=False)
        html = re.sub(r"window\.EMBEDDED_DATA\s*=\s*\{.*?\};", lambda _: f"window.EMBEDDED_DATA = {emb};", html, flags=re.DOTALL)
        with open(HTML_FILE, "w", encoding="utf-8") as f:
            f.write(html)

if __name__ == "__main__":
    main()

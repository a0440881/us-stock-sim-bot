import json, math, os, re, time
from datetime import datetime, timezone, timedelta
import yfinance as yf
from google import genai
from google.genai import types

TZ = timezone(timedelta(hours=8))
NOW = datetime.now(TZ)
TODAY = NOW.strftime("%Y-%m-%d")
TICKERS = ["NVDA", "MSFT", "GOOGL", "AAPL", "TSLA", "MU", "ISRG", "BAC", "KO", "SPY"]
MODELS = ["gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon", "gemini-4-argon"]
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

def ask_gemini(market_list, cash, positions):
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None, "未讀取到 GEMINI_API_KEY"
    client = genai.Client(api_key=api_key)
    prompt = (
        f"你是專業美股量化基金經理人。日期:{TODAY}，現金:${cash}，持倉:{json.dumps(positions, ensure_ascii=False)}，"
        f"行情:{json.dumps(market_list, ensure_ascii=False)}。規則:純美股現股嚴禁期權，單一標的上限20%，不買SPY。"
        "請全程使用繁體中文，給每檔status(BUY/HOLD/WATCH/DIP/AVOID)與理由reason(25字內)，並生成weeklyReview。"
        '輸出JSON:{"watchlist":[{"ticker":"NVDA","status":"BUY","reason":"..."}],"buyTickers":["NVDA"],"weeklyReview":{"weekLabel":"AI深度覆盤","summary":"...","goodDecisions":["..."],"badDecisions":["..."],"improvements":["..."]}}'
    )
    cfg = types.GenerateContentConfig(response_mime_type="application/json")
    cands = list(MODELS)
    try:
        for m in client.models.list():
            mid = getattr(m, "name", "").replace("models/", "")
            if mid.startswith("gemini-") and not any(x in mid for x in ["tts", "live", "image", "transcribe", "embedding"]) and mid not in cands:
                cands.append(mid)
    except Exception:
        pass
    last_err = ""
    for m in cands[:8]:
        try:
            res = client.models.generate_content(model=m, contents=prompt, config=cfg)
            return json.loads(res.text), m
        except Exception as e:
            last_err = f"[{m}] {str(e)[:90]}"
            print("GEMINI_RETRY:", last_err)
            time.sleep(2)
    return None, last_err

def main():
    db = json.load(open(DATA_FILE, "r", encoding="utf-8")) if os.path.exists(DATA_FILE) else {"cash": 100000.0, "navHistory": [], "positions": [], "trades": []}
    wlist, pmap = [], {}
    for tk in TICKERS:
        tkr = yf.Ticker(tk)
        hist = tkr.history(period="6mo", interval="1d", auto_adjust=False)
        if hist is None or hist.empty or len(hist["Close"].dropna()) < 50:
            continue
        c = hist["Close"].dropna()
        live_px = snum(getattr(tkr.fast_info, "last_price", 0.0))
        px = live_px if live_px > 0 else snum(c.iloc[-1])
        c.iloc[-1] = px
        m20, m50, rsi = snum(c.rolling(20).mean().iloc[-1]), snum(c.rolling(50).mean().iloc[-1]), get_rsi(c)
        if px <= 0 or m20 <= 0 or m50 <= 0:
            continue
        pmap[tk] = px
        st = "BUY" if (px > m20 > m50 and 50 <= rsi <= 70) else ("HOLD" if (px > m50 and rsi < 75) else ("DIP" if (rsi < 32 and px < m20) else ("AVOID" if px < m20 < m50 else "WATCH")))
        wlist.append({"ticker": tk, "price": px, "ma20": m20, "ma50": m50, "rsi": rsi, "status": st, "reason": f"均線與RSI({rsi})量化初篩"})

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

    ai_out, ai_info = ask_gemini(wlist, cash, kept)
    if ai_out and isinstance(ai_out.get("watchlist"), list):
        ai_map = {x["ticker"]: x for x in ai_out["watchlist"] if "ticker" in x}
        for item in wlist:
            if item["ticker"] in ai_map:
                item["status"] = ai_map[item["ticker"]].get("status", item["status"])
                item["reason"] = "[AI] " + ai_map[item["ticker"]].get("reason", item["reason"])
        buy_targets = [t for t in ai_out.get("buyTickers", []) if t != "SPY"]
    else:
        buy_targets = [i["ticker"] for i in wlist if i["status"] == "BUY" and i["ticker"] != "SPY"]

    pos_list = kept
    held = {p["ticker"] for p in pos_list}
    nav = round(cash + sum(p["shares"] * p["currentPrice"] for p in pos_list), 2)
    for tk in buy_targets:
        if tk in pmap and tk not in held:
            px = pmap[tk]
            bud = min(nav * 0.20, cash)
            sh = int(bud // px) if bud >= px * 2 else 0
            if sh > 0:
                cash = round(cash - sh * px, 2)
                pos_list.append({"ticker": tk, "shares": sh, "avgCost": px, "currentPrice": px, "highestPrice": px})
                held.add(tk)
                rsn = next((x["reason"] for x in wlist if x["ticker"] == tk), "AI決策買進")
                trades.insert(0, {"date": TODAY, "action": "BUY", "ticker": tk, "shares": sh, "price": px, "pnl": 0.0, "note": rsn})

    nav = round(cash + sum(p["shares"] * p["currentPrice"] for p in pos_list), 2)
    hist = [h for h in db.get("navHistory", []) if h["date"] != TODAY] + [{"date": TODAY, "nav": nav}]
    rev = ai_out.get("weeklyReview") if (ai_out and ai_out.get("weeklyReview")) else {"weekLabel": f"備援模式 ({TODAY})", "summary": f"AI連線狀態: {ai_info}", "goodDecisions": ["嚴格執行風控"], "badDecisions": ["無"], "improvements": ["等待模型負載恢復"]}
    db.update({"lastUpdated": TODAY, "cash": cash, "watchlist": wlist, "positions": pos_list, "trades": trades[:50], "navHistory": hist[-90:], "weeklyReview": rev})

    open(DATA_FILE, "w", encoding="utf-8").write(json.dumps(db, ensure_ascii=False, indent=2, allow_nan=False))
    if os.path.exists(HTML_FILE):
        html = open(HTML_FILE, "r", encoding="utf-8").read()
        emb = json.dumps(db, ensure_ascii=False, allow_nan=False)
        html = re.sub(r"/\*DATA_START\*/.*?/\*DATA_END\*/", lambda _: f"/*DATA_START*/window.EMBEDDED_DATA = {emb};/*DATA_END*/", html, flags=re.DOTALL)
        open(HTML_FILE, "w", encoding="utf-8").write(html)

if __name__ == "__main__":
    main()

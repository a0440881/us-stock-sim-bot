import json, math, os, re, time
from datetime import datetime, timezone, timedelta
import yfinance as yf
from google import genai
from google.genai import types

TZ = timezone(timedelta(hours=8))
TODAY = datetime.now(TZ).strftime("%Y-%m-%d")
FALLBACK_TICKERS = ["NVDA", "MSFT", "GOOGL", "AAPL", "TSLA", "MU", "ISRG", "BAC", "KO"]
MODELS = ["gemini-4-hydrogen", "gemini-4-neon"]
DATA_FILE = "public/data.json"
HTML_FILE = "public/index.html"

def snum(v, d=2, default=0.0):
    try:
        f = float(v)
        return default if (math.isnan(f) or math.isinf(f)) else round(f, d)
    except Exception:
        return default

def get_rsi(s, p=14):
    diff = s.diff()
    up = diff.clip(lower=0).rolling(p).mean()
    dn = (-diff.clip(upper=0)).rolling(p).mean()
    r = (100 - (100 / (1 + up / dn.replace(0, float("nan"))))).dropna()
    return 50.0 if r.empty else snum(r.iloc[-1], 1, 50.0)

def call_ai(prompt):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return None, "未讀取到 GEMINI_API_KEY"
    client = genai.Client(api_key=key)
    cfg = types.GenerateContentConfig(response_mime_type="application/json")
    err = ""
    for w in [3, 6, 10]:
        for m in MODELS:
            try:
                res = client.models.generate_content(model=m, contents=prompt, config=cfg)
                return json.loads(res.text), m
            except Exception as e:
                err = f"[{m}] {str(e)[:80]}"
                time.sleep(w)
    return None, err

def ai_pick_tickers(held_tickers):
    p = (
        f"你是頂級美股主動型基金經理人。日期:{TODAY}。目前持倉:{held_tickers}。"
        "請根據當前美股產業動能與趨勢，從全美股自主篩選9檔最具波段操作價值的純美股現股代號。"
        "規則:1.只選流動性佳的美國上市個股 2.嚴禁期權、槓桿商品及任何ETF(如SPY/QQQ)。"
        '只輸出JSON:{"tickers":["NVDA","LLY","AVGO"]}'
    )
    out, _ = call_ai(p)
    picks = []
    if out and isinstance(out.get("tickers"), list):
        picks = [str(t).strip().upper() for t in out["tickers"] if re.match(r"^[A-Z]{1,5}$", str(t).strip().upper())]
    merged = list(dict.fromkeys(held_tickers + (picks if len(picks) >= 5 else FALLBACK_TICKERS)))
    return [t for t in merged if t not in {"SPY", "QQQ", "IWM", "DIA"}][:10]

def main():
    db = json.load(open(DATA_FILE, "r", encoding="utf-8")) if os.path.exists(DATA_FILE) else {"cash": 100000.0, "navHistory": [], "positions": [], "trades": []}
    held_list = [p["ticker"] for p in db.get("positions", [])]
    tickers = ai_pick_tickers(held_list)
    wlist, pmap = [], {}
    for tk in tickers:
        tkr = yf.Ticker(tk)
        hist = tkr.history(period="6mo", interval="1d", auto_adjust=False)
        if hist is None or hist.empty or len(hist["Close"].dropna()) < 50:
            continue
        c = hist["Close"].dropna()
        lp = snum(getattr(tkr.fast_info, "last_price", 0.0))
        px = lp if lp > 0 else snum(c.iloc[-1])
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
        pnl_p, max_p, dd = (px - cost) / cost, (p["highestPrice"] - cost) / cost, (px - p["highestPrice"]) / p["highestPrice"]
        note = f"硬停損賣出({pnl_p*100:.1f}%)" if pnl_p <= -0.07 else (f"移動停利賣出(回撤{dd*100:.1f}%)" if max_p >= 0.12 and dd <= -0.05 else None)
        if note:
            cash = round(cash + p["shares"] * px, 2)
            trades.insert(0, {"date": TODAY, "action": "SELL", "ticker": tk, "shares": p["shares"], "price": px, "pnl": round((px - cost) * p["shares"], 2), "note": note})
        else:
            kept.append(p)

    p2 = (
        f"你是專業美股量化基金經理人。日期:{TODAY}，現金:${cash}，目前持倉:{json.dumps(kept, ensure_ascii=False)}，"
        f"行情:{json.dumps(wlist, ensure_ascii=False)}。規則:純美股現股嚴禁期權，單一標的上限20%，不買ETF。"
        "請全程用繁體中文給每檔status(BUY/HOLD/WATCH/DIP/AVOID)與理由reason(25字內)。若現有持倉趨勢轉空或建議獲利了結，請放入sellTickers並將status設為AVOID。"
        '只輸出JSON:{"watchlist":[{"ticker":"NVDA","status":"BUY","reason":"..."}],"buyTickers":["NVDA"],"sellTickers":["MSFT"],"weeklyReview":{"weekLabel":"AI自主選股覆盤","summary":"...","goodDecisions":["..."],"badDecisions":["..."],"improvements":["..."]}}'
    )
    ai_out, ai_info = call_ai(p2)
    sell_targets = set()
    if ai_out and isinstance(ai_out.get("watchlist"), list):
        amap = {x["ticker"]: x for x in ai_out["watchlist"] if "ticker" in x}
        for i in wlist:
            if i["ticker"] in amap:
                i["status"] = amap[i["ticker"]].get("status", i["status"])
                i["reason"] = "[AI] " + amap[i["ticker"]].get("reason", i["reason"])
        buy_targets = [t for t in ai_out.get("buyTickers", []) if t not in {"SPY", "QQQ", "IWM", "DIA"}]
        sell_targets = set(ai_out.get("sellTickers", [])) | {k for k, v in amap.items() if v.get("status") == "AVOID"}
    else:
        buy_targets = [i["ticker"] for i in wlist if i["status"] == "BUY"]

    final_pos = []
    for p in kept:
        tk, cost, px = p["ticker"], p["avgCost"], p["currentPrice"]
        if tk in sell_targets:
            cash = round(cash + p["shares"] * px, 2)
            rsn = next((x["reason"] for x in wlist if x["ticker"] == tk), "[AI] 趨勢轉弱主動賣出")
            trades.insert(0, {"date": TODAY, "action": "SELL", "ticker": tk, "shares": p["shares"], "price": px, "pnl": round((px - cost) * p["shares"], 2), "note": rsn})
        else:
            final_pos.append(p)

    held = {p["ticker"] for p in final_pos}
    nav = round(cash + sum(p["shares"] * p["currentPrice"] for p in final_pos), 2)
    for tk in buy_targets:
        if tk in pmap and tk not in held and tk not in sell_targets:
            px = pmap[tk]
            bud = min(nav * 0.20, cash)
            sh = int(bud // px) if bud >= px * 2 else 0
            if sh > 0:
                cash = round(cash - sh * px, 2)
                final_pos.append({"ticker": tk, "shares": sh, "avgCost": px, "currentPrice": px, "highestPrice": px})
                held.add(tk)
                rsn = next((x["reason"] for x in wlist if x["ticker"] == tk), "[AI] 自主選股買進")
                trades.insert(0, {"date": TODAY, "action": "BUY", "ticker": tk, "shares": sh, "price": px, "pnl": 0.0, "note": rsn})

    nav = round(cash + sum(p["shares"] * p["currentPrice"] for p in final_pos), 2)
    hist = [h for h in db.get("navHistory", []) if h["date"] != TODAY] + [{"date": TODAY, "nav": nav}]
    rev = ai_out.get("weeklyReview") if (ai_out and ai_out.get("weeklyReview")) else {"weekLabel": f"備援模式 ({TODAY})", "summary": f"AI連線狀態: {ai_info}", "goodDecisions": ["嚴格執行風控"], "badDecisions": ["無"], "improvements": ["等待模型負載恢復"]}
    db.update({"lastUpdated": TODAY, "cash": cash, "watchlist": wlist, "positions": final_pos, "trades": trades[:50], "navHistory": hist[-90:], "weeklyReview": rev})

    open(DATA_FILE, "w", encoding="utf-8").write(json.dumps(db, ensure_ascii=False, indent=2, allow_nan=False))
    if os.path.exists(HTML_FILE):
        html = open(HTML_FILE, "r", encoding="utf-8").read()
        emb = json.dumps(db, ensure_ascii=False, allow_nan=False)
        html = re.sub(r"/\*DATA_START\*/.*?/\*DATA_END\*/", lambda _: f"/*DATA_START*/window.EMBEDDED_DATA = {emb};/*DATA_END*/", html, flags=re.DOTALL)
        open(HTML_FILE, "w", encoding="utf-8").write(html)

if __name__ == "__main__":
    main()

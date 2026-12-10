import json, math, os, re, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta
import yfinance as yf
from google import genai
from google.genai import types

TZ = timezone(timedelta(hours=8))
TODAY = datetime.now(TZ).strftime("%Y-%m-%d")
FALLBACK_TICKERS = ["NVDA", "MSFT", "GOOGL", "AAPL", "TSLA", "MU", "ISRG", "AVGO", "LLY", "META"]
MODELS = ["gemini-3.1-flash-lite", "gemini-3.8-flash", "gemini-4-hydrogen"]
DATA_FILE = "public/data.json"
HTML_FILE = "public/index.html"

def snum(v, d=2, default=0.0):
    try:
        f = float(v)
        return default if (math.isnan(f) or math.isinf(f)) else round(f, d)
    except Exception:
        return default

def kv_sync(method="GET", payload=None):
    acc_id = os.environ.get("CF_ACCOUNT_ID", "").strip()
    ns_id = os.environ.get("CF_KV_NAMESPACE_ID", "").strip()
    token = os.environ.get("CF_API_TOKEN", "").strip()
    if not (acc_id and ns_id and token):
        print("KV同步警告: 未設定完整 CF KV Secrets", flush=True)
        return None
    url = f"https://api.cloudflare.com/client/v4/accounts/{acc_id}/storage/kv/namespaces/{ns_id}/values/LATEST_STATE"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            if method == "GET" and raw:
                print("Cloudflare KV 讀取成功", flush=True)
                return json.loads(raw)
            print("Cloudflare KV 寫入成功", flush=True)
            return True
    except Exception as e:
        print(f"Cloudflare KV {method} 失敗: {e}", flush=True)
        return None

def get_rsi(s, p=14):
    diff = s.diff()
    up = diff.clip(lower=0).rolling(p).mean()
    dn = (-diff.clip(upper=0)).rolling(p).mean()
    r = (100 - (100 / (1 + up / dn.replace(0, float("nan"))))).dropna()
    return 50.0 if r.empty else snum(r.iloc[-1], 1, 50.0)

def check_earnings_guard(tkr):
    try:
        cal = tkr.calendar
        if isinstance(cal, dict) and "Earnings Date" in cal and cal["Earnings Date"]:
            ed = cal["Earnings Date"][0]
            ed_date = ed.date() if hasattr(ed, "date") else datetime.strptime(str(ed)[:10], "%Y-%m-%d").date()
            today_date = datetime.strptime(TODAY, "%Y-%m-%d").date()
            days_left = (ed_date - today_date).days
            if 0 <= days_left <= 3:
                return True, str(ed_date)
    except Exception:
        pass
    return False, None

def fetch_metrics(tk):
    try:
        tkr = yf.Ticker(tk)
        hist = tkr.history(period="6mo", interval="1d", auto_adjust=False)
        if hist is None or hist.empty or len(hist["Close"].dropna()) < 50:
            return None
        c, h, l, v = hist["Close"].dropna(), hist["High"].dropna(), hist["Low"].dropna(), hist["Volume"].dropna()
        lp = snum(getattr(tkr.fast_info, "last_price", 0.0))
        px = lp if lp > 0 else snum(c.iloc[-1])
        c.iloc[-1] = px
        prev_px, prev_low = snum(c.iloc[-2]), snum(l.iloc[-2])
        cur_low = min(snum(l.iloc[-1]), px)
        ma5, prev_ma5 = snum(c.rolling(5).mean().iloc[-1]), snum(c.rolling(5).mean().iloc[-2])
        ma20, ma50 = snum(c.rolling(20).mean().iloc[-1]), snum(c.rolling(50).mean().iloc[-1])
        rsi = get_rsi(c)
        avg_v20 = snum(v.iloc[-21:-1].mean(), 0, 1.0) or 1.0
        vol_ratio = snum(snum(v.iloc[-1], 0, avg_v20) / avg_v20, 2, 1.0)

        tr_list = []
        for i in range(len(c) - 14, len(c)):
            hi = max(snum(h.iloc[i]), px if i == len(c) - 1 else snum(h.iloc[i]))
            lo = min(snum(l.iloc[i]), px if i == len(c) - 1 else snum(l.iloc[i]))
            pc = snum(c.iloc[i - 1])
            tr_list.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
        atr14 = snum(sum(tr_list) / 14.0, 2, 0.0)
        atr_pct = snum((atr14 / px) * 100.0, 2, 2.5) if px > 0 else 2.5

        if px <= 0 or ma20 <= 0 or ma50 <= 0:
            return None
        earnings_guard, earnings_date = check_earnings_guard(tkr) if tk not in {"SPY", "QQQ"} else (False, None)
        right_bottom = bool(px > ma5 and px > prev_px and cur_low >= prev_low * 0.995)
        struct_broken = bool((px < ma20 and ma5 < prev_ma5 and px < prev_low) or (px < ma50 and vol_ratio >= 1.1))
        return {
            "ticker": tk, "price": px, "prevPrice": prev_px, "ma5": ma5, "ma20": ma20, "ma50": ma50,
            "rsi": rsi, "atr14": atr14, "atrPct": atr_pct, "volRatio": vol_ratio,
            "rightSideBottom": right_bottom, "structureBroken": struct_broken,
            "earningsGuard": earnings_guard, "earningsDate": earnings_date
        }
    except Exception:
        return None

def call_ai(prompt):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return None, "未讀取到 GEMINI_API_KEY"
    client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=30000))
    cfg = types.GenerateContentConfig(response_mime_type="application/json")
    err = ""
    for m in MODELS:
        try:
            print(f"正在呼叫美國機房 Gemini 模型: {m} ...", flush=True)
            res = client.models.generate_content(model=m, contents=prompt, config=cfg)
            print(f"模型 {m} 回應成功", flush=True)
            return json.loads(res.text), m
        except Exception as e:
            err = f"[{m}] {str(e)[:120]}"
            print(f"模型切換備援: {err}", flush=True)
            time.sleep(1)
    return None, err

def main():
    print(f"=== 啟動美股模擬交易引擎 ({TODAY}) ===", flush=True)
    kv_db = kv_sync("GET")
    if isinstance(kv_db, dict) and kv_db.get("lastUpdated"):
        db = kv_db
    else:
        db = json.load(open(DATA_FILE, "r", encoding="utf-8")) if os.path.exists(DATA_FILE) else {"cash": 100000.0, "navHistory": [], "positions": [], "trades": []}

    today_dt = datetime.strptime(TODAY, "%Y-%m-%d")
    cooldown_set = set()
    for t in db.get("trades", []):
        if t.get("action") == "SELL" and t.get("date") and t.get("ticker"):
            try:
                diff_days = (today_dt - datetime.strptime(t["date"], "%Y-%m-%d")).days
                if 0 <= diff_days <= 3:
                    cooldown_set.add(t["ticker"])
            except Exception:
                pass

    held_list = [p["ticker"] for p in db.get("positions", [])]
    spy_m, qqq_m = fetch_metrics("SPY"), fetch_metrics("QQQ")
    macro_bull = bool(spy_m and qqq_m and spy_m["price"] > spy_m["ma20"] and qqq_m["price"] > qqq_m["ma20"])
    macro_env = {"regime": "多頭進攻環境(基準上限20%・ATR動態調整)" if macro_bull else "震盪防禦環境(基準上限10%・ATR動態調整)", "SPY": spy_m, "QQQ": qqq_m}

    p1 = (
        f"你是精通「犀牛哥交易哲學：大盤結構定調、主敘事、資金輪動與關鍵位行為切換」的美股基金經理人。日期:{TODAY}，大盤:{json.dumps(macro_env, ensure_ascii=False)}，持倉:{held_list}，3日冷卻期禁買:{list(cooldown_set)}。"
        "請從全美股自主篩選9檔符合當前華爾街核心主敘事且流動性佳的純美股現股代號。嚴禁期權與任何ETF(如SPY/QQQ)。"
        '只輸出JSON:{"narrative":"今日主敘事","tickers":["NVDA","LLY","AVGO"]}'
    )
    pick_out, _ = call_ai(p1)
    narrative = pick_out.get("narrative", "聚焦業績確定性與資金抱團龍頭") if pick_out else "聚焦業績確定性與資金抱團龍頭"
    picks = [str(t).strip().upper() for t in (pick_out.get("tickers", []) if pick_out else []) if re.match(r"^[A-Z]{1,5}$", str(t).strip().upper())]
    tickers = [t for t in dict.fromkeys(held_list + (picks if len(picks) >= 5 else FALLBACK_TICKERS)) if t not in {"SPY", "QQQ", "IWM", "DIA"}][:10]

    wlist, qmap = [], {}
    for tk in tickers:
        m = fetch_metrics(tk)
        if not m:
            continue
        in_cd = tk in cooldown_set
        eg = m.get("earningsGuard", False)
        if m["structureBroken"]:
            st = "AVOID"
        elif in_cd or eg:
            st = "WATCH"
        elif m["price"] > m["ma20"] > m["ma50"] and 50 <= m["rsi"] <= 70 and m["volRatio"] >= 1.0:
            st = "BUY"
        elif m["rsi"] < 35 and m["price"] < m["ma20"]:
            st = "BUY" if m["rightSideBottom"] else "DIP"
        elif m["price"] > m["ma50"] and m["rsi"] < 75:
            st = "HOLD"
        else:
            st = "WATCH"
        m["inCooldown"] = in_cd
        m["status"] = st
        if eg:
            m["reason"] = f"財報避險護盾({m['earningsDate']})，暫停新開倉"
        elif in_cd:
            m["reason"] = "賣出後3日冷卻期防洗盤"
        elif m["structureBroken"]:
            m["reason"] = "關鍵支撐破位，結構失效"
        elif m["rightSideBottom"]:
            m["reason"] = f"右側站穩5MA不破前低(ATR {m['atrPct']}%)"
        else:
            m["reason"] = f"量比{m['volRatio']}x・波動{m['atrPct']}%"
        wlist.append(m)
        qmap[tk] = m

    cash = snum(db.get("cash", 100000.0))
    pos_list, trades, kept = db.get("positions", []), db.get("trades", []), []
    for p in pos_list:
        tk, cost = p["ticker"], p["avgCost"]
        px = qmap[tk]["price"] if tk in qmap else snum(p["currentPrice"])
        p["currentPrice"], p["highestPrice"] = px, max(snum(p.get("highestPrice", px)), px)
        pnl_p, max_p, dd = (px - cost) / cost, (p["highestPrice"] - cost) / cost, (px - p["highestPrice"]) / p["highestPrice"]
        note = f"硬停損觸發({pnl_p*100:.1f}%)" if pnl_p <= -0.07 else (f"移動停利觸發(回撤{dd*100:.1f}%)" if max_p >= 0.12 and dd <= -0.05 else None)
        if note:
            cash = round(cash + p["shares"] * px, 2)
            cooldown_set.add(tk)
            trades.insert(0, {"date": TODAY, "action": "SELL", "ticker": tk, "shares": p["shares"], "price": px, "pnl": round((px - cost) * p["shares"], 2), "note": note})
        else:
            kept.append(p)

    time.sleep(1)
    p2 = (
        f"你是嚴格執行「犀牛哥決策體系」的美股操盤手。日期:{TODAY}，大盤:{json.dumps(macro_env, ensure_ascii=False)}，主敘事:{narrative}，現金:${cash}，持倉:{json.dumps(kept, ensure_ascii=False)}，3日冷卻期禁買:{list(cooldown_set)}，行情:{json.dumps(wlist, ensure_ascii=False)}。"
        "鐵律:1.純美股現股嚴禁期權與ETF 2.冷卻期(inCooldown=True)與財報避險期(earningsGuard=True)嚴禁買入；買入只選放量突破站穩20MA龍頭，或 rightSideBottom=True 右側止跌確認股 3.持倉若 structureBroken=True 必須放入 sellTickers 並標為 AVOID 主動平倉 4.全程繁體中文，reason限28字內。"
        '只輸出JSON:{"watchlist":[{"ticker":"NVDA","status":"BUY","reason":"..."}],"buyTickers":["NVDA"],"sellTickers":["MSFT"],"weeklyReview":{"weekLabel":"犀牛哥決策推演","summary":"...","goodDecisions":["..."],"badDecisions":["..."],"improvements":["..."]}}'
    )
    ai_out, ai_info = call_ai(p2)
    sell_targets = {q["ticker"] for q in wlist if q["structureBroken"]}
    blocked_buy = cooldown_set | {q["ticker"] for q in wlist if q.get("earningsGuard")}
    if ai_out and isinstance(ai_out.get("watchlist"), list):
        amap = {x["ticker"]: x for x in ai_out["watchlist"] if "ticker" in x}
        for i in wlist:
            if i["ticker"] in amap:
                new_st = amap[i["ticker"]].get("status", i["status"])
                i["status"] = "WATCH" if (i["ticker"] in blocked_buy and new_st == "BUY") else new_st
                prefix = "[財報避險] " if i.get("earningsGuard") else "[犀牛策略] "
                i["reason"] = prefix + amap[i["ticker"]].get("reason", i["reason"])
        buy_targets = [t for t in ai_out.get("buyTickers", []) if t not in {"SPY", "QQQ", "IWM", "DIA"} and t not in blocked_buy]
        sell_targets |= set(ai_out.get("sellTickers", [])) | {k for k, v in amap.items() if v.get("status") == "AVOID"}
    else:
        buy_targets = [i["ticker"] for i in wlist if i["status"] == "BUY" and not i["structureBroken"] and i["ticker"] not in blocked_buy]

    final_pos = []
    for p in kept:
        tk, cost, px = p["ticker"], p["avgCost"], p["currentPrice"]
        if tk in sell_targets:
            cash = round(cash + p["shares"] * px, 2)
            cooldown_set.add(tk)
            rsn = qmap[tk]["reason"] if tk in qmap else "[犀牛策略] 關鍵結構失效主動平倉"
            trades.insert(0, {"date": TODAY, "action": "SELL", "ticker": tk, "shares": p["shares"], "price": px, "pnl": round((px - cost) * p["shares"], 2), "note": rsn})
        else:
            final_pos.append(p)

    base_max_ratio = 0.20 if macro_bull else 0.10
    held = {p["ticker"] for p in final_pos}
    nav = round(cash + sum(p["shares"] * p["currentPrice"] for p in final_pos), 2)
    for tk in buy_targets:
        if tk in qmap and tk not in held and tk not in sell_targets and not qmap[tk]["structureBroken"] and tk not in blocked_buy:
            px = qmap[tk]["price"]
            atr_dec = (qmap[tk].get("atrPct", 2.5)) / 100.0
            atr_cap = 0.012 / (2.0 * atr_dec)
            dyn_ratio = max(0.05, min(base_max_ratio, atr_cap))
            bud = min(nav * dyn_ratio, cash)
            sh = int(bud // px) if bud >= px * 2 else 0
            if sh > 0:
                cash = round(cash - sh * px, 2)
                final_pos.append({
                    "ticker": tk, "shares": sh, "avgCost": px, "currentPrice": px, "highestPrice": px,
                    "atrPct": qmap[tk].get("atrPct", 2.5), "allocPct": round(dyn_ratio * 100, 1)
                })
                held.add(tk)
                trades.insert(0, {"date": TODAY, "action": "BUY", "ticker": tk, "shares": sh, "price": px, "pnl": 0.0, "note": f"{qmap[tk]['reason']} [ATR倉位{dyn_ratio*100:.1f}%]"})

    nav = round(cash + sum(p["shares"] * p["currentPrice"] for p in final_pos), 2)
    prev_hist = [h for h in db.get("navHistory", []) if h["date"] != TODAY]
    spy_base = snum(db.get("spyBasePrice", 0.0))
    if spy_base <= 0 and spy_m:
        spy_base = spy_m["price"] if len(prev_hist) == 0 else spy_m.get("prevPrice", spy_m["price"])
    spy_nav = round(100000.0 * (spy_m["price"] / spy_base), 2) if (spy_m and spy_base > 0) else 100000.0

    norm_prev = [{"date": h["date"], "nav": h["nav"], "spyNav": h.get("spyNav", 100000.0 if idx == 0 else spy_nav)} for idx, h in enumerate(prev_hist)]
    hist = norm_prev + [{"date": TODAY, "nav": nav, "spyNav": spy_nav}]
    rev = ai_out.get("weeklyReview") if (ai_out and ai_out.get("weeklyReview")) else {"weekLabel": f"備援模式 ({TODAY})", "summary": f"AI連線狀態: {ai_info}", "goodDecisions": ["嚴守右側確認、3日冷卻期與ATR動態倉位控制"], "badDecisions": ["無"], "improvements": ["等待模型負載恢復"]}
    if ai_out and ai_out.get("weeklyReview"):
        rev["weekLabel"] = f"犀牛哥AI推演 ({TODAY})"

    db.update({
        "lastUpdated": f"{TODAY} (美國AI雲端同步)",
        "macroBullish": macro_bull,
        "macroText": "🟢 大盤多頭進攻環境（SPY/QQQ站穩20MA・ATR動態上限20%）" if macro_bull else "🟡 大盤震盪防禦環境（SPY/QQQ承壓・ATR動態上限10%）",
        "spyBasePrice": spy_base,
        "cash": cash,
        "watchlist": wlist,
        "positions": final_pos,
        "trades": trades[:50],
        "navHistory": hist[-90:],
        "weeklyReview": rev
    })

    kv_sync("PUT", db)

    open(DATA_FILE, "w", encoding="utf-8").write(json.dumps(db, ensure_ascii=False, indent=2, allow_nan=False))
    if os.path.exists(HTML_FILE):
        html = open(HTML_FILE, "r", encoding="utf-8").read()
        emb = json.dumps(db, ensure_ascii=False, allow_nan=False)
        html = re.sub(r"/\*DATA_START\*/.*?/\*DATA_END\*/", lambda _: f"/*DATA_START*/window.EMBEDDED_DATA = {emb};/*DATA_END*/", html, flags=re.DOTALL)
        open(HTML_FILE, "w", encoding="utf-8").write(html)
    print("=== 執行完畢 ===", flush=True)

if __name__ == "__main__":
    main()

import os
import json
import math
import time
import datetime
import requests
import pandas as pd
import yfinance as yf
from google import genai
from google.genai import types

# ==========================================
# 環境變數與系統常數設定
# ==========================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_KV_NAMESPACE_ID = os.environ.get("CF_KV_NAMESPACE_ID", "").strip()
CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()

DEFAULT_UNIVERSE = [
    "NVDA", "MSFT", "GOOGL", "AAPL", "TSLA",
    "MU", "ISRG", "PLTR", "META", "AMZN", "BAC", "KO"
]

# 備援模型清單（優先低延遲高可用模型，避免單一節點 503 塞車）
GEMINI_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-2.0-flash"
]


def round2(val):
    return round(float(val) + 1e-9, 2)


def get_utc8_today():
    now_utc8 = datetime.datetime.utcnow() + datetime.timedelta(hours=8)
    return now_utc8.strftime("%Y-%m-%d"), now_utc8.strftime("%Y-%m-%d %H:%M:%S")


# ==========================================
# Cloudflare KV 讀寫介面
# ==========================================
def load_state_from_kv():
    if CF_ACCOUNT_ID and CF_KV_NAMESPACE_ID and CF_API_TOKEN:
        url = (
            f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}"
            f"/storage/kv/namespaces/{CF_KV_NAMESPACE_ID}/values/LATEST_STATE"
        )
        headers = {"Authorization": f"Bearer {CF_API_TOKEN}"}
        try:
            res = requests.get(url, headers=headers, timeout=15)
            if res.status_code == 200 and res.text:
                print("成功從 Cloudflare KV 讀取最新狀態")
                return json.loads(res.text)
        except Exception as e:
            print(f"讀取 Cloudflare KV 異常，改讀本地備份: {e}")

    for path in ["public/data.json", "data.json"]:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)

    return {
        "cash": 100000.0,
        "spyBasePrice": 0.0,
        "navHistory": [],
        "positions": [],
        "trades": [],
        "watchlist": []
    }


def save_state_to_kv_and_file(state):
    payload_str = json.dumps(state, ensure_ascii=False, indent=2)
    os.makedirs("public", exist_ok=True)
    with open("public/data.json", "w", encoding="utf-8") as f:
        f.write(payload_str)

    if CF_ACCOUNT_ID and CF_KV_NAMESPACE_ID and CF_API_TOKEN:
        url = (
            f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}"
            f"/storage/kv/namespaces/{CF_KV_NAMESPACE_ID}/values/LATEST_STATE"
        )
        headers = {
            "Authorization": f"Bearer {CF_API_TOKEN}",
            "Content-Type": "application/json"
        }
        try:
            res = requests.put(url, headers=headers, data=payload_str.encode("utf-8"), timeout=20)
            if res.status_code in (200, 201):
                print("Cloudflare KV 寫入成功")
            else:
                print(f"Cloudflare KV 寫入失敗 ({res.status_code}): {res.text[:150]}")
        except Exception as e:
            print(f"Cloudflare KV 連線錯誤: {e}")


# ==========================================
# 行情、技術指標與財報日避險護盾
# ==========================================
def check_earnings_within_days(ticker_obj, threshold_days=2):
    """檢查距離下一次財報公布是否 <= 2 個交易日"""
    try:
        cal = ticker_obj.calendar
        next_date = None
        if isinstance(cal, dict) and "Earnings Date" in cal:
            ed_list = cal["Earnings Date"]
            if ed_list:
                next_date = ed_list[0]
        elif isinstance(cal, pd.DataFrame) and not cal.empty:
            if "Earnings Date" in cal.index:
                next_date = cal.loc["Earnings Date"].iloc[0]

        if next_date is not None:
            if hasattr(next_date, "date"):
                next_date = next_date.date()
            elif isinstance(next_date, str):
                next_date = datetime.date.fromisoformat(next_date[:10])
            today_d = datetime.date.today()
            diff = (next_date - today_d).days
            if 0 <= diff <= threshold_days + 1:
                return True, str(next_date)
    except Exception:
        pass
    return False, None


def fetch_stock_metrics(ticker):
    try:
        tk = yf.Ticker(ticker)
        hist = tk.history(period="6mo", interval="1d", auto_adjust=True)
        if hist is None or len(hist) < 50:
            return None

        c = hist["Close"].dropna().tolist()
        h = hist["High"].dropna().tolist()
        l = hist["Low"].dropna().tolist()
        v = hist["Volume"].dropna().tolist()

        px = round2(c[-1])
        prev_px = round2(c[-2])
        prev_low = round2(l[-2])
        cur_low = round2(l[-1])

        ma5 = round2(sum(c[-5:]) / 5)
        prev_ma5 = round2(sum(c[-6:-1]) / 5)
        ma20 = round2(sum(c[-20:]) / 20)
        ma50 = round2(sum(c[-50:]) / 50)

        gains, losses = 0.0, 0.0
        for i in range(len(c) - 14, len(c)):
            diff = c[i] - c[i - 1]
            if diff >= 0:
                gains += diff
            else:
                losses -= diff
        rsi = 100.0 if losses == 0 else round2(100.0 - 100.0 / (1.0 + gains / losses))

        avg_vol20 = (sum(v[-21:-1]) / 20.0) if len(v) >= 21 else max(1.0, sum(v) / len(v))
        vol_ratio = round2(v[-1] / max(1.0, avg_vol20))

        tr_list = []
        for i in range(len(c) - 14, len(c)):
            tr = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
            tr_list.append(tr)
        atr14 = round2(sum(tr_list) / 14.0)
        atr_pct = round2((atr14 / px) * 100.0) if px > 0 else 2.5

        right_side_bottom = bool(px > ma5 and px > prev_px and cur_low >= prev_low * 0.995)
        structure_broken = bool(
            (px < ma20 and ma5 < prev_ma5 and px < prev_low) or (px < ma50 and vol_ratio >= 1.1)
        )

        near_earnings, earnings_date = (False, None)
        if ticker not in ("SPY", "QQQ"):
            near_earnings, earnings_date = check_earnings_within_days(tk, threshold_days=2)

        return {
            "ticker": ticker,
            "price": px,
            "prevPrice": prev_px,
            "ma5": ma5,
            "ma20": ma20,
            "ma50": ma50,
            "rsi": rsi,
            "atr14": atr14,
            "atrPct": atr_pct,
            "volRatio": vol_ratio,
            "rightSideBottom": right_side_bottom,
            "structureBroken": structure_broken,
            "nearEarnings": near_earnings,
            "earningsDate": earnings_date
        }
    except Exception as e:
        print(f"抓取 {ticker} 失敗: {e}")
        return None


# ==========================================
# Gemini AI 犀牛哥策略決策引擎（含防 503 多模型備援）
# ==========================================
def run_gemini_strategy(macro_bull, market_snapshot, positions, cooldown_list):
    if not GEMINI_API_KEY:
        print("未設定 GEMINI_API_KEY，改用量化規則備援")
        return None

    client = genai.Client(api_key=GEMINI_API_KEY)
    prompt = f"""
你是一位嚴格遵守「犀牛哥交易哲學」的美股現貨量化基金經理人（嚴禁期權與槓桿ETF）。
今日大盤環境：{"多頭進攻環境（SPY/QQQ站穩20MA，基礎上限20%）" if macro_bull else "震盪防禦環境（SPY/QQQ承壓，基礎上限10%）"}
3日冷卻期禁買名單：{cooldown_list}
目前持倉：{json.dumps(positions, ensure_ascii=False)}
最新美股技術面與財報護盾快照：{json.dumps(market_snapshot, ensure_ascii=False)}

請嚴格遵守以下鐵律輸出純 JSON（不要包含 Markdown 標記）：
1. 凡 nearEarnings 為 true（距離財報 <= 2天）、或 inCooldown 為 true 者，嚴禁評級為 BUY，必須列為 WATCH 或 AVOID。
2. 凡 structureBroken 為 true 者，列為 AVOID。
3. 僅有同時具備主敘事、rightSideBottom 為 true 且 volRatio >= 1.05 的強勢股才可列為 BUY。
4. 輸出格式必須包含：
{{
  "decisions": [
    {{
      "ticker": "代碼",
      "name": "英文全名",
      "status": "BUY | HOLD | WATCH | DIP | AVOID",
      "reason": "繁體中文犀牛哥一句話點評"
    }}
  ],
  "weeklyReview": {{
    "weekLabel": "犀牛哥AI推演 ({get_utc8_today()[0]})",
    "summary": "大盤結構與今日操作總結（80字內）",
    "goodDecisions": ["做得好的決策1", "做得好的決策2"],
    "badDecisions": ["需警惕的風險或失誤"],
    "improvements": ["具體風控執行建議1", "具體風控執行建議2"]
  }}
}}
"""

    for model_name in GEMINI_MODELS:
        try:
            print(f"正在呼叫美國機房 Gemini 模型: {model_name} ...")
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.2,
                    response_mime_type="application/json",
                    http_options={"timeout": 25000}
                )
            )
            raw_text = (response.text or "").strip()
            if raw_text.startswith("```"):
                raw_text = raw_text.strip("`").replace("json\n", "", 1).strip()
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict) and "decisions" in parsed:
                print(f"模型 {model_name} 推演成功！")
                return parsed
        except Exception as e:
            print(f"模型切換備援: [{model_name}] {e}")
            time.sleep(1)

    return None


# ==========================================
# 主執行流程
# ==========================================
def main():
    today_str, now_ts = get_utc8_today()
    db = load_state_from_kv()

    # 1. 計算 3 日冷卻期禁買名單
    today_dt = datetime.date.fromisoformat(today_str)
    cooldown_set = set()
    for t in db.get("trades", []):
        if t.get("action") == "SELL" and t.get("date") and t.get("ticker"):
            try:
                td = datetime.date.fromisoformat(t["date"][:10])
                if 0 <= (today_dt - td).days <= 3:
                    cooldown_set.add(t["ticker"])
            except Exception:
                pass

    # 2. 抓取全市場指標
    held_tickers = [p["ticker"] for p in db.get("positions", [])]
    watch_tickers = [w["ticker"] for w in db.get("watchlist", [])]
    all_tickers = list(dict.fromkeys(["SPY", "QQQ"] + held_tickers + watch_tickers + DEFAULT_UNIVERSE))

    qmap = {}
    for tk in all_tickers:
        m = fetch_stock_metrics(tk)
        if m:
            m["inCooldown"] = tk in cooldown_set
            qmap[tk] = m

    spy_m = qmap.get("SPY")
    qqq_m = qmap.get("QQQ")
    macro_bull = bool(spy_m and qqq_m and spy_m["price"] > spy_m["ma20"] and qqq_m["price"] > qqq_m["ma20"])
    base_cap_pct = 0.20 if macro_bull else 0.10

    # 3. 執行現有持倉風控結算（-7% 硬停損 / +12% 回撤 5% 移動停利 / 結構破位平倉）
    cash = float(db.get("cash", 100000.0))
    trades = list(db.get("trades", []))
    surviving_positions = []

    for p in db.get("positions", []):
        tk = p["ticker"]
        cost = float(p["avgCost"])
        shares = int(p["shares"])
        m = qmap.get(tk)
        px = m["price"] if m else float(p["currentPrice"])
        highest = max(float(p.get("highestPrice", px)), px)

        pnl_pct = (px - cost) / cost
        max_pct = (highest - cost) / cost
        drawdown = (px - highest) / highest

        sell_note = None
        if pnl_pct <= -0.07:
            sell_note = f"硬停損觸發({pnl_pct*100:.1f}%)"
        elif max_pct >= 0.12 and drawdown <= -0.05:
            sell_note = f"移動停利觸發(回撤{drawdown*100:.1f}%)"
        elif m and m["structureBroken"]:
            sell_note = "[犀牛策略] 關鍵結構破位主動平倉"

        if sell_note:
            cash = round2(cash + shares * px)
            cooldown_set.add(tk)
            trades.insert(0, {
                "date": today_str,
                "action": "SELL",
                "ticker": tk,
                "shares": shares,
                "price": px,
                "pnl": round2((px - cost) * shares),
                "note": sell_note
            })
        else:
            surviving_positions.append({
                **p,
                "currentPrice": px,
                "highestPrice": highest,
                "stopLoss": round2(cost * 0.93),
                "trailingTrigger": round2(cost * 1.12),
                "atrPct": m["atrPct"] if m else p.get("atrPct", 2.5)
            })

    # 4. 呼叫 Gemini 進行策略分類與覆盤
    snapshot_list = [qmap[tk] for tk in all_tickers if tk in qmap and tk not in ("SPY", "QQQ")]
    ai_res = run_gemini_strategy(macro_bull, snapshot_list, surviving_positions, list(cooldown_set))

    ai_map = {}
    if ai_res and isinstance(ai_res.get("decisions"), list):
        for item in ai_res["decisions"]:
            if item.get("ticker"):
                ai_map[item["ticker"].upper()] = item

    held_set = {p["ticker"] for p in surviving_positions}
    new_watchlist = []
    buy_candidates = []

    for tk in all_tickers:
        if tk in ("SPY", "QQQ") or tk not in qmap:
            continue
        m = qmap[tk]
        ai_item = ai_map.get(tk, {})
        status = ai_item.get("status", "WATCH")
        reason = ai_item.get("reason", "持續觀察量價結構與均線支撐。")
        name = ai_item.get("name", tk)

        # 硬性風控濾網覆寫（確保財報護盾、冷卻期與破位絕不被 AI 誤判買進）
        if tk in held_set:
            status = "HOLD"
        elif m["nearEarnings"]:
            status = "WATCH"
            reason = f"[財報護盾] 距離財報公布({m['earningsDate']}) <= 2日，暫停買進規避跳空風險。"
        elif tk in cooldown_set:
            status = "AVOID" if m["structureBroken"] else "WATCH"
            reason = f"[3日冷卻期] 近期已平倉出清，冷卻期間嚴禁重複進場。"
        elif m["structureBroken"]:
            status = "AVOID"
        else:
            if not ai_map:
                if m["rightSideBottom"] and m["volRatio"] >= 1.1:
                    status = "BUY"
                    reason = "右側放量止跌站穩均線，符合犀牛哥進場條件。"
                elif m["rsi"] < 38:
                    status = "DIP"
                    reason = "回測超賣支撐區，等待右側止跌紅K確認。"
            if status == "BUY" and not (m["rightSideBottom"] and m["volRatio"] >= 1.0):
                status = "WATCH"

        if status == "BUY" and tk not in held_set:
            buy_candidates.append((m["volRatio"], tk, m, reason))

        new_watchlist.append({
            "ticker": tk,
            "name": name,
            "status": status,
            "price": m["price"],
            "rsi": m["rsi"],
            "volRatio": m["volRatio"],
            "atrPct": m["atrPct"],
            "rightSideBottom": m["rightSideBottom"],
            "structureBroken": m["structureBroken"],
            "inCooldown": tk in cooldown_set,
            "nearEarnings": m["nearEarnings"],
            "reason": reason
        })

    # 5. 執行新開倉買進（疊加 ATR 波動率逆向折減公式）
    cur_nav = round2(cash + sum(p["shares"] * p["currentPrice"] for p in surviving_positions))
    buy_candidates.sort(reverse=True, key=lambda x: x[0])

    for _, tk, m, reason in buy_candidates[:2]:
        atr_pct = max(1.0, float(m["atrPct"]))
        atr_scale = min(1.0, 3.0 / atr_pct)
        effective_cap_pct = round(base_cap_pct * atr_scale, 4)
        budget = min(cash * 0.95, cur_nav * effective_cap_pct)
        px = m["price"]
        shares = int(math.floor(budget / px))
        if shares >= 1 and budget >= 1500:
            cost_total = round2(shares * px)
            cash = round2(cash - cost_total)
            surviving_positions.append({
                "ticker": tk,
                "shares": shares,
                "avgCost": px,
                "currentPrice": px,
                "highestPrice": px,
                "stopLoss": round2(px * 0.93),
                "trailingTrigger": round2(px * 1.12),
                "atrPct": m["atrPct"]
            })
            trades.insert(0, {
                "date": today_str,
                "action": "BUY",
                "ticker": tk,
                "shares": shares,
                "price": px,
                "pnl": 0.0,
                "note": f"[犀牛策略] {reason}（ATR動態上限 {effective_cap_pct*100:.1f}%）"
            })
            for w in new_watchlist:
                if w["ticker"] == tk:
                    w["status"] = "HOLD"

    # 6. 結算淨值與 SPY 基準對比
    final_nav = round2(cash + sum(p["shares"] * p["currentPrice"] for p in surviving_positions))
    prev_hist = [h for h in db.get("navHistory", []) if h.get("date") != today_str]
    spy_base = float(db.get("spyBasePrice", 0.0))
    if spy_base <= 0 and spy_m:
        spy_base = spy_m["price"] if not prev_hist else spy_m["prevPrice"]
    spy_nav = round2(100000.0 * (spy_m["price"] / spy_base)) if (spy_m and spy_base > 0) else 100000.0

    updated_hist = (prev_hist + [{"date": today_str, "nav": final_nav, "spyNav": spy_nav}])[-90:]
    spy_return = round2(((spy_nav - 100000.0) / 100000.0) * 100.0)
    alpha_return = round2(((final_nav - spy_nav) / 100000.0) * 100.0)

    weekly_review = (
        ai_res.get("weeklyReview")
        if (ai_res and isinstance(ai_res.get("weeklyReview"), dict))
        else db.get("weeklyReview", {
            "weekLabel": f"犀牛哥AI推演 ({today_str})",
            "summary": "已完成今日盤後風控結算與 ATR 動態倉位檢核。",
            "goodDecisions": ["嚴守財報避險護盾、3日冷卻期與ATR波動率倉位縮放"],
            "badDecisions": ["無"],
            "improvements": ["持續追蹤持倉移動停利推進"]
        })
    )

    next_state = {
        "date": today_str,
        "lastUpdated": f"{now_ts} (美國雲端AI推演完成)",
        "macroBullish": macro_bull,
        "macroText": (
            "🟢 大盤多頭進攻環境（SPY/QQQ站穩20MA・ATR動態上限20%）"
            if macro_bull
            else "🟡 大盤震盪防禦環境（SPY/QQQ承壓・ATR動態上限10%）"
        ),
        "spyBasePrice": spy_base,
        "cash": cash,
        "nav": final_nav,
        "spyReturn": spy_return,
        "alphaReturn": alpha_return,
        "navHistory": updated_hist,
        "watchlist": new_watchlist,
        "positions": surviving_positions,
        "trades": trades[:60],
        "weeklyReview": weekly_review
    }

    save_state_to_kv_and_file(next_state)
    print("=== 執行完畢 ===")


if __name__ == "__main__":
    main()

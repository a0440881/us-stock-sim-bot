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
# 環境變數與純美股個股池（嚴禁 ETF / 期權）
# ==========================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_KV_NAMESPACE_ID = os.environ.get("CF_KV_NAMESPACE_ID", "").strip()
CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()

# 犀牛哥主敘事核心個股池（純美股現貨個股，不含任何 ETF）
RHINO_STOCK_UNIVERSE = [
    "NVDA", "MSFT", "AVGO", "META", "AMZN", "GOOGL", "AAPL",
    "PLTR", "CRM", "NOW", "ISRG", "LLY", "MU", "TSLA", "NFLX"
]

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
                return json.loads(res.text)
        except Exception as e:
            print(f"讀取 Cloudflare KV 異常: {e}")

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
        except Exception as e:
            print(f"Cloudflare KV 連線錯誤: {e}")


# ==========================================
# 行情、均線結構與財報日護盾
# ==========================================
def check_earnings_within_days(ticker_obj, threshold_days=2):
    try:
        cal = ticker_obj.calendar
        next_date = None
        if isinstance(cal, dict) and "Earnings Date" in cal and cal["Earnings Date"]:
            next_date = cal["Earnings Date"][0]
        elif isinstance(cal, pd.DataFrame) and not cal.empty and "Earnings Date" in cal.index:
            next_date = cal.loc["Earnings Date"].iloc[0]

        if next_date is not None:
            if hasattr(next_date, "date"):
                next_date = next_date.date()
            elif isinstance(next_date, str):
                next_date = datetime.date.fromisoformat(next_date[:10])
            diff = (next_date - datetime.date.today()).days
            if 0 <= diff <= threshold_days + 1:
                return True, str(next_date)
    except Exception:
        pass
    return False, None


def fetch_stock_metrics(ticker):
    try:
        tk = yf.Ticker(ticker)
        hist = tk.history(period="6mo", interval="1d", auto_adjust=True)
        if hist is None or len(hist) < 55:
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
        ma10 = round2(sum(c[-10:]) / 10)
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

        tr_list = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(len(c) - 14, len(c))]
        atr14 = round2(sum(tr_list) / 14.0)
        atr_pct = round2((atr14 / px) * 100.0) if px > 0 else 2.5

        # 犀牛哥多頭結構：價格 > MA20 > MA50，且連續 2 日站穩 5MA + 放量確認
        bull_trend = bool(px > ma20 and ma20 > ma50)
        two_day_above_ma5 = bool(px > ma5 and prev_px >= prev_ma5 and cur_low >= prev_low * 0.995)
        right_side_confirm = bool(bull_trend and two_day_above_ma5 and vol_ratio >= 1.20 and 50 <= rsi <= 68)

        # 結構破位條件：帶量跌破 20MA 且 5MA 拐頭向下，或放量跌破 50MA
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
            "ma10": ma10,
            "ma20": ma20,
            "ma50": ma50,
            "rsi": rsi,
            "atr14": atr14,
            "atrPct": atr_pct,
            "volRatio": vol_ratio,
            "bullTrend": bull_trend,
            "rightSideBottom": right_side_confirm,
            "structureBroken": structure_broken,
            "nearEarnings": near_earnings,
            "earningsDate": earnings_date
        }
    except Exception as e:
        print(f"抓取 {ticker} 失敗: {e}")
        return None


# ==========================================
# Gemini AI 犀牛哥選股與覆盤引擎
# ==========================================
def run_gemini_rhino_analysis(macro_bull, market_snapshot, positions, cooldown_list):
    if not GEMINI_API_KEY:
        return None

    client = genai.Client(api_key=GEMINI_API_KEY)
    prompt = f"""
你是嚴格執行「美股犀牛哥實戰交易哲學」的純美股現貨投資總監（只買個股，嚴禁任何ETF、期權與槓桿商品）。
今日大盤總閘門狀態：{"🟢 多頭進攻環境（SPY與QQQ雙雙站穩20MA，允許精選主敘事龍頭開倉）" if macro_bull else "🔴 震盪防禦模式（SPY或QQQ跌破20MA，啟動『只賣不買』空倉防禦鐵律，嚴禁新開倉）"}
3日冷卻期禁買名單：{cooldown_list}
目前持倉明細：{json.dumps(positions, ensure_ascii=False)}
純美股核心觀察池快照：{json.dumps(market_snapshot, ensure_ascii=False)}

請嚴格遵守以下犀牛哥鐵律輸出純 JSON（不要包含 Markdown 標記）：
1. 若大盤為「🔴 震盪防禦模式」，所有未持有標的嚴禁標記為 BUY，只能列為 WATCH、DIP 或 AVOID。
2. 即使大盤為多頭，只有同時符合「主敘事龍頭 + rightSideBottom為true（連續2日站穩5MA、多頭排列且量比>=1.2）」且無財報風險（nearEarnings=false）、無冷卻期（inCooldown=false）的個股才可標記為 BUY。
3. 絕不抄底下跌趨勢股（bullTrend=false 的股票禁止買進，跌破支撐一律 AVOID）。
4. 輸出格式：
{{
  "decisions": [
    {{
      "ticker": "代碼",
      "name": "英文全名",
      "status": "BUY | HOLD | WATCH | DIP | AVOID",
      "reason": "繁體中文犀牛哥結構與主敘事點評"
    }}
  ],
  "weeklyReview": {{
    "weekLabel": "犀牛哥AI推演 ({get_utc8_today()[0]})",
    "summary": "大盤結構、主敘事輪動與今日風控執行總結（85字內）",
    "goodDecisions": ["做得好的風控或選股決策"],
    "badDecisions": ["需警惕的盤面風險或操作檢討"],
    "improvements": ["下一個交易日具體紀律執行重點"]
  }}
}}
"""

    for model_name in GEMINI_MODELS:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.15,
                    response_mime_type="application/json",
                    http_options={"timeout": 25000}
                )
            )
            raw_text = (response.text or "").strip()
            if raw_text.startswith("```"):
                raw_text = raw_text.strip("`").replace("json\n", "", 1).strip()
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict) and "decisions" in parsed:
                return parsed
        except Exception as e:
            print(f"模型切換備援 [{model_name}]: {e}")
            time.sleep(1)

    return None


# ==========================================
# 主執行引擎（含 +6% 保本、+12% 減半鎖利與大盤總開關）
# ==========================================
def main():
    today_str, now_ts = get_utc8_today()
    db = load_state_from_kv()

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

    # 只抓取 SPY/QQQ 作為大盤氣象站，交易標的僅限純美股個股
    held_tickers = [p["ticker"] for p in db.get("positions", []) if p["ticker"] not in ("SPY", "QQQ")]
    all_tickers = list(dict.fromkeys(["SPY", "QQQ"] + held_tickers + RHINO_STOCK_UNIVERSE))

    qmap = {}
    for tk in all_tickers:
        m = fetch_stock_metrics(tk)
        if m:
            m["inCooldown"] = tk in cooldown_set
            qmap[tk] = m

    spy_m = qmap.get("SPY")
    qqq_m = qmap.get("QQQ")
    # 大盤總開關：SPY 與 QQQ 必須雙雙站穩 20MA 才允許開新倉
    macro_bull = bool(spy_m and qqq_m and spy_m["price"] > spy_m["ma20"] and qqq_m["price"] > qqq_m["ma20"])
    base_cap_pct = 0.20 if macro_bull else 0.0

    # 1. 持倉風控結算（-7% 硬停損 / +6% 保本上移 / +12% 減半鎖利 / 結構破位平倉）
    cash = float(db.get("cash", 100000.0))
    trades = list(db.get("trades", []))
    surviving_positions = []

    for p in db.get("positions", []):
        tk = p["ticker"]
        if tk in ("SPY", "QQQ"):
            continue
        cost = float(p["avgCost"])
        shares = int(p["shares"])
        m = qmap.get(tk)
        px = m["price"] if m else float(p["currentPrice"])
        highest = max(float(p.get("highestPrice", px)), px)
        half_sold = bool(p.get("halfSold", False))

        pnl_pct = (px - cost) / cost
        max_pct = (highest - cost) / cost
        drawdown = (px - highest) / highest

        # 動態停損線：最高曾漲超 +6% 後，停損自動上移至成本價保本（0%）
        dynamic_stop_px = round2(cost * 1.002) if max_pct >= 0.06 else round2(cost * 0.93)

        sell_note = None
        if px <= dynamic_stop_px:
            sell_note = (
                f"[犀牛保本] 觸及成本保本保護線 (${dynamic_stop_px})"
                if max_pct >= 0.06
                else f"硬停損觸發 ({pnl_pct*100:.1f}%)"
            )
        elif half_sold and m and px < m["ma10"]:
            sell_note = f"[犀牛移動停利] 剩餘半倉跌破10MA鎖定波段利潤 (+{pnl_pct*100:.1f}%)"
        elif max_pct >= 0.12 and drawdown <= -0.05:
            sell_note = f"移動停利觸發 (高點回撤 {drawdown*100:.1f}%)"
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
            # 首次獲利達 +12% 時，自動減半鎖利（賣出 50% 倉位），剩餘倉位讓利潤奔跑
            if pnl_pct >= 0.12 and not half_sold and shares >= 2:
                sell_shares = shares // 2
                keep_shares = shares - sell_shares
                cash = round2(cash + sell_shares * px)
                trades.insert(0, {
                    "date": today_str,
                    "action": "SELL",
                    "ticker": tk,
                    "shares": sell_shares,
                    "price": px,
                    "pnl": round2((px - cost) * sell_shares),
                    "note": f"[犀牛分批鎖利] 獲利達+{pnl_pct*100:.1f}%，減半鎖定利潤，剩餘半倉守10MA"
                })
                shares = keep_shares
                half_sold = True

            surviving_positions.append({
                **p,
                "shares": shares,
                "halfSold": half_sold,
                "currentPrice": px,
                "highestPrice": highest,
                "stopLoss": dynamic_stop_px,
                "trailingTrigger": round2(cost * 1.12),
                "atrPct": m["atrPct"] if m else p.get("atrPct", 2.5)
            })

    # 2. Gemini AI 策略分析
    snapshot_list = [qmap[tk] for tk in RHINO_STOCK_UNIVERSE if tk in qmap]
    ai_res = run_gemini_rhino_analysis(macro_bull, snapshot_list, surviving_positions, list(cooldown_set))
    ai_map = {item["ticker"].upper(): item for item in (ai_res or {}).get("decisions", []) if item.get("ticker")}

    held_set = {p["ticker"] for p in surviving_positions}
    new_watchlist = []
    buy_candidates = []

    for tk in RHINO_STOCK_UNIVERSE:
        if tk not in qmap:
            continue
        m = qmap[tk]
        ai_item = ai_map.get(tk, {})
        status = ai_item.get("status", "WATCH")
        reason = ai_item.get("reason", "等待大盤與右側放量確認。")
        name = ai_item.get("name", tk)

        if tk in held_set:
            status = "HOLD"
        elif not macro_bull:
            # 大盤防禦期「只賣不買」硬性總閘門
            status = "AVOID" if m["structureBroken"] else "WATCH"
            if status == "WATCH":
                reason = "[大盤防禦期] SPY/QQQ承壓於20MA下方，系統啟動只賣不買保護，暫不開新倉。"
        elif m["nearEarnings"]:
            status = "WATCH"
            reason = f"[財報護盾] 距離財報公布({m['earningsDate']}) <= 2日，規避跳空風險。"
        elif tk in cooldown_set:
            status = "AVOID" if m["structureBroken"] else "WATCH"
            reason = "[3日冷卻期] 近期已平倉出清，冷卻期間嚴禁重複進場。"
        elif m["structureBroken"] or not m["bullTrend"]:
            status = "AVOID"
            reason = "未處於 Price > MA20 > MA50 多頭排列或結構已破位，犀牛策略嚴格避開。"
        else:
            if not ai_map and m["rightSideBottom"]:
                status = "BUY"
                reason = "多頭排列 + 連續2日站穩5MA放量確認，符合犀牛哥右側買點。"
            if status == "BUY" and not m["rightSideBottom"]:
                status = "WATCH"

        if status == "BUY" and tk not in held_set and macro_bull:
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

    # 3. 執行新開倉（僅在 macro_bull=True 且最多新增 2 檔最強主線個股）
    cur_nav = round2(cash + sum(p["shares"] * p["currentPrice"] for p in surviving_positions))
    if macro_bull and len(surviving_positions) < 4:
        buy_candidates.sort(reverse=True, key=lambda x: x[0])
        for _, tk, m, reason in buy_candidates[:2]:
            atr_scale = min(1.0, 3.0 / max(1.0, float(m["atrPct"])))
            effective_cap_pct = round(base_cap_pct * atr_scale, 4)
            budget = min(cash * 0.95, cur_nav * effective_cap_pct)
            px = m["price"]
            shares = int(math.floor(budget / px))
            if shares >= 1 and budget >= 2000:
                cash = round2(cash - shares * px)
                surviving_positions.append({
                    "ticker": tk,
                    "shares": shares,
                    "avgCost": px,
                    "currentPrice": px,
                    "highestPrice": px,
                    "halfSold": False,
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

    # 4. 結算淨值與儲存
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
            "summary": "已執行犀牛哥主敘事趨勢濾網、大盤只賣不買開關與保本移動停利結算。",
            "goodDecisions": ["嚴守大盤20MA總開關與純美股主線龍頭選股紀律"],
            "badDecisions": ["無"],
            "improvements": ["持續執行+6%上移保本線、+12%減半鎖利紀律"]
        })
    )

    next_state = {
        "date": today_str,
        "lastUpdated": f"{now_ts} (犀牛哥策略引擎同步)",
        "macroBullish": macro_bull,
        "macroText": (
            "🟢 大盤多頭進攻環境（SPY/QQQ站穩20MA・允許精選主敘事龍頭）"
            if macro_bull
            else "🔴 大盤震盪防禦模式（SPY/QQQ承壓・啟動『只賣不買』空倉保護）"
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
    print("=== 犀牛哥策略引擎執行完畢 ===")


if __name__ == "__main__":
    main()

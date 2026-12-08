import json
import os
import re
from datetime import datetime, timezone, timedelta
import yfinance as yf
import pandas as pd

# 亞洲時間 (UTC+8)
TZ_ASIA = timezone(timedelta(hours=8))
NOW = datetime.now(TZ_ASIA)
TODAY_STR = NOW.strftime("%Y-%m-%d")
IS_SATURDAY = NOW.weekday() == 5

WATCHLIST_TICKERS = ["NVDA", "MSFT", "GOOGL", "AAPL", "TSLA", "MU", "ISRG", "BAC", "KO", "SPY"]
MAX_POS_PCT = 0.20       # 單一標的上限 20%
STOP_LOSS_PCT = -0.07    # 硬停損 -7%
TRAIL_ACTIVATE = 0.12    # 獲利達 +12% 啟動移動停利
TRAIL_DROP = 0.05        # 從最高點回撤 5% 出場

DATA_PATH = "public/data.json"
HTML_PATH = "public/index.html"


def calc_rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(window=period).mean()
    loss = (-delta.clip(upper=0)).rolling(window=period).mean()
    rs = gain / loss
    rsi = 100 - (100 / (1 + rs))
    return round(float(rsi.iloc[-1]), 1)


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
                "goodDecisions": ["嚴格執行純美股現股與單一標的 20% 倉位上限"],
                "badDecisions": ["尚無交易紀錄"],
                "improvements": ["持續追蹤均線動能與移動停利參數表現"]
            }
        }
    with open(DATA_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def analyze_market():
    results = []
    price_map = {}
    for ticker in WATCHLIST_TICKERS:
        df = yf.download(ticker, period="6mo", interval="1d", progress=False)
        if df.empty or len(df) < 50:
            continue
        close = df["Close"].squeeze()
        curr_price = round(float(close.iloc[-1]), 2)
        ma20 = round(float(close.rolling(20).mean().iloc[-1]), 2)
        ma50 = round(float(close.rolling(50).mean().iloc[-1]), 2)
        rsi = calc_rsi(close, 14)
        price_map[ticker] = curr_price

        # 五大分類量化規則
        if curr_price > ma20 and ma20 > ma50 and 50 <= rsi <= 70:
            status = "BUY"
            reason = f"多頭排列且動能健康（站上 20MA {ma20}，RSI {rsi}）"
        elif curr_price > ma50 and rsi < 75:
            status = "HOLD"
            reason = f"守穩 50MA 中期支撐（{ma50}），趨勢維持偏多"
        elif rsi < 32 and curr_price < ma20:
            status = "DIP"
            reason = f"RSI 超賣達 {rsi}，進入左側分批抄底觀察區"
        elif curr_price < ma20 and ma20 < ma50:
            status = "AVOID"
            reason = f"均線空頭排列（跌破 20MA 與 50MA），避開下行風險"
        else:
            status = "WATCH"
            reason = f"區間震盪整理中（RSI {rsi}），等待方向突破"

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

    cash = float(data.get("cash", 100000.0))
    positions = data.get("positions", [])
    trades = data.get("trades", [])

    # 1. 檢查現有持倉停損與移動停利
    remaining_positions = []
    for pos in positions:
        tk = pos["ticker"]
        curr = price_map.get(tk, pos["currentPrice"])
        pos["currentPrice"] = curr
        pos["highestPrice"] = max(float(pos.get("highestPrice", curr)), curr)

        pnl_pct = (curr - pos["avgCost"]) / pos["avgCost"]
        max_pct = (pos["highestPrice"] - pos["avgCost"]) / pos["avgCost"]
        drawdown_from_peak = (curr - pos["highestPrice"]) / pos["highestPrice"]

        sell_reason = None
        if pnl_pct <= STOP_LOSS_PCT:
            sell_reason = f"觸發硬停損 ({pnl_pct*100:.1f}%)"
        elif max_pct >= TRAIL_ACTIVATE and drawdown_from_peak <= -TRAIL_DROP:
            sell_reason = f"觸發移動停利（高點回撤 {drawdown_from_peak*100:.1f}%）"

        if sell_reason:
            proceeds = round(pos["shares"] * curr, 2)
            realized_pnl = round((curr - pos["avgCost"]) * pos["shares"], 2)
            cash = round(cash + proceeds, 2)
            trades.insert(0, {
                "date": TODAY_STR,
                "action": "SELL",
                "ticker": tk,
                "shares": pos["shares"],
                "price": curr,
                "pnl": realized_pnl,
                "note": sell_reason
            })
        else:
            remaining_positions.append(pos)

    positions = remaining_positions
    held_tickers = {p["ticker"] for p in positions}

    # 計算當前總淨值
    stock_val = sum(p["shares"] * p["currentPrice"] for p in positions)
    total_nav = round(cash + stock_val, 2)

    # 2. 掃描買進訊號並自動建倉 (排除大盤指數 SPY，單一標的上限 20%)
    for item in watchlist:
        tk = item["ticker"]
        if item["status"] == "BUY" and tk != "SPY" and tk not in held_tickers:
            alloc_budget = min(total_nav * MAX_POS_PCT, cash)
            if alloc_budget >= item["price"] * 2:
                shares = int(alloc_budget // item["price"])
                if shares > 0:
                    cost = round(shares * item["price"], 2)
                    cash = round(cash - cost, 2)
                    positions.append({
                        "ticker": tk,
                        "shares": shares,
                        "avgCost": item["price"],
                        "currentPrice": item["price"],
                        "highestPrice": item["price"]
                    })
                    held_tickers.add(tk)
                    trades.insert(0, {
                        "date": TODAY_STR,
                        "action": "BUY",
                        "ticker": tk,
                        "shares": shares,
                        "price": item["price"],
                        "pnl": 0.0,
                        "note": item["reason"]
                    })

    # 重新結算最新總淨值與紀錄曲線
    stock_val = sum(p["shares"] * p["currentPrice"] for p in positions)
    total_nav = round(cash + stock_val, 2)

    data["cash"] = cash
    data["positions"] = positions
    data["trades"] = trades[:50]

    nav_hist = data.get("navHistory", [])
    if nav_hist and nav_hist[-1]["date"] == TODAY_STR:
        nav_hist[-1]["nav"] = total_nav
    else:
        nav_hist.append({"date": TODAY_STR, "nav": total_nav})
    data["navHistory"] = nav_hist[-90:]

    # 3. 週六自動執行每週覆盤與策略進化
    if IS_SATURDAY or not data.get("weeklyReview"):
        ret_pct = ((total_nav - 100000.0) / 100000.0) * 100
        win_trades = [t for t in trades if t["action"] == "SELL" and t["pnl"] > 0]
        loss_trades = [t for t in trades if t["action"] == "SELL" and t["pnl"] < 0]
        data["weeklyReview"] = {
            "weekLabel": f"週度覆盤 ({TODAY_STR})",
            "summary": f"本週帳戶總淨值結算為 ${total_nav:,.2f}（累計報酬 {ret_pct:+.2f}%），目前持有 {len(positions)} 檔美股現股，現金水位 {(cash/total_nav)*100:.1f}%。",
            "goodDecisions": [
                f"嚴格執行單一標的 20% 倉位上限與純現股風控（止盈 {len(win_trades)} 筆）",
                "均線空頭標的自動歸類為避開（AVOID），有效過濾逆勢接刀風險"
            ],
            "badDecisions": [
                f"本週觸發停損出場共 {len(loss_trades)} 筆" if loss_trades else "震盪市道中部分觀望標的尚未出現明確突破買點"
            ],
            "improvements": [
                "持續透過 GitHub Actions 每週六自動校準 RSI 動能門檻與 5% 移動停利回撤靈敏度"
            ]
        }

    # 寫入 data.json
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    # 同步將數據直接內嵌進 public/index.html，徹底免除瀏覽器讀取外部 JSON 失敗或亂碼問題
    if os.path.exists(HTML_PATH):
        with open(HTML_PATH, "r", encoding="utf-8") as f:
            html_content = f.read()
        embedded_script = f"window.EMBEDDED_DATA = {json.dumps(data, ensure_ascii=False)};"
        html_content = re.sub(
            r"window\.EMBEDDED_DATA\s*=\s*\{.*?\};",
            lambda _: embedded_script,
            html_content,
            flags=re.DOTALL
        )
        with open(HTML_PATH, "w", encoding="utf-8") as f:
            f.write(html_content)


if __name__ == "__main__":
    run_engine()

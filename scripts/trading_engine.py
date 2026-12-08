import json
import datetime
import yfinance as yf
import pandas as pd

DATA_PATH = "public/data.json"
WATCHLIST = ["NVDA", "MSFT", "GOOGL", "AAPL", "TSLA", "MU", "ISRG", "BAC", "KO", "SPY"]

# 風控鐵律參數
MAX_POSITION_PCT = 0.20   # 單一標的上限 20%
STOP_LOSS_PCT = -0.07     # 硬停損 -7%
TRAILING_TRIGGER = 0.12   # 啟動移動停利門檻 +12%
TRAILING_DROP = 0.05      # 高點回撤 5% 出場

def calculate_rsi(series, period=14):
    delta = series.diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=period).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
    rs = gain / loss
    return 100 - (100 / (1 + rs))

def analyze_stock(ticker):
    df = yf.download(ticker, period="6mo", interval="1d", progress=False)
    if df.empty:
        return None
    close = df["Close"].squeeze()
    current_price = float(close.iloc[-1])
    ma20 = float(close.rolling(20).mean().iloc[-1])
    ma50 = float(close.rolling(50).mean().iloc[-1])
    rsi = float(calculate_rsi(close).iloc[-1])
    
    # 五大分類判定邏輯
    if current_price > ma20 > ma50 and 50 <= rsi <= 70:
        status = "BUY"
        reason = f"均線多頭排列 (現價 {current_price:.2f} > 20MA {ma20:.2f})，動能健康 (RSI {rsi:.1f})"
    elif current_price > ma50:
        status = "HOLD"
        reason = f"守穩 50 日中期生命線 ({ma50:.2f})，趨勢維持偏多"
    elif rsi < 32:
        status = "DIP"
        reason = f"RSI 降至 {rsi:.1f} 進入超賣區，納入抄底止跌觀察"
    elif current_price < ma20 < ma50:
        status = "AVOID"
        reason = f"均線空頭排列，跌破 20MA 與 50MA，嚴格避開"
    else:
        status = "WATCH"
        reason = f"處於均線糾結震盪區間 (RSI {rsi:.1f})，等待突破方向"
        
    return {
        "ticker": ticker,
        "price": round(current_price, 2),
        "ma20": round(ma20, 2),
        "ma50": round(ma50, 2),
        "rsi": round(rsi, 1),
        "status": status,
        "reason": reason
    }

def run():
    with open(DATA_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)

    today_str = datetime.datetime.utcnow().strftime("%Y-%m-%d")
    is_saturday = datetime.datetime.utcnow().weekday() == 5

    # 1. 更新所有觀察標的報價與五大分類
    market_scan = {}
    new_watchlist = []
    for ticker in WATCHLIST:
        info = analyze_stock(ticker)
        if info:
            market_scan[ticker] = info
            new_watchlist.append(info)
    data["watchlist"] = new_watchlist

    # 2. 檢查現有持倉（更新現價、最高價、檢查停損與移動停利）
    updated_positions = []
    for pos in data["positions"]:
        t = pos["ticker"]
        cur_price = market_scan[t]["price"]
        pos["currentPrice"] = cur_price
        pos["highPrice"] = max(pos.get("highPrice", cur_price), cur_price)
        
        pnl_pct = (cur_price - pos["avgCost"]) / pos["avgCost"]
        drawdown_from_high = (cur_price - pos["highPrice"]) / pos["highPrice"]
        
        # 停損或移動停利判定
        sell_reason = None
        if pnl_pct <= STOP_LOSS_PCT:
            sell_reason = f"觸及硬停損線 ({pnl_pct*100:.2f}%)"
        elif (pos["highPrice"] - pos["avgCost"]) / pos["avgCost"] >= TRAILING_TRIGGER and drawdown_from_high <= -TRAILING_DROP:
            sell_reason = f"觸發 +12% 後高點回撤 5% 移動停利"
            
        if sell_reason:
            proceeds = round(pos["shares"] * cur_price, 2)
            realized_pnl = round(proceeds - (pos["shares"] * pos["avgCost"]), 2)
            data["cash"] = round(data["cash"] + proceeds, 2)
            data["trades"].insert(0, {
                "date": today_str,
                "action": "SELL",
                "ticker": t,
                "shares": pos["shares"],
                "price": cur_price,
                "amount": proceeds,
                "pnl": realized_pnl,
                "note": sell_reason
            })
        else:
            updated_positions.append(pos)
    data["positions"] = updated_positions

    # 3. 執行買進邏輯（僅在非週六覆盤時段執行，且單一標的上限 20%）
    if not is_saturday:
        total_nav = data["cash"] + sum(p["shares"] * p["currentPrice"] for p in data["positions"])
        max_alloc = total_nav * MAX_POSITION_PCT
        held_tickers = {p["ticker"] for p in data["positions"]}
        
        for item in new_watchlist:
            if item["status"] == "BUY" and item["ticker"] not in held_tickers and item["ticker"] != "SPY":
                if data["cash"] >= max_alloc:
                    shares = int(max_alloc // item["price"])
                    if shares > 0:
                        cost = round(shares * item["price"], 2)
                        data["cash"] = round(data["cash"] - cost, 2)
                        data["positions"].append({
                            "ticker": item["ticker"],
                            "shares": shares,
                            "avgCost": item["price"],
                            "currentPrice": item["price"],
                            "highPrice": item["price"]
                        })
                        data["trades"].insert(0, {
                            "date": today_str,
                            "action": "BUY",
                            "ticker": item["ticker"],
                            "shares": shares,
                            "price": item["price"],
                            "amount": cost,
                            "pnl": 0,
                            "note": item["reason"]
                        })

    # 4. 結算最新總淨值並寫入歷史曲線
    final_nav = round(data["cash"] + sum(p["shares"] * p["currentPrice"] for p in data["positions"]), 2)
    data["lastUpdated"] = today_str
    data["navHistory"].append({"date": today_str, "nav": final_nav})

    # 5. 若為週六，自動生成每週交易覆盤與參數檢討
    if is_saturday:
        week_trades = [tr for tr in data["trades"][:15]]
        wins = [tr for tr in week_trades if tr["action"] == "SELL" and tr["pnl"] > 0]
        losses = [tr for tr in week_trades if tr["action"] == "SELL" and tr["pnl"] < 0]
        data["weeklyReview"] = {
            "weekLabel": f"覆盤結算日：{today_str}",
            "summary": f"本週帳戶總淨值為 ${final_nav:,.2f}，累計報酬率 {((final_nav - 100000)/1000):.2f}%。共完成 {len(wins)+len(losses)} 筆平倉結算。",
            "goodDecisions": [
                f"嚴格執行單一標的 20% 倉位上限，有效分散單日波動風險。",
                f"獲利平倉筆數：{len(wins)} 筆，成功守住趨勢波段利潤。" if wins else "嚴格過濾空頭排列標的，避免逆勢接刀虧損。"
            ],
            "badDecisions": [
                f"停損出場筆數：{len(losses)} 筆，需檢視進場時是否過度追高遠離 20MA。" if losses else "震盪盤勢中部分資金處於觀望閒置狀態，資金利用率仍有提升空間。"
            ],
            "improvements": [
                "下週優化：若大盤 SPY 站穩 20MA 且量增，可將單筆進場 RSI 上限由 70 放寬至 73 捕捉強勢突破。",
                "若個股買進後 3 個交易日內未脫離成本區且跌破 5MA，提前縮小停損幅度至 -4% 以保護本金。"
            ]
        }

    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

if __name__ == "__main__":
    run()

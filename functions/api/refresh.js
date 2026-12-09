export async function onRequestPost(context) {
  const { request, env } = context;
  const apiKey = env.GEMINI_API_KEY;
  if (!apiKey) {
    return new Response(JSON.stringify({ error: "未在 Cloudflare 設定 GEMINI_API_KEY" }), {
      status: 500,
      headers: { "Content-Type": "application/json" }
    });
  }

  const callGemini = async (prompt) => {
    for (const model of ["gemini-4-hydrogen", "gemini-4-neon"]) {
      try {
        const gRes = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent?key=${apiKey}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            contents: [{ parts: [{ text: prompt }] }],
            generationConfig: { responseMimeType: "application/json" }
          })
        });
        if (gRes.ok) {
          const gJson = await gRes.json();
          const rawText = gJson?.candidates?.[0]?.content?.parts?.[0]?.text;
          if (rawText) return JSON.parse(rawText);
        }
      } catch (e) {}
    }
    return null;
  };

  try {
    const body = await request.json();
    const currentData = body.currentData || {};
    const today = new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10);
    const heldTickers = (currentData.positions || []).map(p => p.ticker);
    const fallback = ["NVDA", "MSFT", "GOOGL", "AAPL", "TSLA", "MU", "ISRG", "BAC", "KO"];

    // 1. AI 自主從全美股篩選潛力標的（嚴禁期權與 ETF）
    const pickPrompt = `你是頂級美股主動型基金經理人。日期:${today}，目前持倉:${JSON.stringify(heldTickers)}。請從全美股自主篩選9檔最具波段操作價值的純美股現股代號。規則:1.只選流動性佳的美國上市個股 2.嚴禁期權、槓桿商品及任何ETF(如SPY/QQQ)。只輸出JSON:{"tickers":["NVDA","LLY","AVGO"]}`;
    const pickOut = await callGemini(pickPrompt);
    const aiPicks = Array.isArray(pickOut?.tickers)
      ? pickOut.tickers.map(t => String(t).trim().toUpperCase()).filter(t => /^[A-Z]{1,5}$/.test(t))
      : [];
    const tickers = Array.from(new Set([...heldTickers, ...(aiPicks.length >= 5 ? aiPicks : fallback)]))
      .filter(t => !["SPY", "QQQ", "IWM", "DIA"].includes(t))
      .slice(0, 10);

    // 2. 即時抓取美股報價與計算 20MA / 50MA / RSI(14)
    const quotes = [];
    for (const tk of tickers) {
      const url = `https://query1.finance.yahoo.com/v8/finance/chart/${tk}?range=3mo&interval=1d`;
      const res = await fetch(url, { headers: { "User-Agent": "Mozilla/5.0" } });
      if (!res.ok) continue;
      const json = await res.json();
      const result = json?.chart?.result?.[0];
      const closes = (result?.indicators?.quote?.[0]?.close || []).filter(v => v != null && !isNaN(v));
      if (closes.length < 50) continue;

      const metaPrice = result?.meta?.regularMarketPrice;
      const px = Number((metaPrice || closes[closes.length - 1]).toFixed(2));
      closes[closes.length - 1] = px;

      const ma20 = Number((closes.slice(-20).reduce((a, b) => a + b, 0) / 20).toFixed(2));
      const ma50 = Number((closes.slice(-50).reduce((a, b) => a + b, 0) / 50).toFixed(2));

      let gains = 0, losses = 0;
      for (let i = closes.length - 14; i < closes.length; i++) {
        const diff = closes[i] - closes[i - 1];
        if (diff >= 0) gains += diff;
        else losses -= diff;
      }
      const rs = losses === 0 ? 100 : gains / losses;
      const rsi = Number((100 - 100 / (1 + rs)).toFixed(1));

      let status = "WATCH";
      if (px > ma20 && ma20 > ma50 && rsi >= 50 && rsi <= 70) status = "BUY";
      else if (px > ma50 && rsi < 75) status = "HOLD";
      else if (rsi < 32 && px < ma20) status = "DIP";
      else if (px < ma20 && ma20 < ma50) status = "AVOID";

      quotes.push({ ticker: tk, price: px, ma20, ma50, rsi, status, reason: `均線與RSI(${rsi})即時初篩` });
    }

    // 3. 第一層風控：硬停損 -7% 與移動停利 +12% 回撤 5%
    const pmap = Object.fromEntries(quotes.map(q => [q.ticker, q.price]));
    let cash = Number(currentData.cash || 100000);
    let trades = [...(currentData.trades || [])];
    const keptPositions = [];

    for (const p of (currentData.positions || [])) {
      const px = pmap[p.ticker] || p.currentPrice;
      const highest = Math.max(p.highestPrice || px, px);
      const pnlPct = (px - p.avgCost) / p.avgCost;
      const maxPct = (highest - p.avgCost) / p.avgCost;
      const dd = (px - highest) / highest;

      if (pnlPct <= -0.07 || (maxPct >= 0.12 && dd <= -0.05)) {
        cash = Number((cash + p.shares * px).toFixed(2));
        trades.unshift({
          date: today,
          action: "SELL",
          ticker: p.ticker,
          shares: p.shares,
          price: px,
          pnl: Number(((px - p.avgCost) * p.shares).toFixed(2)),
          note: pnlPct <= -0.07 ? `硬停損賣出(${(pnlPct * 100).toFixed(1)}%)` : `移動停利賣出(回撤${(dd * 100).toFixed(1)}%)`
        });
      } else {
        keptPositions.push({ ...p, currentPrice: px, highestPrice: highest });
      }
    }

    // 4. 第二層 AI 決策：分類評級、主動平倉 AVOID 持倉與買進新標的
    const decisionPrompt = `你是專業美股量化基金經理人。日期:${today}，現金:$${cash}，目前持倉:${JSON.stringify(keptPositions)}，行情:${JSON.stringify(quotes)}。規則:純美股現股嚴禁期權，單一標的上限20%，不買ETF。請全程用繁體中文給每檔status(BUY/HOLD/WATCH/DIP/AVOID)與理由reason(25字內)。若現有持倉趨勢轉空或建議獲利了結，請放入sellTickers並將status設為AVOID。只輸出JSON:{"watchlist":[{"ticker":"NVDA","status":"BUY","reason":"..."}],"buyTickers":["NVDA"],"sellTickers":["MSFT"],"weeklyReview":{"weekLabel":"AI即時自主選股覆盤","summary":"...","goodDecisions":["..."],"badDecisions":["..."],"improvements":["..."]}}`;
    const aiOut = await callGemini(decisionPrompt);

    let buyTargets = [];
    let sellTargets = new Set();
    if (aiOut && Array.isArray(aiOut.watchlist)) {
      const amap = Object.fromEntries(aiOut.watchlist.map(x => [x.ticker, x]));
      for (const q of quotes) {
        if (amap[q.ticker]) {
          q.status = amap[q.ticker].status || q.status;
          q.reason = "[AI] " + (amap[q.ticker].reason || q.reason);
        }
      }
      buyTargets = (aiOut.buyTickers || []).filter(t => !["SPY", "QQQ", "IWM", "DIA"].includes(t));
      sellTargets = new Set([
        ...(aiOut.sellTickers || []),
        ...Object.entries(amap).filter(([_, v]) => v.status === "AVOID").map(([k]) => k)
      ]);
    } else {
      buyTargets = quotes.filter(q => q.status === "BUY").map(q => q.ticker);
    }

    // 執行 AI 主動賣出
    const finalPositions = [];
    for (const p of keptPositions) {
      if (sellTargets.has(p.ticker)) {
        const px = p.currentPrice;
        cash = Number((cash + p.shares * px).toFixed(2));
        const rsn = quotes.find(q => q.ticker === p.ticker)?.reason || "[AI] 趨勢轉弱主動賣出";
        trades.unshift({
          date: today,
          action: "SELL",
          ticker: p.ticker,
          shares: p.shares,
          price: px,
          pnl: Number(((px - p.avgCost) * p.shares).toFixed(2)),
          note: rsn
        });
      } else {
        finalPositions.push(p);
      }
    }

    // 執行 AI 買進（單一標的上限 20%）
    const heldSet = new Set(finalPositions.map(p => p.ticker));
    let nav = cash + finalPositions.reduce((s, p) => s + p.shares * p.currentPrice, 0);
    for (const tk of buyTargets) {
      if (pmap[tk] && !heldSet.has(tk) && !sellTargets.has(tk)) {
        const px = pmap[tk];
        const bud = Math.min(nav * 0.20, cash);
        const sh = bud >= px * 2 ? Math.floor(bud / px) : 0;
        if (sh > 0) {
          cash = Number((cash - sh * px).toFixed(2));
          finalPositions.push({ ticker: tk, shares: sh, avgCost: px, currentPrice: px, highestPrice: px });
          heldSet.add(tk);
          const rsn = quotes.find(q => q.ticker === tk)?.reason || "[AI] 自主選股買進";
          trades.unshift({ date: today, action: "BUY", ticker: tk, shares: sh, price: px, pnl: 0, note: rsn });
        }
      }
    }

    nav = Number((cash + finalPositions.reduce((s, p) => s + p.shares * p.currentPrice, 0)).toFixed(2));
    const navHistory = [...(currentData.navHistory || []).filter(h => h.date !== today), { date: today, nav }].slice(-90);
    const weeklyReview = aiOut?.weeklyReview || currentData.weeklyReview || {
      weekLabel: `即時行情更新 (${today})`,
      summary: "已完成最新美股報價同步與風控結算。",
      goodDecisions: ["即時同步最新美股行情"],
      badDecisions: ["無"],
      improvements: ["持續追蹤趨勢訊號"]
    };

    const updated = {
      lastUpdated: `${today} (即時同步)`,
      cash,
      watchlist: quotes,
      positions: finalPositions,
      trades: trades.slice(0, 50),
      navHistory,
      weeklyReview
    };

    return new Response(JSON.stringify(updated), {
      headers: { "Content-Type": "application/json" }
    });
  } catch (err) {
    return new Response(JSON.stringify({ error: err.message }), {
      status: 500,
      headers: { "Content-Type": "application/json" }
    });
  }
}

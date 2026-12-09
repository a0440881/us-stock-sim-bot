async function verifyToken(authHeader, secret) {
  if (!authHeader || !authHeader.startsWith("Bearer ")) return false;
  const token = authHeader.slice(7).trim();
  const dotIdx = token.lastIndexOf(".");
  if (dotIdx === -1) return false;

  const payload = token.slice(0, dotIdx);
  const sigHex = token.slice(dotIdx + 1);
  const parts = payload.split(":");
  const exp = Number(parts[parts.length - 1]);
  if (!exp || Date.now() > exp) return false;

  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const expectedBuf = await crypto.subtle.sign("HMAC", key, enc.encode(payload));
  const expectedHex = Array.from(new Uint8Array(expectedBuf)).map(b => b.toString(16).padStart(2, "0")).join("");
  return sigHex === expectedHex;
}

function getIntradayVolumeScale() {
  const now = new Date();
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    weekday: "short",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false
  }).formatToParts(now);

  const map = Object.fromEntries(parts.map(p => [p.type, p.value]));
  if (["Sat", "Sun"].includes(map.weekday)) return { scale: 1, isIntraday: false };

  const nyMins = Number(map.hour) * 60 + Number(map.minute);
  const openMins = 9 * 60 + 30;  // 09:30 ET
  const closeMins = 16 * 60;     // 16:00 ET

  if (nyMins >= openMins && nyMins < closeMins) {
    const elapsed = Math.max(15, nyMins - openMins);
    return { scale: Number((390 / elapsed).toFixed(2)), isIntraday: true };
  }
  return { scale: 1, isIntraday: false };
}

export async function onRequestPost(context) {
  const { request, env } = context;

  // 1. 安全驗證：檢查登入 Token
  const validPass = String(env.ADMIN_PASS || "888888").trim();
  const isAuthed = await verifyToken(request.headers.get("Authorization"), validPass);
  if (!isAuthed) {
    return new Response(JSON.stringify({ error: "登入憑證無效或已過期，請重新登入" }), {
      status: 401,
      headers: { "Content-Type": "application/json" }
    });
  }

  const apiKey = env.GEMINI_API_KEY;
  if (!apiKey) {
    return new Response(JSON.stringify({ error: "未在 Cloudflare 設定 GEMINI_API_KEY" }), {
      status: 500,
      headers: { "Content-Type": "application/json" }
    });
  }

  const { scale: volScale, isIntraday } = getIntradayVolumeScale();
  let lastAiError = "";

  // 2. 僅使用單一模型 gemini-4-hydrogen
  const callGemini = async (prompt) => {
    const model = "gemini-4-hydrogen";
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
      } else {
        const errTxt = await gRes.text();
        lastAiError = `[${model}] HTTP ${gRes.status}: ${errTxt.slice(0, 140)}`;
      }
    } catch (e) {
      lastAiError = `[${model}] ${e.message}`;
    }
    return null;
  };

  const fetchMetrics = async (tk) => {
    const url = `https://query1.finance.yahoo.com/v8/finance/chart/${tk}?range=3mo&interval=1d`;
    const res = await fetch(url, { headers: { "User-Agent": "Mozilla/5.0" } });
    if (!res.ok) return null;
    const json = await res.json();
    const result = json?.chart?.result?.[0];
    const q = result?.indicators?.quote?.[0] || {};
    const rawCloses = q.close || [], rawLows = q.low || [], rawVols = q.volume || [];
    const closes = [], lows = [], vols = [];
    for (let i = 0; i < rawCloses.length; i++) {
      if (rawCloses[i] != null && !isNaN(rawCloses[i])) {
        closes.push(Number(rawCloses[i]));
        lows.push(Number(rawLows[i] || rawCloses[i]));
        vols.push(Number(rawVols[i] || 0));
      }
    }
    if (closes.length < 50) return null;

    const metaPrice = result?.meta?.regularMarketPrice;
    const px = Number((metaPrice || closes[closes.length - 1]).toFixed(2));
    closes[closes.length - 1] = px;

    const prevPx = closes[closes.length - 2];
    const prevLow = lows[lows.length - 2];
    const curLow = Math.min(lows[lows.length - 1], px);

    const ma5 = Number((closes.slice(-5).reduce((a, b) => a + b, 0) / 5).toFixed(2));
    const prevMa5 = Number((closes.slice(-6, -1).reduce((a, b) => a + b, 0) / 5).toFixed(2));
    const ma20 = Number((closes.slice(-20).reduce((a, b) => a + b, 0) / 20).toFixed(2));
    const ma50 = Number((closes.slice(-50).reduce((a, b) => a + b, 0) / 50).toFixed(2));

    const avgVol20 = vols.slice(-21, -1).reduce((a, b) => a + b, 0) / 20 || 1;
    const rawCurVol = vols[vols.length - 1] || avgVol20;
    const projectedVol = isIntraday ? rawCurVol * volScale : rawCurVol;
    const volRatio = Number((projectedVol / avgVol20).toFixed(2));

    let gains = 0, losses = 0;
    for (let i = closes.length - 14; i < closes.length; i++) {
      const diff = closes[i] - closes[i - 1];
      if (diff >= 0) gains += diff;
      else losses -= diff;
    }
    const rs = losses === 0 ? 100 : gains / losses;
    const rsi = Number((100 - 100 / (1 + rs)).toFixed(1));

    const rightSideBottom = px > ma5 && px > prevPx && curLow >= prevLow * 0.995;
    const structureBroken = (px < ma20 && ma5 < prevMa5 && px < prevLow) || (px < ma50 && volRatio >= 1.1);

    return {
      ticker: tk,
      price: px,
      ma5,
      ma20,
      ma50,
      rsi,
      volRatio,
      projectedVol: isIntraday,
      rightSideBottom,
      structureBroken
    };
  };

  try {
    const body = await request.json().catch(() => ({}));
    let currentData = body.currentData || {};

    if (env.SIM_KV) {
      const kvRaw = await env.SIM_KV.get("LATEST_STATE");
      if (kvRaw) {
        try {
          const kvObj = JSON.parse(kvRaw);
          if (kvObj && kvObj.lastUpdated) currentData = kvObj;
        } catch (e) {}
      }
    }

    const today = new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10);
    const todayMs = Date.parse(today + "T00:00:00Z");

    // 3. 賣出後 3 天冷卻期名單（防洗盤）
    const cooldownSet = new Set();
    for (const t of (currentData.trades || [])) {
      if (t.action === "SELL" && t.date && t.ticker) {
        const sellMs = Date.parse(t.date + "T00:00:00Z");
        const diffDays = (todayMs - sellMs) / (24 * 3600 * 1000);
        if (diffDays >= 0 && diffDays <= 3) {
          cooldownSet.add(t.ticker);
        }
      }
    }

    const heldTickers = (currentData.positions || []).map(p => p.ticker);
    const fallback = ["NVDA", "MSFT", "GOOGL", "AAPL", "TSLA", "MU", "ISRG", "BAC", "KO"];

    // 4. 大盤環境定調（SPY / QQQ 僅作風控溫度計）
    const spyM = await fetchMetrics("SPY");
    const qqqM = await fetchMetrics("QQQ");
    const macroBullish = Boolean(spyM && qqqM && spyM.price > spyM.ma20 && qqqM.price > qqqM.ma20);
    const macroEnv = {
      regime: macroBullish ? "多頭進攻環境(單筆上限20%)" : "震盪防禦環境(單筆上限縮減至10%)",
      intradayProjected: isIntraday,
      SPY: spyM ? { price: spyM.price, ma20: spyM.ma20, ma50: spyM.ma50, volRatio: spyM.volRatio } : "無數據",
      QQQ: qqqM ? { price: qqqM.price, ma20: qqqM.ma20, ma50: qqqM.ma50, volRatio: qqqM.volRatio } : "無數據"
    };

    // 5. 犀牛哥主敘事與資金輪動選股
    const pickPrompt = `你是精通「犀牛哥交易哲學：大盤結構定調、市場主敘事、邊際資金輪動與關鍵位行為切換」的美股基金經理人。
日期:${today}，大盤環境:${JSON.stringify(macroEnv)}，目前持倉:${JSON.stringify(heldTickers)}，3日冷卻期禁買名單:${JSON.stringify(Array.from(cooldownSet))}。
請從全美股自主篩選 9 檔符合當前華爾街核心主敘事且流動性極佳的純美股現股代號（避開冷卻期名單）。嚴禁期權、槓桿商品及任何 ETF（如 SPY/QQQ/IWM）。
只輸出JSON:{"narrative":"今日美股核心主敘事一句話","tickers":["NVDA","LLY","AVGO"]}`;

    const pickOut = await callGemini(pickPrompt);
    const mainNarrative = pickOut?.narrative || "聚焦業績確定性與資金抱團龍頭";
    const aiPicks = Array.isArray(pickOut?.tickers)
      ? pickOut.tickers.map(t => String(t).trim().toUpperCase()).filter(t => /^[A-Z]{1,5}$/.test(t))
      : [];
    const tickers = Array.from(new Set([...heldTickers, ...(aiPicks.length >= 5 ? aiPicks : fallback)]))
      .filter(t => !["SPY", "QQQ", "IWM", "DIA"].includes(t))
      .slice(0, 10);

    // 6. 計算個股結構與行為切換點指標
    const quotes = [];
    for (const tk of tickers) {
      const m = await fetchMetrics(tk);
      if (!m) continue;
      const inCooldown = cooldownSet.has(tk);

      let status = "WATCH";
      if (m.structureBroken) {
        status = "AVOID";
      } else if (inCooldown) {
        status = "WATCH";
      } else if (m.price > m.ma20 && m.ma20 > m.ma50 && m.rsi >= 50 && m.rsi <= 70 && m.volRatio >= 1.0) {
        status = "BUY";
      } else if (m.rsi < 35 && m.price < m.ma20) {
        status = m.rightSideBottom ? "BUY" : "DIP";
      } else if (m.price > m.ma50 && m.rsi < 75) {
        status = "HOLD";
      }

      const volLabel = `${isIntraday ? "預估量比" : "量比"}${m.volRatio}x`;
      quotes.push({
        ...m,
        inCooldown,
        status,
        reason: inCooldown
          ? `賣出後3日冷卻期防洗盤(${volLabel})`
          : (m.structureBroken
            ? `關鍵支撐破位(${volLabel})，結構失效`
            : (m.rightSideBottom ? `右側站穩5MA不破前低，止跌確認` : `${volLabel}，觀察關鍵位行為`))
      });
    }

    // 7. 第一層硬風控兜底（-7% 硬停損 / +12% 回撤 5% 移動停利）
    const pmap = Object.fromEntries(quotes.map(q => [q.ticker, q.price]));
    let cash = Number(currentData.cash !== undefined ? currentData.cash : 100000);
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
        cooldownSet.add(p.ticker);
        trades.unshift({
          date: today,
          action: "SELL",
          ticker: p.ticker,
          shares: p.shares,
          price: px,
          pnl: Number(((px - p.avgCost) * p.shares).toFixed(2)),
          note: pnlPct <= -0.07 ? `硬停損觸發(${(pnlPct * 100).toFixed(1)}%)` : `移動停利觸發(回撤${(dd * 100).toFixed(1)}%)`
        });
      } else {
        keptPositions.push({ ...p, currentPrice: px, highestPrice: highest });
      }
    }

    // 8. 第二層犀牛哥 AI 決策
    const decisionPrompt = `你是嚴格執行「犀牛哥決策體系」的美股量化操盤手。
日期:${today}，大盤環境:${JSON.stringify(macroEnv)}，核心主敘事:${mainNarrative}，可用現金:$${cash}，目前持倉:${JSON.stringify(keptPositions)}，3日冷卻期禁買名單:${JSON.stringify(Array.from(cooldownSet))}，候選池結構數據:${JSON.stringify(quotes)}。
犀牛哥選股、買入、賣出鐵律：
1. 【純現股禁令】嚴禁期權與任何 ETF，只交易美股現股。
2. 【冷卻期與買入規則】凡在3日冷卻期名單(inCooldown=true)嚴禁買入！其餘股票只允許買入：(A) 符合主敘事且放量(volRatio>=1.0)突破站穩 20MA 的強勢龍頭；(B) 超跌股(DIP)必須滿足 rightSideBottom=true（右側站回5MA且不破前低）。若 rightSideBottom=false 嚴禁左側接刀！
3. 【賣出規則】不死守 -7% 硬停損！只要現有持倉出現 structureBroken=true（跌破20MA且5MA下彎，或放量跌破50MA）、或主敘事邏輯證偽，必須立刻放入 sellTickers 並將 status 設為 AVOID 主動平倉離場。
4. 【輸出格式】全程使用繁體中文，reason 限 28 字內，weeklyReview 必須包含「大盤結構與主敘事、條件推演、失效防線」。
只輸出JSON:{"watchlist":[{"ticker":"NVDA","status":"BUY","reason":"..."}],"buyTickers":["NVDA"],"sellTickers":["MSFT"],"weeklyReview":{"weekLabel":"犀牛哥決策推演","summary":"...","goodDecisions":["..."],"badDecisions":["..."],"improvements":["..."]}}`;

    const aiOut = await callGemini(decisionPrompt);

    let buyTargets = [];
    let sellTargets = new Set();
    if (aiOut && Array.isArray(aiOut.watchlist)) {
      const amap = Object.fromEntries(aiOut.watchlist.map(x => [x.ticker, x]));
      for (const q of quotes) {
        if (amap[q.ticker]) {
          q.status = q.inCooldown && amap[q.ticker].status === "BUY" ? "WATCH" : (amap[q.ticker].status || q.status);
          q.reason = "[犀牛策略] " + (amap[q.ticker].reason || q.reason);
        }
      }
      buyTargets = (aiOut.buyTickers || []).filter(t => !["SPY", "QQQ", "IWM", "DIA"].includes(t) && !cooldownSet.has(t));
      sellTargets = new Set([
        ...(aiOut.sellTickers || []),
        ...Object.entries(amap).filter(([_, v]) => v.status === "AVOID").map(([k]) => k),
        ...quotes.filter(q => q.structureBroken).map(q => q.ticker)
      ]);
    } else {
      buyTargets = quotes.filter(q => q.status === "BUY" && !q.structureBroken && !q.inCooldown).map(q => q.ticker);
      sellTargets = new Set(quotes.filter(q => q.structureBroken).map(q => q.ticker));
    }

    // 執行犀牛哥結構失效主動賣出
    const finalPositions = [];
    for (const p of keptPositions) {
      if (sellTargets.has(p.ticker)) {
        const px = p.currentPrice;
        cash = Number((cash + p.shares * px).toFixed(2));
        cooldownSet.add(p.ticker);
        const rsn = quotes.find(q => q.ticker === p.ticker)?.reason || "[犀牛策略] 關鍵結構失效主動平倉";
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

    // 執行犀牛哥右側買進
    const maxPosRatio = macroBullish ? 0.20 : 0.10;
    const heldSet = new Set(finalPositions.map(p => p.ticker));
    let nav = cash + finalPositions.reduce((s, p) => s + p.shares * p.currentPrice, 0);
    for (const tk of buyTargets) {
      const qItem = quotes.find(q => q.ticker === tk);
      if (qItem && !heldSet.has(tk) && !sellTargets.has(tk) && !qItem.structureBroken && !cooldownSet.has(tk)) {
        const px = qItem.price;
        const bud = Math.min(nav * maxPosRatio, cash);
        const sh = bud >= px * 2 ? Math.floor(bud / px) : 0;
        if (sh > 0) {
          cash = Number((cash - sh * px).toFixed(2));
          finalPositions.push({ ticker: tk, shares: sh, avgCost: px, currentPrice: px, highestPrice: px });
          heldSet.add(tk);
          trades.unshift({ date: today, action: "BUY", ticker: tk, shares: sh, price: px, pnl: 0, note: qItem.reason });
        }
      }
    }

    nav = Number((cash + finalPositions.reduce((s, p) => s + p.shares * p.currentPrice, 0)).toFixed(2));
    const navHistory = [...(currentData.navHistory || []).filter(h => h.date !== today), { date: today, nav }].slice(-90);
    const weeklyReview = aiOut?.weeklyReview || {
      weekLabel: lastAiError ? `備援模式 (${today})` : `犀牛哥決策推演 (${today})`,
      summary: lastAiError
        ? `AI連線狀態: ${lastAiError}`
        : `主敘事：${mainNarrative}。已完成大盤結構評估與右側買賣點檢核。`,
      goodDecisions: ["嚴守右側止跌確認、3日冷卻期與關鍵支撐破位賣出紀律"],
      badDecisions: ["無"],
      improvements: ["持續追蹤主敘事資金輪動與成交量變化"]
    };

    const finalPayload = {
      lastUpdated: `${today} (${isIntraday ? "盤中加權同步" : "雲端KV同步"})`,
      macroBullish,
      macroText: macroBullish
        ? `🟢 大盤多頭進攻環境（SPY/QQQ站穩20MA・單筆上限20%）`
        : `🟡 大盤震盪防禦環境（SPY/QQQ承壓・單筆上限縮減至10%）`,
      cash,
      watchlist: quotes,
      positions: finalPositions,
      trades: trades.slice(0, 50),
      navHistory,
      weeklyReview
    };

    if (env.SIM_KV) {
      await env.SIM_KV.put("LATEST_STATE", JSON.stringify(finalPayload));
    }

    return new Response(JSON.stringify(finalPayload), {
      headers: { "Content-Type": "application/json" }
    });
  } catch (err) {
    return new Response(JSON.stringify({ error: err.message }), {
      status: 500,
      headers: { "Content-Type": "application/json" }
    });
  }
}

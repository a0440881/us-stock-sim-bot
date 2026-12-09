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
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const expectedBuf = await crypto.subtle.sign("HMAC", key, enc.encode(payload));
  const expectedHex = Array.from(new Uint8Array(expectedBuf)).map(b => b.toString(16).padStart(2, "0")).join("");
  return sigHex === expectedHex;
}

function getIntradayVolumeScale() {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York", weekday: "short", hour: "2-digit", minute: "2-digit", hour12: false
  }).formatToParts(new Date());
  const map = Object.fromEntries(parts.map(p => [p.type, p.value]));
  if (["Sat", "Sun"].includes(map.weekday)) return { scale: 1, isIntraday: false };
  const nyMins = Number(map.hour) * 60 + Number(map.minute);
  if (nyMins >= 570 && nyMins < 960) {
    return { scale: Number((390 / Math.max(15, nyMins - 570)).toFixed(2)), isIntraday: true };
  }
  return { scale: 1, isIntraday: false };
}

export async function onRequestPost(context) {
  const { request, env } = context;

  const validPass = String(env.ADMIN_PASS || "888888").trim();
  if (!(await verifyToken(request.headers.get("Authorization"), validPass))) {
    return new Response(JSON.stringify({ error: "登入憑證已過期，請點右上角「登出」後重新登入" }), {
      status: 401, headers: { "Content-Type": "application/json" }
    });
  }

  const apiKey = env.GEMINI_API_KEY;
  if (!apiKey) {
    return new Response(JSON.stringify({ error: "未在 Cloudflare 設定 GEMINI_API_KEY" }), {
      status: 500, headers: { "Content-Type": "application/json" }
    });
  }

  const { scale: volScale, isIntraday } = getIntradayVolumeScale();
  const MODELS = ["gemini-3.8-flash", "gemini-3.1-flash-lite", "gemini-4-hydrogen"];
  let lastAiError = "";

  // 透過 Cloudflare AI Gateway 路由轉發，繞過邊緣節點地區限制
  const callGemini = async (prompt) => {
    const cfAccountId = String(env.CF_ACCOUNT_ID || "").trim();
    const cfAigToken = String(env.CF_AIG_TOKEN || "").trim();
    const useGateway = Boolean(cfAccountId && cfAigToken);

    for (const model of MODELS) {
      try {
        const url = useGateway
          ? `https://gateway.ai.cloudflare.com/v1/${cfAccountId}/default/google-ai-studio/v1beta/models/${model}:generateContent?key=${apiKey}`
          : `https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent?key=${apiKey}`;

        const headers = { "Content-Type": "application/json" };
        if (useGateway) {
          headers["cf-aig-authorization"] = `Bearer ${cfAigToken}`;
        }

        const gRes = await fetch(url, {
          method: "POST",
          headers,
          body: JSON.stringify({
            contents: [{ parts: [{ text: prompt }] }],
            generationConfig: { responseMimeType: "application/json" }
          })
        });
        if (gRes.ok) {
          const gJson = await gRes.json();
          const rawText = gJson?.candidates?.[0]?.content?.parts?.[0]?.text;
          if (rawText) {
            lastAiError = "";
            return JSON.parse(rawText);
          }
        } else {
          const errTxt = await gRes.text();
          lastAiError = `[${model}] HTTP ${gRes.status}: ${errTxt.slice(0, 120)}`;
        }
      } catch (e) {
        lastAiError = `[${model}] ${e.message}`;
      }
    }
    return null;
  };

  const fetchMetrics = async (tk) => {
    try {
      const res = await fetch(`https://query1.finance.yahoo.com/v8/finance/chart/${tk}?range=3mo&interval=1d`, {
        headers: { "User-Agent": "Mozilla/5.0" }
      });
      if (!res.ok) return null;
      const json = await res.json();
      const result = json?.chart?.result?.[0];
      const q = result?.indicators?.quote?.[0] || {};
      const rawCloses = q.close || [], rawHighs = q.high || [], rawLows = q.low || [], rawVols = q.volume || [];
      const closes = [], highs = [], lows = [], vols = [];
      for (let i = 0; i < rawCloses.length; i++) {
        if (rawCloses[i] != null && !isNaN(rawCloses[i])) {
          closes.push(Number(rawCloses[i]));
          highs.push(Number(rawHighs[i] || rawCloses[i]));
          lows.push(Number(rawLows[i] || rawCloses[i]));
          vols.push(Number(rawVols[i] || 0));
        }
      }
      if (closes.length < 50) return null;

      const px = Number((result?.meta?.regularMarketPrice || closes[closes.length - 1]).toFixed(2));
      closes[closes.length - 1] = px;

      const prevPx = closes[closes.length - 2];
      const prevLow = lows[lows.length - 2];
      const curLow = Math.min(lows[lows.length - 1], px);
      const ma5 = Number((closes.slice(-5).reduce((a, b) => a + b, 0) / 5).toFixed(2));
      const prevMa5 = Number((closes.slice(-6, -1).reduce((a, b) => a + b, 0) / 5).toFixed(2));
      const ma20 = Number((closes.slice(-20).reduce((a, b) => a + b, 0) / 20).toFixed(2));
      const ma50 = Number((closes.slice(-50).reduce((a, b) => a + b, 0) / 50).toFixed(2));

      // 計算 14 日 ATR 與 ATR 波動率百分比
      let trSum = 0;
      for (let i = closes.length - 14; i < closes.length; i++) {
        const h = Math.max(highs[i], i === closes.length - 1 ? px : highs[i]);
        const l = Math.min(lows[i], i === closes.length - 1 ? px : lows[i]);
        const pc = closes[i - 1];
        const tr = Math.max(h - l, Math.abs(h - pc), Math.abs(l - pc));
        trSum += tr;
      }
      const atr14 = Number((trSum / 14).toFixed(2));
      const atrPct = px > 0 ? Number(((atr14 / px) * 100).toFixed(2)) : 2.5;

      const avgVol20 = vols.slice(-21, -1).reduce((a, b) => a + b, 0) / 20 || 1;
      const rawCurVol = vols[vols.length - 1] || avgVol20;
      const volRatio = Number(((isIntraday ? rawCurVol * volScale : rawCurVol) / avgVol20).toFixed(2));

      let gains = 0, losses = 0;
      for (let i = closes.length - 14; i < closes.length; i++) {
        const diff = closes[i] - closes[i - 1];
        if (diff >= 0) gains += diff; else losses -= diff;
      }
      const rsi = Number((100 - 100 / (1 + (losses === 0 ? 100 : gains / losses))).toFixed(1));

      return {
        ticker: tk,
        price: px,
        prevPrice: prevPx,
        ma5,
        ma20,
        ma50,
        rsi,
        atr14,
        atrPct,
        volRatio,
        rightSideBottom: px > ma5 && px > prevPx && curLow >= prevLow * 0.995,
        structureBroken: (px < ma20 && ma5 < prevMa5 && px < prevLow) || (px < ma50 && volRatio >= 1.1)
      };
    } catch (e) {
      return null;
    }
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

    const cooldownSet = new Set();
    for (const t of (currentData.trades || [])) {
      if (t.action === "SELL" && t.date && t.ticker) {
        const diffDays = (todayMs - Date.parse(t.date + "T00:00:00Z")) / 86400000;
        if (diffDays >= 0 && diffDays <= 3) cooldownSet.add(t.ticker);
      }
    }

    const heldTickers = (currentData.positions || []).map(p => p.ticker);
    const pool = ["NVDA", "MSFT", "GOOGL", "AAPL", "TSLA", "MU", "ISRG", "AVGO", "LLY", "META", "AMZN", "AMD"];
    const tickers = Array.from(new Set([...heldTickers, ...pool]))
      .filter(t => !["SPY", "QQQ", "IWM", "DIA"].includes(t))
      .slice(0, 10);

    const [spyM, qqqM, ...rawQuotes] = await Promise.all([
      fetchMetrics("SPY"),
      fetchMetrics("QQQ"),
      ...tickers.map(tk => fetchMetrics(tk))
    ]);

    const macroBullish = Boolean(spyM && qqqM && spyM.price > spyM.ma20 && qqqM.price > qqqM.ma20);
    const macroEnv = {
      regime: macroBullish ? "多頭進攻環境(基準上限20%・ATR動態調整)" : "震盪防禦環境(基準上限10%・ATR動態調整)",
      SPY: spyM ? { price: spyM.price, ma20: spyM.ma20 } : "無數據",
      QQQ: qqqM ? { price: qqqM.price, ma20: qqqM.ma20 } : "無數據"
    };

    const quotes = [];
    for (const m of rawQuotes) {
      if (!m) continue;
      const inCooldown = cooldownSet.has(m.ticker);
      let status = "WATCH";
      if (m.structureBroken) status = "AVOID";
      else if (inCooldown) status = "WATCH";
      else if (m.price > m.ma20 && m.ma20 > m.ma50 && m.rsi >= 50 && m.rsi <= 70 && m.volRatio >= 1.0) status = "BUY";
      else if (m.rsi < 35 && m.price < m.ma20) status = m.rightSideBottom ? "BUY" : "DIP";
      else if (m.price > m.ma50 && m.rsi < 75) status = "HOLD";

      const volLabel = `${isIntraday ? "預估量比" : "量比"}${m.volRatio}x`;
      quotes.push({
        ...m,
        inCooldown,
        status,
        reason: inCooldown
          ? `賣出後3日冷卻期防洗盤(${volLabel})`
          : (m.structureBroken ? `關鍵支撐破位(${volLabel})，結構失效` : (m.rightSideBottom ? `右側站穩5MA不破前低(ATR ${m.atrPct}%)` : `${volLabel}・波動${m.atrPct}%，觀察關鍵位`))
      });
    }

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
          date: today, action: "SELL", ticker: p.ticker, shares: p.shares, price: px,
          pnl: Number(((px - p.avgCost) * p.shares).toFixed(2)),
          note: pnlPct <= -0.07 ? `硬停損觸發(${(pnlPct * 100).toFixed(1)}%)` : `移動停利觸發(回撤${(dd * 100).toFixed(1)}%)`
        });
      } else {
        keptPositions.push({ ...p, currentPrice: px, highestPrice: highest });
      }
    }

    const decisionPrompt = `你是嚴格執行「犀牛哥決策體系：大盤結構、主敘事、關鍵位行為切換」的美股量化操盤手。
日期:${today}，大盤:${JSON.stringify(macroEnv)}，現金:$${cash}，持倉:${JSON.stringify(keptPositions)}，3日冷卻期禁買:${JSON.stringify(Array.from(cooldownSet))}，候選池:${JSON.stringify(quotes)}。
鐵律：1.純美股現股嚴禁期權與ETF 2.冷卻期(inCooldown=true)嚴禁買入；買入只選符合主敘事且放量(volRatio>=1.0)站穩20MA強勢龍頭，或 rightSideBottom=true 右側止跌股，嚴禁左側接刀 3.持倉若 structureBroken=true 或邏輯證偽必須放入 sellTickers 並將 status 設為 AVOID 主動平倉 4.全程繁體中文，reason限26字內。
只輸出JSON:{"watchlist":[{"ticker":"NVDA","status":"BUY","reason":"..."}],"buyTickers":["NVDA"],"sellTickers":["MSFT"],"weeklyReview":{"weekLabel":"犀牛哥決策推演 (${today})","summary":"主敘事與條件推演總結","goodDecisions":["..."],"badDecisions":["..."],"improvements":["..."]}}`;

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

    const finalPositions = [];
    for (const p of keptPositions) {
      if (sellTargets.has(p.ticker)) {
        const px = p.currentPrice;
        cash = Number((cash + p.shares * px).toFixed(2));
        cooldownSet.add(p.ticker);
        const rsn = quotes.find(q => q.ticker === p.ticker)?.reason || "[犀牛策略] 關鍵結構失效主動平倉";
        trades.unshift({
          date: today, action: "SELL", ticker: p.ticker, shares: p.shares, price: px,
          pnl: Number(((px - p.avgCost) * p.shares).toFixed(2)), note: rsn
        });
      } else {
        finalPositions.push(p);
      }
    }

    // ATR 波動率動態倉位控制：單筆最大風險 = 總淨值 1.2%（以 2x ATR 為風險容忍度）
    const baseMaxRatio = macroBullish ? 0.20 : 0.10;
    const heldSet = new Set(finalPositions.map(p => p.ticker));
    let nav = cash + finalPositions.reduce((s, p) => s + p.shares * p.currentPrice, 0);
    for (const tk of buyTargets) {
      const qItem = quotes.find(q => q.ticker === tk);
      if (qItem && !heldSet.has(tk) && !sellTargets.has(tk) && !qItem.structureBroken && !cooldownSet.has(tk)) {
        const px = qItem.price;
        const atrDecimal = (qItem.atrPct || 2.5) / 100;
        const atrCapRatio = 0.012 / (2 * atrDecimal);
        const dynamicRatio = Math.max(0.05, Math.min(baseMaxRatio, atrCapRatio));
        const bud = Math.min(nav * dynamicRatio, cash);
        const sh = bud >= px * 2 ? Math.floor(bud / px) : 0;
        if (sh > 0) {
          const allocPct = (dynamicRatio * 100).toFixed(1);
          cash = Number((cash - sh * px).toFixed(2));
          finalPositions.push({ ticker: tk, shares: sh, avgCost: px, currentPrice: px, highestPrice: px });
          heldSet.add(tk);
          trades.unshift({
            date: today, action: "BUY", ticker: tk, shares: sh, price: px, pnl: 0,
            note: `${qItem.reason} [ATR倉位${allocPct}%]`
          });
        }
      }
    }

    nav = Number((cash + finalPositions.reduce((s, p) => s + p.shares * p.currentPrice, 0)).toFixed(2));

    const prevHist = (currentData.navHistory || []).filter(h => h.date !== today);
    let spyBasePrice = Number(currentData.spyBasePrice || 0);
    if (!spyBasePrice && spyM) {
      spyBasePrice = prevHist.length === 0 ? spyM.price : (spyM.prevPrice || spyM.price);
    }
    const spyNav = (spyM && spyBasePrice > 0)
      ? Number((100000 * (spyM.price / spyBasePrice)).toFixed(2))
      : 100000;

    const normalizedPrev = prevHist.map((h, idx) => ({
      date: h.date,
      nav: h.nav,
      spyNav: h.spyNav !== undefined ? h.spyNav : (idx === 0 ? 100000 : spyNav)
    }));
    const navHistory = [...normalizedPrev, { date: today, nav, spyNav }].slice(-90);

    const weeklyReview = aiOut?.weeklyReview || {
      weekLabel: lastAiError ? `備援模式 (${today})` : `犀牛哥決策推演 (${today})`,
      summary: lastAiError ? `AI連線狀態: ${lastAiError}` : `已完成大盤結構評估與ATR動態倉位檢核。`,
      goodDecisions: ["嚴守右側止跌確認、3日冷卻期與ATR波動率倉位控制"],
      badDecisions: ["無"],
      improvements: ["持續追蹤主敘事資金輪動與成交量變化"]
    };

    const finalPayload = {
      lastUpdated: `${today} (${isIntraday ? "盤中加權同步" : "雲端KV同步"})`,
      macroBullish,
      macroText: macroBullish
        ? `🟢 大盤多頭進攻環境（SPY/QQQ站穩20MA・ATR動態上限20%）`
        : `🟡 大盤震盪防禦環境（SPY/QQQ承壓・ATR動態上限10%）`,
      spyBasePrice: spyBasePrice || (spyM ? spyM.price : 0),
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
      status: 500, headers: { "Content-Type": "application/json" }
    });
  }
}

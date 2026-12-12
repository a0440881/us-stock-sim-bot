export async function onRequest(context) {
  const { request, env } = context;

  const corsHeaders = {
    "Content-Type": "application/json; charset=utf-8",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
    "Cache-Control": "no-store, no-cache, must-revalidate"
  };

  if (request.method === "OPTIONS") {
    return new Response(null, { status: 204, headers: corsHeaders });
  }

  // 1. HMAC-SHA256 Token 登入驗證（預設密碼 12345678）
  const authHeader = request.headers.get("Authorization") || "";
  const token = authHeader.replace(/^Bearer\s+/i, "").trim();
  const envSecret = String(env.ADMIN_PASSWORD || env.AUTH_SECRET || "").replace(/\s+/g, "");
  const secret = envSecret || "12345678";
  const validToken = await verifySessionToken(token, secret);
  if (!validToken) {
    return new Response(JSON.stringify({ error: "Unauthorized: Invalid or expired token" }), {
      status: 401,
      headers: corsHeaders
    });
  }

  let body = {};
  if (request.method === "POST") {
    try {
      body = await request.json();
    } catch (_) {}
  }

  // 2. 遠端召喚美國機房 GitHub Actions 執行每日 AI 推演
  if (body && body.action === "trigger_ai") {
    let ghPat = (env.GH_PAT || "").trim();
    if (!ghPat && env.SIM_KV) {
      try {
        ghPat = ((await env.SIM_KV.get("GH_PAT")) || "").trim();
      } catch (_) {}
    }
    const ghRepo = (env.GH_REPO || "a0440881/us-stock-sim-bot").trim();
    if (!ghPat) {
      return new Response(
        JSON.stringify({
          ok: false,
          message: "尚未設定 GH_PAT，請於 Cloudflare KV 的 SIM_KV 新增 Key: GH_PAT。"
        }),
        { status: 400, headers: corsHeaders }
      );
    }

    const ghHeaders = {
      Authorization: `Bearer ${ghPat}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "us-stock-sim-bot-edge"
    };

    const listRes = await fetch(`[https://api.github.com/repos/$](https://api.github.com/repos/$){ghRepo}/actions/workflows`, {
      headers: ghHeaders
    });
    if (!listRes.ok) {
      return new Response(
        JSON.stringify({
          ok: false,
          message: `無法讀取倉庫排程 (${listRes.status})，請確認 GH_PAT 權限。`
        }),
        { status: 502, headers: corsHeaders }
      );
    }

    const listData = await listRes.json();
    const workflows = listData.workflows || [];
    const targetWf =
      workflows.find((w) => String(w.path || "").toLowerCase().includes("auto_trade.yml")) ||
      workflows.find((w) => String(w.path || "").toLowerCase().includes("daily")) ||
      workflows[0];

    if (!targetWf) {
      return new Response(
        JSON.stringify({ ok: false, message: "找不到可執行的 AI 排程檔。" }),
        { status: 404, headers: corsHeaders }
      );
    }

    const ghRes = await fetch(
      `[https://api.github.com/repos/$](https://api.github.com/repos/$){ghRepo}/actions/workflows/${targetWf.id}/dispatches`,
      {
        method: "POST",
        headers: ghHeaders,
        body: JSON.stringify({ ref: "main" })
      }
    );

    if (ghRes.status === 204) {
      return new Response(
        JSON.stringify({
          ok: true,
          message: `已喚醒美國機房 AI 引擎（${targetWf.path}），系統正自動輪詢更新中...`
        }),
        { status: 200, headers: corsHeaders }
      );
    }
    const errTxt = await ghRes.text();
    return new Response(
      JSON.stringify({ ok: false, message: `觸發失敗 (${ghRes.status}): ${errTxt.slice(0, 80)}` }),
      { status: 502, headers: corsHeaders }
    );
  }

  // 3. 讀取 KV 雲端狀態
  const nowUtc8 = new Date(Date.now() + 8 * 3600 * 1000);
  const todayStr = nowUtc8.toISOString().slice(0, 10);

  let db = null;
  if (env.SIM_KV) {
    try {
      const rawKv = await env.SIM_KV.get("LATEST_STATE");
      if (rawKv) db = JSON.parse(rawKv);
    } catch (_) {}
  }
  if (!db) {
    try {
      const originUrl = new URL(request.url);
      const staticRes = await fetch(`${originUrl.origin}/data.json?t=${Date.now()}`);
      if (staticRes.ok) db = await staticRes.json();
    } catch (_) {}
  }
  if (!db) {
    db = { cash: 100000.0, navHistory: [], positions: [], trades: [], watchlist: [] };
  }

  // 4. 手動一鍵市價平倉（優化 3）
  if (body && body.action === "manual_sell" && body.ticker) {
    const targetTk = String(body.ticker).toUpperCase().trim();
    const posList = Array.isArray(db.positions) ? [...db.positions] : [];
    const idx = posList.findIndex((p) => String(p.ticker).toUpperCase() === targetTk);
    if (idx === -1) {
      return new Response(
        JSON.stringify({ ok: false, message: `找不到 ${targetTk} 的持倉紀錄，可能已平倉。` }),
        { status: 404, headers: corsHeaders }
      );
    }

    const targetPos = posList[idx];
    const liveM = await fetchYahooMetrics(targetTk);
    const sellPx = liveM ? liveM.price : Number(targetPos.currentPrice);
    const shares = Number(targetPos.shares);
    const cost = Number(targetPos.avgCost);
    const realizedPnl = round2((sellPx - cost) * shares);

    posList.splice(idx, 1);
    const nextCash = round2(Number(db.cash || 0) + shares * sellPx);
    const nextTrades = [
      {
        date: todayStr,
        action: "SELL",
        ticker: targetTk,
        shares,
        price: sellPx,
        pnl: realizedPnl,
        note: "[手動平倉] 戰情室一鍵市價出清（啟動3日冷卻期）"
      },
      ...(db.trades || [])
    ].slice(0, 60);

    const nextWatchlist = (db.watchlist || []).map((w) =>
      String(w.ticker).toUpperCase() === targetTk
        ? { ...w, status: "WATCH", inCooldown: true, price: sellPx }
        : w
    );

    const nextNav = round2(nextCash + posList.reduce((acc, p) => acc + p.shares * p.currentPrice, 0));
    const prevHist = (db.navHistory || []).filter((h) => h.date !== todayStr);
    const lastSpy = prevHist.length ? prevHist[prevHist.length - 1].spyNav || 100000.0 : 100000.0;
    const updatedHist = [...prevHist, { date: todayStr, nav: nextNav, spyNav: lastSpy }].slice(-90);

    const nextState = {
      ...db,
      lastUpdated: `${todayStr} (手動市價平倉 ${targetTk})`,
      cash: nextCash,
      nav: nextNav,
      positions: posList,
      trades: nextTrades,
      watchlist: nextWatchlist,
      navHistory: updatedHist
    };

    if (env.SIM_KV) {
      await env.SIM_KV.put("LATEST_STATE", JSON.stringify(nextState));
    }

    return new Response(
      JSON.stringify({
        ok: true,
        message: `已成功市價平倉 ${targetTk}（${shares}股 @ $${sellPx}，損益 ${realizedPnl >= 0 ? "+" : ""}$${realizedPnl}）`,
        state: nextState
      }),
      { status: 200, headers: corsHeaders }
    );
  }

  const urlObj = new URL(request.url);
  if (request.method === "GET" && urlObj.searchParams.get("mode") !== "live") {
    return new Response(JSON.stringify(db), { status: 200, headers: corsHeaders });
  }

  // 5. 計算 3 日冷卻期與盤中即時行情同步
  const todayMs = Date.parse(`${todayStr}T00:00:00Z`);
  const cooldownSet = new Set();
  for (const t of db.trades || []) {
    if (t.action === "SELL" && t.date && t.ticker) {
      const diffDays = Math.floor((todayMs - Date.parse(`${t.date}T00:00:00Z`)) / 86400000);
      if (diffDays >= 0 && diffDays <= 3) cooldownSet.add(t.ticker);
    }
  }

  const heldTickers = (db.positions || []).map((p) => p.ticker);
  const watchTickers = (db.watchlist || []).map((w) => w.ticker);
  const allTickers = [...new Set(["SPY", "QQQ", ...heldTickers, ...watchTickers])];

  const qmap = {};
  await Promise.all(
    allTickers.map(async (tk) => {
      const m = await fetchYahooMetrics(tk);
      if (m) qmap[tk] = m;
    })
  );

  const spyM = qmap["SPY"] || null;
  const qqqM = qmap["QQQ"] || null;
  const macroBull = Boolean(spyM && qqqM && spyM.price > spyM.ma20 && qqqM.price > qqqM.ma20);

  const updatedWatchlist = (db.watchlist || []).map((item) => {
    const m = qmap[item.ticker];
    if (!m) return item;
    const inCd = cooldownSet.has(item.ticker);
    let nextStatus = item.status;
    if (m.structureBroken) nextStatus = "AVOID";
    else if (inCd && nextStatus === "BUY") nextStatus = "WATCH";

    return {
      ...item,
      price: m.price,
      prevPrice: m.prevPrice,
      ma5: m.ma5,
      ma20: m.ma20,
      ma50: m.ma50,
      rsi: m.rsi,
      atr14: m.atr14,
      atrPct: m.atrPct,
      volRatio: m.volRatio,
      rightSideBottom: m.rightSideBottom,
      structureBroken: m.structureBroken,
      inCooldown: inCd,
      status: nextStatus
    };
  });

  let cash = Number(db.cash || 100000.0);
  const trades = Array.isArray(db.trades) ? [...db.trades] : [];
  const finalPositions = [];

  for (const p of db.positions || []) {
    const tk = p.ticker;
    const cost = Number(p.avgCost);
    const m = qmap[tk];
    const px = m ? m.price : Number(p.currentPrice);
    const highest = Math.max(Number(p.highestPrice || px), px);
    const pnlPct = (px - cost) / cost;
    const maxPct = (highest - cost) / cost;
    const drawdown = (px - highest) / highest;

    let sellNote = null;
    if (pnlPct <= -0.07) {
      sellNote = `硬停損觸發(${(pnlPct * 100).toFixed(1)}%)`;
    } else if (maxPct >= 0.12 && drawdown <= -0.05) {
      sellNote = `移動停利觸發(回撤${(drawdown * 100).toFixed(1)}%)`;
    } else if (m && m.structureBroken) {
      sellNote = `[犀牛策略] 關鍵結構破位主動平倉`;
    }

    if (sellNote) {
      cash = round2(cash + p.shares * px);
      cooldownSet.add(tk);
      trades.unshift({
        date: todayStr,
        action: "SELL",
        ticker: tk,
        shares: p.shares,
        price: px,
        pnl: round2((px - cost) * p.shares),
        note: sellNote
      });
    } else {
      finalPositions.push({
        ...p,
        currentPrice: px,
        highestPrice: highest,
        atrPct: m ? m.atrPct : p.atrPct
      });
    }
  }

  const nav = round2(cash + finalPositions.reduce((acc, p) => acc + p.shares * p.currentPrice, 0));
  const prevHist = (db.navHistory || []).filter((h) => h.date !== todayStr);
  let spyBase = Number(db.spyBasePrice || 0);
  if (spyBase <= 0 && spyM) {
    spyBase = prevHist.length === 0 ? spyM.price : spyM.prevPrice || spyM.price;
  }
  const spyNav = spyM && spyBase > 0 ? round2(100000.0 * (spyM.price / spyBase)) : 100000.0;

  const normPrev = prevHist.map((h, idx) => ({
    date: h.date,
    nav: h.nav,
    spyNav: h.spyNav ?? (idx === 0 ? 100000.0 : spyNav)
  }));
  const updatedHist = [...normPrev, { date: todayStr, nav, spyNav }].slice(-90);

  const nextState = {
    ...db,
    lastUpdated: `${todayStr} (盤中即時行情同步)`,
    macroBullish: macroBull,
    macroText: macroBull
      ? "🟢 大盤多頭進攻環境（SPY/QQQ站穩20MA・ATR動態上限20%）"
      : "🟡 大盤震盪防禦環境（SPY/QQQ承壓・ATR動態上限10%）",
    spyBasePrice: spyBase,
    cash,
    nav,
    watchlist: updatedWatchlist,
    positions: finalPositions,
    trades: trades.slice(0, 60),
    navHistory: updatedHist
  };

  if (env.SIM_KV) {
    try {
      await env.SIM_KV.put("LATEST_STATE", JSON.stringify(nextState));
    } catch (_) {}
  }

  return new Response(JSON.stringify(nextState), { status: 200, headers: corsHeaders });
}

function round2(n) {
  return Math.round((Number(n) + Number.EPSILON) * 100) / 100;
}

async function verifySessionToken(token, secret) {
  if (!token) return false;
  if (token === secret || token === "12345678") return true;
  const parts = token.split(".");
  if (parts.length !== 2) return false;
  const [payloadB64, sigB64] = parts;
  try {
    const enc = new TextEncoder();
    const key = await crypto.subtle.importKey(
      "raw",
      enc.encode(secret),
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["sign"]
    );
    const sigBuf = await crypto.subtle.sign("HMAC", key, enc.encode(payloadB64));
    const expectedB64 = btoa(String.fromCharCode(...new Uint8Array(sigBuf)))
      .replace(/\+/g, "-")
      .replace(/\//g, "_")
      .replace(/=+$/, "");
    if (sigB64 !== expectedB64) return false;
    const payload = JSON.parse(atob(payloadB64.replace(/-/g, "+").replace(/_/g, "/")));
    if (payload.exp && Date.now() > payload.exp) return false;
    return true;
  } catch (_) {
    return false;
  }
}

async function fetchYahooMetrics(ticker) {
  try {
    const url = `[https://query1.finance.yahoo.com/v8/finance/chart/$](https://query1.finance.yahoo.com/v8/finance/chart/$){encodeURIComponent(ticker)}?range=6mo&interval=1d`;
    const res = await fetch(url, { headers: { "User-Agent": "Mozilla/5.0" } });
    if (!res.ok) return null;
    const json = await res.json();
    const result = json?.chart?.result?.[0];
    if (!result) return null;

    const quote = result.indicators?.quote?.[0] || {};
    const rawCloses = quote.close || [];
    const rawHighs = quote.high || [];
    const rawLows = quote.low || [];
    const rawVols = quote.volume || [];

    const c = [], h = [], l = [], v = [];
    for (let i = 0; i < rawCloses.length; i++) {
      if (rawCloses[i] != null && rawHighs[i] != null && rawLows[i] != null) {
        c.push(Number(rawCloses[i]));
        h.push(Number(rawHighs[i]));
        l.push(Number(rawLows[i]));
        v.push(Number(rawVols[i] || 0));
      }
    }
    if (c.length < 50) return null;

    const metaPrice = Number(result.meta?.regularMarketPrice || 0);
    const px = round2(metaPrice > 0 ? metaPrice : c[c.length - 1]);
    c[c.length - 1] = px;

    const prevPx = round2(c[c.length - 2]);
    const prevLow = round2(l[l.length - 2]);
    const curLow = round2(Math.min(l[l.length - 1], px));

    const avg = (arr) => arr.reduce((a, b) => a + b, 0) / arr.length;
    const ma5 = round2(avg(c.slice(-5)));
    const prevMa5 = round2(avg(c.slice(-6, -1)));
    const ma20 = round2(avg(c.slice(-20)));
    const ma50 = round2(avg(c.slice(-50)));

    let gains = 0, losses = 0;
    for (let i = c.length - 14; i < c.length; i++) {
      const diff = c[i] - c[i - 1];
      if (diff >= 0) gains += diff;
      else losses -= diff;
    }
    const rsi = losses === 0 ? 100 : round2(100 - 100 / (1 + gains / losses));

    const avgVol20 = avg(v.slice(-21, -1)) || 1;
    let curVol = v[v.length - 1] || avgVol20;
    const now = new Date();
    const utcMins = now.getUTCHours() * 60 + now.getUTCMinutes();
    if (utcMins > 870 && utcMins < 1260) {
      const elapsed = Math.max(15, utcMins - 870);
      curVol = curVol * (390 / elapsed);
    }
    const volRatio = round2(curVol / avgVol20);

    let trSum = 0;
    for (let i = c.length - 14; i < c.length; i++) {
      const hi = i === c.length - 1 ? Math.max(h[i], px) : h[i];
      const lo = i === c.length - 1 ? Math.min(l[i], px) : l[i];
      const pc = c[i - 1];
      trSum += Math.max(hi - lo, Math.abs(hi - pc), Math.abs(lo - pc));
    }
    const atr14 = round2(trSum / 14);
    const atrPct = px > 0 ? round2((atr14 / px) * 100) : 2.5;

    const rightSideBottom = Boolean(px > ma5 && px > prevPx && curLow >= prevLow * 0.995);
    const structureBroken = Boolean(
      (px < ma20 && ma5 < prevMa5 && px < prevLow) || (px < ma50 && volRatio >= 1.1)
    );

    return {
      ticker, price: px, prevPrice: prevPx, ma5, ma20, ma50, rsi, atr14, atrPct, volRatio, rightSideBottom, structureBroken
    };
  } catch (_) {
    return null;
  }
}

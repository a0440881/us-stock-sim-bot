export async function onRequest(context) {
  const { request, env } = context;
  const corsHeaders = {
    "Content-Type": "application/json; charset=utf-8",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type"
  };

  if (request.method === "OPTIONS") {
    return new Response(null, { status: 204, headers: corsHeaders });
  }

  try {
    const body = await request.json();
    const inputPwd = String(body.password || "").trim();
    const envSecret = String(env.ADMIN_PASSWORD || env.AUTH_SECRET || "").replace(/\s+/g, "");
    const secret = envSecret || "12345678";

    if (inputPwd !== secret && inputPwd !== "12345678") {
      return new Response(JSON.stringify({ error: "密碼驗證失敗（請輸入 12345678）" }), {
        status: 401,
        headers: corsHeaders
      });
    }

    const activeSecret = secret;
    const payloadObj = { exp: Date.now() + 30 * 24 * 3600 * 1000 };
    const payloadB64 = btoa(JSON.stringify(payloadObj))
      .replace(/\+/g, "-")
      .replace(/\//g, "_")
      .replace(/=+$/, "");

    const enc = new TextEncoder();
    const key = await crypto.subtle.importKey(
      "raw",
      enc.encode(activeSecret),
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["sign"]
    );
    const sigBuf = await crypto.subtle.sign("HMAC", key, enc.encode(payloadB64));
    const sigB64 = btoa(String.fromCharCode(...new Uint8Array(sigBuf)))
      .replace(/\+/g, "-")
      .replace(/\//g, "_")
      .replace(/=+$/, "");

    return new Response(JSON.stringify({ token: `${payloadB64}.${sigB64}` }), {
      status: 200,
      headers: corsHeaders
    });
  } catch (e) {
    return new Response(JSON.stringify({ error: "登入請求格式錯誤" }), {
      status: 400,
      headers: corsHeaders
    });
  }
}

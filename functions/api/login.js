// reload env
async function signToken(payload, secret) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const sigBuf = await crypto.subtle.sign("HMAC", key, enc.encode(payload));
  const hex = Array.from(new Uint8Array(sigBuf)).map(b => b.toString(16).padStart(2, "0")).join("");
  return `${payload}.${hex}`;
}

export async function onRequestPost(context) {
  const { request, env } = context;
  try {
    const { username, password } = await request.json();
    const validUser = String(env.ADMIN_USER || "admin").trim();
    const validPass = String(env.ADMIN_PASS || "888888").trim();

    if (String(username).trim() === validUser && String(password) === validPass) {
      const exp = Date.now() + 7 * 24 * 3600 * 1000; // 憑證效期 7 天
      const token = await signToken(`${validUser}:${exp}`, validPass);
      return new Response(JSON.stringify({ ok: true, token }), {
        headers: { "Content-Type": "application/json" }
      });
    }
    return new Response(JSON.stringify({ ok: false, message: "帳號或密碼錯誤" }), {
      status: 401,
      headers: { "Content-Type": "application/json" }
    });
  } catch (e) {
    return new Response(JSON.stringify({ ok: false, message: "驗證異常: " + e.message }), {
      status: 400,
      headers: { "Content-Type": "application/json" }
    });
  }
}

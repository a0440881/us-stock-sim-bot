export async function onRequestPost(context) {
  const { request, env } = context;
  try {
    const { username, password } = await request.json();
    // 支援 Cloudflare 環境變數 MEMBER_ACCOUNTS，格式如: admin:888888,vip1:123456
    const raw = env.MEMBER_ACCOUNTS || "admin:a3636266";
    const pairs = raw.split(",").map(s => s.trim().split(":"));
    const matched = pairs.some(([u, p]) => u === String(username).trim() && p === String(password).trim());

    if (!matched) {
      return new Response(JSON.stringify({ ok: false, error: "帳號或密碼錯誤" }), {
        status: 401,
        headers: { "Content-Type": "application/json" }
      });
    }

    const token = btoa(`${username}:${Date.now()}:${env.GEMINI_API_KEY ? "verified" : "local"}`);
    return new Response(JSON.stringify({ ok: true, user: username, token }), {
      headers: { "Content-Type": "application/json" }
    });
  } catch (e) {
    return new Response(JSON.stringify({ ok: false, error: "登入請求格式錯誤" }), {
      status: 400,
      headers: { "Content-Type": "application/json" }
    });
  }
}

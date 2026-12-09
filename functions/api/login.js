export async function onRequestPost(context) {
  const { request, env } = context;
  try {
    const { username, password } = await request.json();
    const validUser = String(env.ADMIN_USER || "admin").trim();
    const validPass = String(env.ADMIN_PASS || "888888").trim();

    if (String(username).trim() === validUser && String(password) === validPass) {
      const token = "AUTH_" + Date.now() + "_" + Math.random().toString(36).slice(2);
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

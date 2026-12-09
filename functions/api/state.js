export async function onRequestGet(context) {
  const { env } = context;
  if (!env.SIM_KV) {
    return new Response(JSON.stringify({ error: "尚未綁定 SIM_KV" }), {
      status: 500,
      headers: { "Content-Type": "application/json" }
    });
  }
  const raw = await env.SIM_KV.get("LATEST_STATE");
  return new Response(raw || "{}", {
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store" }
  });
}

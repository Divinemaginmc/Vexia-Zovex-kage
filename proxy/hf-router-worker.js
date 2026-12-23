/*
 * Zovex HF Router proxy — Cloudflare Worker (single file, no dependencies)
 *
 * Why: the Zovex app calls the HF Router through this proxy, so the
 * Hugging Face token never ships inside the APK / web build. The token
 * lives only in this Worker's secret store.
 *
 * Deploy (either way):
 *   Dashboard: Workers & Pages -> Create Worker -> paste this file -> Deploy.
 *   CLI:       npm i -g wrangler && wrangler deploy
 * Then set the secret (once):
 *   wrangler secret put HF_TOKEN        # paste your HF token; it stays server-side
 *   (Dashboard: Worker -> Settings -> Variables -> Add secret HF_TOKEN)
 *
 * Use: paste the deployed URL (https://<name>.<subdomain>.workers.dev)
 * into Zovex -> Settings -> HF Router -> Proxy URL. Done — the app is
 * preconfigured with zero token on-device.
 *
 * Note: the proxy URL itself acts as a capability — anyone who learns it
 * can spend your HF quota (but never sees the token). Keep it unlisted;
 * if it leaks, rename/redeploy the Worker or rotate the HF token.
 * A free Cloudflare account is plenty for this.
 */
export default {
  async fetch(request, env) {
    // Allow CORS from Capacitor / GitHub Pages
    if (request.method === "OPTIONS") {
      return new Response(null, {
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "POST, OPTIONS",
          "Access-Control-Allow-Headers": "Content-Type",
        },
      });
    }

    if (request.method !== "POST") {
      return new Response("Method not allowed", { status: 405 });
    }

    const body = await request.text();
    const res = await fetch("https://router.huggingface.co/v1/chat/completions", {
      method: "POST",
      headers: {
        "Authorization": `Bearer ${env.HF_TOKEN}`,
        "Content-Type": "application/json",
      },
      body,
    });

    const data = await res.text();
    return new Response(data, {
      status: res.status,
      headers: {
        "Content-Type": "application/json",
        "Access-Control-Allow-Origin": "*",
      },
    });
  },
};

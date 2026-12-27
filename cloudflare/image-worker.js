/**
 * Cloudflare Worker: signed image proxy for Euthopiar.
 *
 * Render never serves images. The API signs image URLs with HMAC-SHA256:
 *   https://<worker>/img?url=<encoded image url>&exp=<unix seconds>&sig=<hex>
 * where sig = hex(HMAC_SHA256(secret, `${url}|${exp}`)).
 *
 * Environment variables (Worker secrets/vars):
 *   IMAGE_SIGNING_SECRET  same value as on the Euthopiar server
 *   ALLOWED_HOSTS         optional comma-separated host allowlist
 */

const encoder = new TextEncoder();

function toHex(buffer) {
  return [...new Uint8Array(buffer)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function timingSafeEqual(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

async function verify(url, exp, sig, secret) {
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const mac = await crypto.subtle.sign("HMAC", key, encoder.encode(`${url}|${exp}`));
  return timingSafeEqual(toHex(mac), (sig || "").toLowerCase());
}

export default {
  async fetch(request, env) {
    const reqUrl = new URL(request.url);
    if (reqUrl.pathname !== "/img") {
      return new Response("Not found", { status: 404 });
    }
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method not allowed", { status: 405 });
    }
    const target = reqUrl.searchParams.get("url");
    const exp = Number(reqUrl.searchParams.get("exp") || "0");
    const sig = reqUrl.searchParams.get("sig") || "";
    if (!target || !exp || !sig) {
      return new Response("Missing url, exp or sig", { status: 400 });
    }
    if (exp * 1000 < Date.now()) {
      return new Response("Expired signature", { status: 403 });
    }
    let parsed;
    try {
      parsed = new URL(target);
    } catch {
      return new Response("Invalid url", { status: 400 });
    }
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
      return new Response("Invalid url scheme", { status: 400 });
    }
    const allow = (env.ALLOWED_HOSTS || "")
      .split(",")
      .map((h) => h.trim().toLowerCase())
      .filter(Boolean);
    if (allow.length && !allow.includes(parsed.hostname.toLowerCase())) {
      return new Response("Host not allowed", { status: 403 });
    }
    if (!env.IMAGE_SIGNING_SECRET || !(await verify(target, String(exp), sig, env.IMAGE_SIGNING_SECRET))) {
      return new Response("Invalid signature", { status: 403 });
    }

    const upstream = await fetch(target, {
      method: request.method,
      headers: { Accept: "image/avif,image/webp,image/*,*/*;q=0.8" },
      cf: { cacheEverything: true, cacheTtl: 86400 },
    });
    if (!upstream.ok) {
      return new Response("Upstream error", { status: 502 });
    }
    const headers = new Headers();
    headers.set("Content-Type", upstream.headers.get("Content-Type") || "application/octet-stream");
    headers.set("Cache-Control", "public, max-age=86400, immutable");
    headers.set("Access-Control-Allow-Origin", "*");
    headers.set("X-Content-Type-Options", "nosniff");
    return new Response(upstream.body, { status: 200, headers });
  },
};

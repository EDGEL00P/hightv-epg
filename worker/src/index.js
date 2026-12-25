// HighTV EPG edge cache: serves the latest release assets of
// EDGEL00P/hightv-epg from Cloudflare's edge with Cache API caching.
//
// Routes:
//   GET /guide.xml.gz   XMLTV guide (gzip)
//   GET /covered.json   ids with real guide data
//   GET /stats.json     coverage stats
//   GET /health         JSON status
//
// The heavy generation runs in GitHub Actions (this Worker only proxies and
// caches the release assets), so it stays well inside the free Workers plan.

const REPO = "EDGEL00P/hightv-epg";
const TAG = "epg-latest";
const RELEASE_BASE = `https://github.com/${REPO}/releases/download/${TAG}`;
const ASSETS = {
  "/guide.xml.gz": { name: "guide.xml.gz", type: "application/gzip" },
  "/covered.json": { name: "covered.json", type: "application/json" },
  "/stats.json": { name: "stats.json", type: "application/json" },
};
const CACHE_SECONDS = 3600;

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
    },
  });
}

async function serveAsset(request, asset, ctx) {
  const cache = caches.default;
  const cacheKey = new Request(`https://hightv-epg.assets/${asset.name}`, { method: "GET" });
  let response = await cache.match(cacheKey);
  if (response) {
    return response;
  }
  const upstream = await fetch(`${RELEASE_BASE}/${asset.name}`, {
    redirect: "follow",
    headers: { "user-agent": "HighTV-EPG-Worker/1.0" },
  });
  if (!upstream.ok) {
    return json({ error: "asset unavailable", asset: asset.name, status: upstream.status }, 502);
  }
  const headers = new Headers();
  headers.set("content-type", asset.type);
  headers.set("cache-control", `public, max-age=${CACHE_SECONDS}, stale-while-revalidate=86400`);
  headers.set("access-control-allow-origin", "*");
  headers.set("x-source", "github-release");
  response = new Response(upstream.body, { status: 200, headers });
  ctx.waitUntil(cache.put(cacheKey, response.clone()));
  return response;
}

export default {
  async fetch(request, env, ctx) {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return json({ error: "method not allowed" }, 405);
    }
    const url = new URL(request.url);
    const path = url.pathname === "/" ? "/health" : url.pathname;
    if (path === "/health") {
      return json({
        ok: true,
        service: "hightv-epg",
        release: `https://github.com/${REPO}/releases/tag/${TAG}`,
        assets: Object.keys(ASSETS),
      });
    }
    const asset = ASSETS[path];
    if (!asset) {
      return json({ error: "not found", routes: ["/guide.xml.gz", "/covered.json", "/stats.json", "/health"] }, 404);
    }
    if (request.method === "HEAD") {
      return new Response(null, {
        status: 200,
        headers: { "content-type": asset.type, "cache-control": `public, max-age=${CACHE_SECONDS}` },
      });
    }
    return serveAsset(request, asset, ctx);
  },
};
/**
 * Argos Cloudflare Worker Public Wishlist Edge Host.
 *
 * Serves sanitized, opt-in wishlist snapshots pushed by Argos directly from
 * Cloudflare Workers KV. Zero requests ever reach the homelab cluster.
 */

const TOKEN_RE = /^[A-Za-z0-9_-]{12,64}$/;

const SECURITY_HEADERS = {
  "X-Frame-Options": "DENY",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
  "Cache-Control": "no-store",
  "Content-Security-Policy":
    "default-src 'none'; style-src 'unsafe-inline'; img-src https: data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
};

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function safeUrl(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  try {
    const u = new URL(s);
    if (u.protocol === "https:" || u.protocol === "http:") return u.toString();
  } catch {
    return "";
  }
  return "";
}

function fmtUsd(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  return "$" + Number(val).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

async function sha256Hex(str) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(str));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export async function timingSafeEqualStrings(a, b) {
  if (!a || !b) return false;
  const enc = new TextEncoder();
  const [da, db] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(a)),
    crypto.subtle.digest("SHA-256", enc.encode(b)),
  ]);
  const ba = new Uint8Array(da);
  const bb = new Uint8Array(db);
  let diff = a.length ^ b.length;
  for (let i = 0; i < ba.length; i++) diff |= ba[i] ^ bb[i];
  return diff === 0;
}

function parseClaimCookie(request) {
  const rawCookie = request.headers.get("cookie") || "";
  for (const part of rawCookie.split(";")) {
    const idx = part.indexOf("=");
    if (idx <= 0) continue;
    const k = part.slice(0, idx).trim();
    const v = part.slice(idx + 1).trim();
    if (k === "argos_wl_claims") {
      try {
        const parsed = JSON.parse(decodeURIComponent(v));
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
      } catch {
        return {};
      }
    }
  }
  return {};
}

function buildClaimCookieHeader(claimsMap) {
  const val = encodeURIComponent(JSON.stringify(claimsMap));
  return `argos_wl_claims=${val}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=7776000`;
}

function renderHtml(title, bodyHtml, status = 200) {
  const html = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>${escapeHtml(title)} — Argos Wishlist</title>
  <style>
    :root { color-scheme: dark; }
    * { box-sizing: border-box; }
    body {
      margin: 0; padding: 1.5rem 1rem 3rem; background: #0d1117; color: #e6edf3;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    }
    .wrap { max-width: 980px; margin: 0 auto; }
    .hdr { margin-bottom: 1.5rem; padding-bottom: 1rem; border-bottom: 1px solid #30363d; }
    .brand { font-size: .8rem; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: #58a6ff; }
    h1 { margin: .35rem 0 .35rem; font-size: 1.55rem; }
    .sub { color: #8b949e; font-size: .92rem; margin: 0; }
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 1rem; }
    .card {
      display: flex; flex-direction: column; justify-content: space-between;
      background: #161b22; border: 1px solid #30363d; border-radius: 12px; padding: 1rem; gap: .75rem;
    }
    .top { display: flex; gap: .8rem; align-items: flex-start; }
    .thumb {
      width: 68px; height: 68px; object-fit: cover; border-radius: 8px;
      background: #0d1117; border: 1px solid #30363d; flex: 0 0 auto;
    }
    .title { font-size: 1.02rem; font-weight: 600; margin: 0 0 .35rem; line-height: 1.3; }
    .badges { display: flex; flex-wrap: wrap; gap: .35rem; }
    .badge {
      display: inline-block; font-size: .75rem; padding: .15rem .45rem; border-radius: 999px;
      background: #21262d; border: 1px solid #30363d; color: #c9d1d9;
    }
    .badge-claimed { background: rgba(46,160,67,.16); border-color: rgba(46,160,67,.45); color: #7ee787; }
    .notes { font-size: .88rem; color: #c9d1d9; margin: 0; line-height: 1.45; }
    .price-row { display: flex; justify-content: space-between; align-items: baseline; font-size: .92rem; color: #8b949e; }
    .price-row strong { color: #f0f6fc; font-size: 1.05rem; }
    .actions { display: flex; gap: .5rem; align-items: center; justify-content: space-between; flex-wrap: wrap; padding-top: .5rem; border-top: 1px solid #21262d; }
    .btn {
      display: inline-block; text-decoration: none; cursor: pointer; font-size: .84rem; font-weight: 600;
      padding: .45rem .75rem; border-radius: 8px; border: 1px solid #30363d; background: #21262d; color: #f0f6fc;
    }
    .btn:hover { background: #30363d; }
    .btn-claim { background: #238636; border-color: #2ea043; color: #fff; }
    .btn-claim:hover { background: #2ea043; }
    .alt-retailers { margin-top: .55rem; font-size: .82rem; color: #8b949e; }
    .alt-retailers summary { cursor: pointer; color: #58a6ff; font-weight: 600; list-style-position: inside; }
    .alt-retailers summary:hover { text-decoration: underline; }
    .alt-list { list-style: none; padding: .45rem 0 0; margin: 0; display: flex; flex-direction: column; gap: .35rem; }
    .alt-list a {
      display: flex; justify-content: space-between; align-items: center; gap: .5rem;
      padding: .35rem .55rem; border-radius: 6px; border: 1px solid #30363d;
      background: #0d1117; color: #c9d1d9; text-decoration: none;
    }
    .alt-list a:hover { border-color: #58a6ff; color: #f0f6fc; }
    .empty { background: #161b22; border: 1px solid #30363d; border-radius: 12px; padding: 1.5rem; color: #8b949e; }
  </style>
</head>
<body>
  <main class="wrap">${bodyHtml}</main>
</body>
</html>`;
  return new Response(html, {
    status,
    headers: { "Content-Type": "text/html; charset=utf-8", ...SECURITY_HEADERS },
  });
}

async function authorizeBearer(request, env) {
  const auth = request.headers.get("authorization") || "";
  const bearer = auth.toLowerCase().startsWith("bearer ") ? auth.slice(7).trim() : "";
  return timingSafeEqualStrings(bearer, String(env.WISHLIST_PUSH_SECRET || "").trim());
}

export async function handleRequest(request, env) {
  const url = new URL(request.url);
  const path = url.pathname;

  if (path === "/health" && request.method === "GET") {
    return new Response(JSON.stringify({ status: "ok", worker: "argos-wishlists" }), {
      status: 200,
      headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
    });
  }

  // eBay Marketplace Account Deletion / Closure notification verification & webhook
  if (path === "/ebay/account-deletion") {
    if (request.method === "GET") {
      const challengeCode = String(url.searchParams.get("challenge_code") || "").trim();
      const verificationToken = String(env.EBAY_MADN_VERIFICATION_TOKEN || "").trim();
      if (!challengeCode || !verificationToken) {
        return new Response(JSON.stringify({ error: "Missing challenge_code or verification token" }), {
          status: 400,
          headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
        });
      }
      const endpoint = String(env.EBAY_MADN_ENDPOINT || `${url.origin}${path}`).trim();
      const challengeResponse = await sha256Hex(`${challengeCode}${verificationToken}${endpoint}`);
      return new Response(JSON.stringify({ challengeResponse }), {
        status: 200,
        headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
      });
    }
    if (request.method === "POST") {
      return new Response(JSON.stringify({ status: "acknowledged" }), {
        status: 200,
        headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
      });
    }
  }

  // Authenticated snapshot management routes called only by Argos backend
  if (path.startsWith("/api/snapshot/")) {
    if (!(await authorizeBearer(request, env))) {
      return new Response(JSON.stringify({ error: "Unauthorized" }), {
        status: 401,
        headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
      });
    }
    const token = path.slice("/api/snapshot/".length).trim();
    if (!TOKEN_RE.test(token)) {
      return new Response(JSON.stringify({ error: "Invalid share token" }), {
        status: 400,
        headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
      });
    }

    if (request.method === "PUT") {
      let body;
      try {
        body = await request.json();
      } catch {
        return new Response(JSON.stringify({ error: "Invalid JSON" }), {
          status: 400,
          headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
        });
      }
      if (!body || typeof body !== "object" || !Array.isArray(body.items)) {
        return new Response(JSON.stringify({ error: "Invalid snapshot payload" }), {
          status: 400,
          headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
        });
      }
      await env.WISHLISTS_KV.put(`snap:${token}`, JSON.stringify(body));
      return new Response(JSON.stringify({ saved: token, items: body.items.length }), {
        status: 200,
        headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
      });
    }

    if (request.method === "DELETE") {
      await Promise.all([
        env.WISHLISTS_KV.delete(`snap:${token}`),
        env.WISHLISTS_KV.delete(`claims:${token}`),
      ]);
      return new Response(JSON.stringify({ deleted: token }), {
        status: 200,
        headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
      });
    }
  }

  if (path.startsWith("/api/claims/") && request.method === "GET") {
    if (!(await authorizeBearer(request, env))) {
      return new Response(JSON.stringify({ error: "Unauthorized" }), {
        status: 401,
        headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
      });
    }
    const token = path.slice("/api/claims/".length).trim();
    if (!TOKEN_RE.test(token)) {
      return new Response(JSON.stringify({ error: "Invalid share token" }), {
        status: 400,
        headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
      });
    }
    const claimsRaw = await env.WISHLISTS_KV.get(`claims:${token}`);
    const claimsObj = claimsRaw ? JSON.parse(claimsRaw) : {};
    const ids = Object.keys(claimsObj)
      .map((k) => Number.parseInt(k, 10))
      .filter((n) => Number.isFinite(n));
    return new Response(JSON.stringify({ claimed_item_ids: ids }), {
      status: 200,
      headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
    });
  }

  if (path === "/claim" && request.method === "POST") {
    const form = await request.formData().catch(() => null);
    const token = String(form?.get("s") || "").trim();
    const itemId = String(form?.get("item_id") || "").trim();
    const action = String(form?.get("action") || "claim").trim().toLowerCase();
    if (!TOKEN_RE.test(token) || !/^\d+$/.test(itemId)) {
      return renderHtml("Invalid Request", `<div class="empty">Invalid claim request.</div>`, 400);
    }

    const [snapRaw, claimsRaw] = await Promise.all([
      env.WISHLISTS_KV.get(`snap:${token}`),
      env.WISHLISTS_KV.get(`claims:${token}`),
    ]);
    if (!snapRaw) {
      return renderHtml("Wishlist Unavailable", `<div class="empty">This wishlist link is unavailable or revoked.</div>`, 404);
    }
    const snap = JSON.parse(snapRaw);
    if (!snap.allow_claim) {
      return renderHtml("Read-Only Wishlist", `<div class="empty">Claiming is disabled on this wishlist.</div>`, 403);
    }
    const targetItem = (snap.items || []).find((it) => String(it.id) === itemId);
    if (!targetItem) {
      return renderHtml("Item Not Found", `<div class="empty">Item is no longer on this wishlist.</div>`, 404);
    }

    const edgeClaims = claimsRaw ? JSON.parse(claimsRaw) : {};
    const cookieClaims = parseClaimCookie(request);
    const cookieKey = `${token}:${itemId}`;

    if (action === "unclaim") {
      const existingEdge = edgeClaims[itemId];
      const userSecret = String(cookieClaims[cookieKey] || "");
      if (existingEdge && userSecret && (await sha256Hex(userSecret)) === existingEdge.secret_hash) {
        delete edgeClaims[itemId];
        delete cookieClaims[cookieKey];
        await env.WISHLISTS_KV.put(`claims:${token}`, JSON.stringify(edgeClaims));
      }
      return new Response(null, {
        status: 303,
        headers: {
          Location: `/?s=${encodeURIComponent(token)}`,
          "Set-Cookie": buildClaimCookieHeader(cookieClaims),
          ...SECURITY_HEADERS,
        },
      });
    }

    if (!targetItem.claimed && !edgeClaims[itemId]) {
      const secretBytes = new Uint8Array(16);
      crypto.getRandomValues(secretBytes);
      const secretHex = [...secretBytes].map((b) => b.toString(16).padStart(2, "0")).join("");
      edgeClaims[itemId] = {
        claimed_at: new Date().toISOString(),
        secret_hash: await sha256Hex(secretHex),
      };
      cookieClaims[cookieKey] = secretHex;
      await env.WISHLISTS_KV.put(`claims:${token}`, JSON.stringify(edgeClaims));
    }

    return new Response(null, {
      status: 303,
      headers: {
        Location: `/?s=${encodeURIComponent(token)}`,
        "Set-Cookie": buildClaimCookieHeader(cookieClaims),
        ...SECURITY_HEADERS,
      },
    });
  }

  if (path === "/" && request.method === "GET") {
    const token = (url.searchParams.get("s") || "").trim();
    if (!TOKEN_RE.test(token)) {
      return renderHtml(
        "Wishlist Not Found",
        `<div class="hdr"><div class="brand">Argos Public Wishlist</div><h1>Wishlist not found</h1></div>
         <div class="empty">Check the link you received or ask the owner for a fresh share URL.</div>`,
        404
      );
    }

    const [snapRaw, claimsRaw] = await Promise.all([
      env.WISHLISTS_KV.get(`snap:${token}`),
      env.WISHLISTS_KV.get(`claims:${token}`),
    ]);
    if (!snapRaw) {
      return renderHtml(
        "Wishlist Unavailable",
        `<div class="hdr"><div class="brand">Argos Public Wishlist</div><h1>Wishlist unavailable</h1></div>
         <div class="empty">This wishlist link is disabled or has been rotated by its owner.</div>`,
        404
      );
    }

    const snap = JSON.parse(snapRaw);
    const edgeClaims = claimsRaw ? JSON.parse(claimsRaw) : {};
    const cookieClaims = parseClaimCookie(request);
    const ownerName = snap.owner_name || "Friend";
    const items = Array.isArray(snap.items) ? snap.items : [];

    const cardsHtml = items.length
      ? `<div class="grid">${(
          await Promise.all(
            items.map(async (item) => {
              const itemId = String(item.id);
              const edgeEntry = edgeClaims[itemId];
              const isDbClaimed = Boolean(item.claimed);
              const isEdgeClaimed = Boolean(edgeEntry);
              const isClaimed = isDbClaimed || isEdgeClaimed;
              const userSecret = String(cookieClaims[`${token}:${itemId}`] || "");
              const claimedByViewer = Boolean(
                isEdgeClaimed && userSecret && (await sha256Hex(userSecret)) === edgeEntry.secret_hash
              );

              const imgHref = safeUrl(item.image_url);
              const rawOpts = Array.isArray(item.retailer_options) ? item.retailer_options : [];
              const safeOpts = rawOpts
                .map((opt) => ({
                  name: String(opt?.name || opt?.domain || "Retailer"),
                  url: safeUrl(opt?.url),
                  price: opt?.price_usd ?? null,
                }))
                .filter((opt) => Boolean(opt.url));
              const fallbackBuy = safeUrl(item.buy_url);
              if (!safeOpts.length && fallbackBuy) {
                safeOpts.push({
                  name: item.retailer_name || "Retailer",
                  url: fallbackBuy,
                  price: item.current_price_usd ?? null,
                });
              }
              const primaryOpt = safeOpts[0] || null;
              const buyHref = primaryOpt ? primaryOpt.url : "";
              const retailPrice = (primaryOpt && primaryOpt.price != null ? primaryOpt.price : item.current_price_usd) ?? item.retail_baseline_usd;
              const retailerLabel = primaryOpt
                ? (item.watch_mode === "wishlist_only" ? `Visit ${primaryOpt.name}` : `Open at ${primaryOpt.name}`)
                : "View product";
              const otherOpts = safeOpts.length > 1 ? safeOpts : [];
              const pickerHtml = otherOpts.length
                ? `<details class="alt-retailers">
                    <summary>Pick retailer (${otherOpts.length})</summary>
                    <ul class="alt-list">
                      ${otherOpts
                        .map(
                          (opt) =>
                            `<li><a href="${escapeHtml(opt.url)}" target="_blank" rel="noopener noreferrer"><span>${escapeHtml(opt.name)}</span><span>${opt.price != null ? escapeHtml(fmtUsd(opt.price)) : "Store"} &rarr;</span></a></li>`
                        )
                        .join("")}
                    </ul>
                  </details>`
                : "";

              let claimCtrl = "";
              if (snap.allow_claim) {
                if (claimedByViewer) {
                  claimCtrl = `<form method="POST" action="/claim">
                    <input type="hidden" name="s" value="${escapeHtml(token)}" />
                    <input type="hidden" name="item_id" value="${escapeHtml(itemId)}" />
                    <input type="hidden" name="action" value="unclaim" />
                    <button type="submit" class="btn">Unclaim</button>
                  </form>`;
                } else if (isClaimed) {
                  claimCtrl = `<span class="badge badge-claimed">Claimed anonymously</span>`;
                } else {
                  claimCtrl = `<form method="POST" action="/claim">
                    <input type="hidden" name="s" value="${escapeHtml(token)}" />
                    <input type="hidden" name="item_id" value="${escapeHtml(itemId)}" />
                    <input type="hidden" name="action" value="claim" />
                    <button type="submit" class="btn btn-claim">Mark Purchased / Claim</button>
                  </form>`;
                }
              }

              return `<article class="card">
                <div>
                  <div class="top">
                    ${imgHref ? `<img class="thumb" src="${escapeHtml(imgHref)}" alt="" loading="lazy" />` : ""}
                    <div>
                      <h2 class="title">${escapeHtml(item.name)}</h2>
                      <div class="badges">
                        ${item.category ? `<span class="badge">${escapeHtml(item.category)}</span>` : ""}
                        ${Array.isArray(item.recipients) && item.recipients.length ? `<span class="badge" style="background:rgba(217,119,6,.16);color:#f59e0b;border-color:rgba(217,119,6,.45);font-weight:600;">For: ${escapeHtml(item.recipients.join(" & "))}</span>` : ""}
                        ${isClaimed ? `<span class="badge badge-claimed">Claimed</span>` : ""}
                      </div>
                    </div>
                  </div>
                  ${(() => {
                    const vs = item.variant_specs && typeof item.variant_specs === "object" ? item.variant_specs : {};
                    const chips = [];
                    if (vs.gender) chips.push(`Gender: ${vs.gender}`);
                    if (vs.size) chips.push(`Size: ${vs.size}`);
                    if (Array.isArray(vs.colors) && vs.colors.length) chips.push(`Color: ${vs.colors.join(" / ")}`);
                    if (Array.isArray(vs.must_include) && vs.must_include.length) chips.push(`Version: ${vs.must_include.join(", ")}`);
                    return chips.length
                      ? `<div class="badges" style="margin-top:.55rem;">${chips.map((c) => `<span class="badge">${escapeHtml(c)}</span>`).join("")}</div>`
                      : "";
                  })()}
                  ${item.wishlist_notes ? `<p class="notes" style="margin-top:.65rem;">${escapeHtml(item.wishlist_notes)}</p>` : ""}
                </div>
                <div>
                  <div class="price-row" style="margin-bottom:.6rem;">
                    <span>${item.watch_mode === "wishlist_only" && retailPrice == null ? "Gift / Donation Link" : (item.current_price_usd != null ? "Live retail" : "Est. retail")}</span>
                    <strong>${item.watch_mode === "wishlist_only" && retailPrice == null ? "Any amount" : escapeHtml(fmtUsd(retailPrice))}</strong>
                  </div>
                  <div class="actions">
                    ${buyHref ? `<a class="btn" href="${escapeHtml(buyHref)}" target="_blank" rel="noopener noreferrer">${escapeHtml(retailerLabel)} &rarr;</a>` : "<span></span>"}
                    ${claimCtrl}
                  </div>
                  ${pickerHtml}
                </div>
              </article>`;
            })
          )
        ).join("")}</div>`
      : `<div class="empty">No items are currently shared on this wishlist.</div>`;

    return renderHtml(
      `${ownerName}'s Wishlist`,
      `<header class="hdr">
         <div class="brand">Argos Public Wishlist</div>
         <h1>${escapeHtml(ownerName)}&apos;s Wishlist</h1>
         <p class="sub">${snap.allow_claim ? "Claims stay anonymous so gift surprises aren&apos;t spoiled." : "Read-only gift list."}</p>
       </header>
       ${cardsHtml}`,
      200
    );
  }

  return new Response("Not Found", { status: 404, headers: SECURITY_HEADERS });
}

export default {
  async fetch(request, env) {
    return handleRequest(request, env);
  },
};

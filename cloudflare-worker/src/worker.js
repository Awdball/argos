/**
 * Argos Cloudflare Worker Edge Invite Gate.
 *
 * Hosts self-serve invite redemption entirely on Cloudflare's edge:
 * verifies HMAC-signed invite tokens emitted by Argos, enforces single/max uses
 * and revocation via Workers KV, seeds the invitee's email into Cloudflare Access's
 * allow policy, and sends them on to Argos with zero unprotected origin routes.
 */

const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;
const DEFAULT_PROPAGATION_WAIT_SECONDS = 45;

const PROPAGATION_JOKES = [
  "Negotiating peace terms with 300 Cloudflare edge servers...",
  "Why did the GPU go to therapy? Too many unresolved frames.",
  "Double-checking that you're not three raccoons in a trench coat hunting Harbor Freight coupons...",
  "Teaching Argos the difference between an RTX laptop and a waffle maker...",
  "Convincing Facebook Marketplace sellers that \"firm\" is just a mood...",
  "Scanning Craigslist for someone selling a mint condition toolbox for \"$1234\"...",
  "Polishing your VIP badge for the Cloudflare Access bouncer...",
  "Almost there — making sure your inbox and Google login won't get cold feet...",
];

const SECURITY_HEADERS = {
  "X-Frame-Options": "DENY",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
  "Cache-Control": "no-store",
  "Content-Security-Policy":
    "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
};

function generateNonce() {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  let bin = "";
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
  return btoa(bin);
}

function b64UrlToBytes(b64url) {
  const padded = b64url.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((b64url.length + 3) % 4);
  const bin = atob(padded);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

async function importHmacKey(secret, usages = ["verify"]) {
  const raw = new TextEncoder().encode(secret);
  return crypto.subtle.importKey("raw", raw, { name: "HMAC", hash: "SHA-256" }, false, usages);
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

export async function verifyInviteToken(rawToken, secret, nowSec = Math.floor(Date.now() / 1000)) {
  const token = String(rawToken || "").trim();
  if (!token || !secret) return { ok: false, status: 400, error: "Invalid or missing invite token." };
  const dot = token.indexOf(".");
  if (dot <= 0 || dot === token.length - 1 || token.includes(".", dot + 1)) {
    return { ok: false, status: 400, error: "Malformed invite token." };
  }
  const payloadB64 = token.slice(0, dot);
  const sigB64 = token.slice(dot + 1);
  let sigBytes;
  let payloadBytes;
  try {
    payloadBytes = b64UrlToBytes(payloadB64);
    sigBytes = b64UrlToBytes(sigB64);
  } catch {
    return { ok: false, status: 400, error: "Malformed invite encoding." };
  }

  const key = await importHmacKey(secret, ["verify"]);
  const valid = await crypto.subtle.verify(
    "HMAC",
    key,
    sigBytes,
    new TextEncoder().encode(payloadB64)
  );
  if (!valid) return { ok: false, status: 403, error: "Invite signature check failed." };

  let data;
  try {
    data = JSON.parse(new TextDecoder().decode(payloadBytes));
  } catch {
    return { ok: false, status: 400, error: "Corrupt invite payload." };
  }
  const jti = String(data?.j || "").trim();
  const maxUses = Number(data?.m || 1);
  const exp = Number(data?.e || 0);
  const label = String(data?.l || "").trim();
  if (!jti || !Number.isFinite(maxUses) || maxUses < 1) {
    return { ok: false, status: 400, error: "Invalid invite claims." };
  }
  if (exp > 0 && nowSec > exp) {
    return { ok: false, status: 410, error: "This invite link has expired." };
  }
  return { ok: true, claims: { jti, maxUses, exp, label }, raw: token };
}

export async function syncCfAccessAllowEmail(email, env, fetchFn = fetch) {
  const cleanEmail = String(email || "").trim().toLowerCase();
  if (!EMAIL_RE.test(cleanEmail)) {
    throw new Error("Enter a valid email address.");
  }
  const tok = String(env.CF_ACCESS_API_TOKEN || "").trim();
  const acc = String(env.CF_ACCESS_ACCOUNT_ID || "").trim();
  const app = String(env.CF_ACCESS_APP_ID || "").trim();
  const pol = String(env.CF_ACCESS_POLICY_ID || "").trim();
  if (!tok || !acc || !pol) {
    throw new Error("Worker Cloudflare Access policy settings are incomplete.");
  }

  const base = `https://api.cloudflare.com/client/v4/accounts/${acc}/access`;
  const reusableUrl = `${base}/policies/${pol}`;
  const appUrl = app ? `${base}/apps/${app}/policies/${pol}` : reusableUrl;
  const headers = {
    Authorization: `Bearer ${tok}`,
    "Content-Type": "application/json",
  };

  let getUrl = appUrl;
  let getRes = await fetchFn(getUrl, { headers });
  if (getRes.status === 404 && appUrl !== reusableUrl) {
    getUrl = reusableUrl;
    getRes = await fetchFn(getUrl, { headers });
  }
  if (!getRes.ok) {
    throw new Error(`Cloudflare policy fetch failed (${getRes.status}).`);
  }
  const getJson = await getRes.json();
  const policy = getJson?.result || {};
  const include = Array.isArray(policy.include) ? [...policy.include] : [];
  const existing = new Set(
    include
      .filter((r) => r && typeof r.email === "object" && r.email?.email)
      .map((r) => String(r.email.email).trim().toLowerCase())
  );
  if (existing.has(cleanEmail)) {
    return { synced: true, alreadyPresent: true, email: cleanEmail };
  }

  include.push({ email: { email: cleanEmail } });
  const payload = {
    name: policy.name || "Allow Argos Users",
    decision: policy.decision || "allow",
    include,
    exclude: policy.exclude || [],
    require: policy.require || [],
  };
  if (policy.session_duration) payload.session_duration = policy.session_duration;
  if (policy.precedence !== undefined && policy.precedence !== null && !policy.reusable) {
    payload.precedence = policy.precedence;
  }

  const putUrl = policy.reusable ? reusableUrl : getUrl;
  const putRes = await fetchFn(putUrl, {
    method: "PUT",
    headers,
    body: JSON.stringify(payload),
  });
  if (!putRes.ok) {
    const errText = await putRes.text().catch(() => "");
    throw new Error(`Cloudflare policy update failed (${putRes.status})${errText ? ": " + errText.slice(0, 120) : ""}`);
  }
  return { synced: true, alreadyPresent: false, email: cleanEmail };
}

function renderPage(title, bodyHtml, status = 200, scriptNonce = "") {
  const headers = { "Content-Type": "text/html; charset=utf-8", ...SECURITY_HEADERS };
  if (scriptNonce) {
    headers["Content-Security-Policy"] =
      `default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-${scriptNonce}'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`;
  }
  const html = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>${escapeHtml(title)} — Argos</title>
  <style>
    :root { color-scheme: dark; }
    * { box-sizing: border-box; }
    body {
      margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 1.25rem;
      background: #0d1117; color: #e6edf3;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    }
    .card {
      width: 100%; max-width: 470px; padding: 1.75rem; border-radius: 12px;
      background: #161b22; border: 1px solid #30363d; box-shadow: 0 12px 32px rgba(0,0,0,.45);
    }
    .brand { font-weight: 700; font-size: .85rem; letter-spacing: .08em; text-transform: uppercase; color: #58a6ff; margin-bottom: .5rem; }
    h1 { margin: 0 0 .5rem; font-size: 1.3rem; line-height: 1.25; }
    p { margin: 0 0 1rem; color: #8b949e; font-size: .92rem; line-height: 1.5; }
    label { display: block; font-size: .84rem; font-weight: 600; margin-bottom: .35rem; color: #c9d1d9; }
    input[type="email"] {
      width: 100%; padding: .65rem .75rem; border-radius: 8px; font-size: .96rem;
      background: #0d1117; color: #f0f6fc; border: 1px solid #30363d; margin-bottom: 1rem;
    }
    input[type="email"]:focus { outline: 2px solid #58a6ff; border-color: #58a6ff; }
    .btn {
      display: inline-block; width: 100%; text-align: center; text-decoration: none; cursor: pointer;
      padding: .72rem 1rem; border-radius: 8px; border: 0; font-size: .95rem; font-weight: 600;
      background: #238636; color: #fff; transition: background-color .15s ease, opacity .15s ease;
    }
    .btn:hover:not([aria-disabled="true"]) { background: #2ea043; }
    .btn[aria-disabled="true"] {
      background: #21262d; color: #8b949e; border: 1px solid #30363d; cursor: not-allowed; pointer-events: none;
    }
    .btn-secondary { background: #21262d; border: 1px solid #30363d; color: #c9d1d9; margin-top: .6rem; }
    .btn-mini {
      background: #21262d; border: 1px solid #30363d; color: #c9d1d9;
      padding: .3rem .65rem; border-radius: 6px; font-size: .78rem; font-weight: 600; cursor: pointer;
    }
    .btn-mini:hover { background: #30363d; }
    .err {
      padding: .75rem .9rem; border-radius: 8px; margin-bottom: 1rem; font-size: .88rem;
      background: rgba(248,81,73,.12); border: 1px solid rgba(248,81,73,.4); color: #ffa198;
    }
    .ok {
      padding: .75rem .9rem; border-radius: 8px; margin-bottom: 1rem; font-size: .9rem;
      background: rgba(46,160,67,.14); border: 1px solid rgba(46,160,67,.4); color: #7ee787;
    }
    .gate-status {
      display: flex; align-items: center; gap: .85rem; padding: .85rem .95rem;
      border-radius: 10px; background: #0d1117; border: 1px solid #30363d; margin-bottom: .9rem;
    }
    .gate-status-text { flex: 1; font-size: .88rem; color: #c9d1d9; line-height: 1.4; }
    .gate-countdown { font-variant-numeric: tabular-nums; font-weight: 700; color: #58a6ff; }
    .bar-wrap { margin-bottom: 1rem; }
    progress.prop-bar {
      width: 100%; height: 8px; border-radius: 999px; border: 0; overflow: hidden;
      background: #21262d; accent-color: #2ea043; appearance: none;
    }
    progress.prop-bar::-webkit-progress-bar { background: #21262d; border-radius: 999px; }
    progress.prop-bar::-webkit-progress-value { background: linear-gradient(90deg, #58a6ff, #2ea043); border-radius: 999px; transition: width .35s ease; }
    progress.prop-bar::-moz-progress-bar { background: linear-gradient(90deg, #58a6ff, #2ea043); border-radius: 999px; }
    .joke-box {
      padding: .85rem .95rem; border-radius: 10px; background: rgba(88,166,255,.08);
      border: 1px solid rgba(88,166,255,.28); margin-bottom: 1rem;
    }
    .joke-text {
      margin: 0 0 .65rem; font-size: .88rem; color: #e6edf3; line-height: 1.45; min-height: 2.6em;
    }
    .joke-controls { display: flex; gap: .5rem; align-items: center; justify-content: flex-end; }
    code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .86rem; color: #f0f6fc; }
    @property --arc-start { syntax: "<angle>"; inherits: false; initial-value: 0deg; }
    @property --arc-end { syntax: "<angle>"; inherits: false; initial-value: 0deg; }
    @property --progress-dash-animation { syntax: "*"; inherits: false; initial-value: , progress-dash 3s ease-in-out infinite; }
    progress.loading-spinner:indeterminate::-webkit-progress-bar,
    progress.loading-spinner:indeterminate::-webkit-progress-value,
    progress.loading-spinner:indeterminate::-moz-progress-bar,
    progress.loading-spinner:indeterminate::slider-fill { display: none; background: none; }
    progress.loading-spinner:indeterminate {
      --_from: calc(90deg + var(--arc-start, 0deg));
      --_to: calc(90deg + var(--arc-end, 158deg));
      --size: 32px; --thickness: 3px; --spinner-color: #58a6ff; --track-color: #30363d;
      --spinner-duration: 1.3s; --_used-spinner-duration: var(--spinner-duration);
      flex: none; width: var(--size); height: var(--size); border-radius: 50%; appearance: none;
      background: conic-gradient(from var(--_from), var(--spinner-color) calc(var(--_to) - var(--_from)), transparent 0) var(--track-color);
      animation: progress-spin var(--_used-spinner-duration) linear infinite var(--progress-dash-animation, );
    }
    @supports (background-clip: border-area) {
      progress.loading-spinner:indeterminate {
        background-clip: border-area; border: var(--thickness) solid transparent; background-origin: border-box;
      }
    }
    @supports not (background-clip: border-area) {
      progress.loading-spinner:indeterminate {
        --clip-boundary: calc(100% - var(--thickness));
        mask-image: radial-gradient(farthest-side, transparent var(--clip-boundary), black var(--clip-boundary));
        border: 0;
      }
    }
    @media (forced-colors: active) {
      progress.loading-spinner:indeterminate {
        forced-color-adjust: none; --spinner-color: CanvasText; --track-color: Canvas;
      }
    }
    @media (prefers-reduced-motion: reduce) {
      progress.loading-spinner:indeterminate {
        --_used-spinner-duration: 6s; --progress-dash-animation: ; --arc-end: 158deg;
      }
      progress.prop-bar::-webkit-progress-value { transition: none; }
    }
    @keyframes progress-spin { to { rotate: 1turn; } }
    @keyframes progress-dash {
      from { --arc-start: 0deg; --arc-end: 3deg; }
      50% { --arc-start: 100deg; --arc-end: 358deg; }
      to { --arc-start: 360deg; --arc-end: 363deg; }
    }
  </style>
</head>
<body>
  <main class="card">
    <div class="brand">Argos Invite</div>
    ${bodyHtml}
  </main>
</body>
</html>`;
  return new Response(html, { status, headers });
}

function kvTtl(exp, nowSec) {
  if (!exp || exp <= nowSec) return 2592000;
  return Math.max(300, Math.min(2592000, exp - nowSec + 86400));
}

async function checkInviteState(env, claims) {
  if (!env.INVITES_KV) return { ok: true, uses: 0 };
  const [revoked, usesRaw] = await Promise.all([
    env.INVITES_KV.get(`revoked:${claims.jti}`),
    env.INVITES_KV.get(`uses:${claims.jti}`),
  ]);
  if (revoked) return { ok: false, status: 410, error: "This invite link has been revoked." };
  const uses = Number.parseInt(usesRaw || "0", 10) || 0;
  if (uses >= claims.maxUses) {
    return {
      ok: false,
      status: 410,
      error: "This invite link has already been redeemed.",
    };
  }
  return { ok: true, uses };
}

function renderClaimForm(token, label, errorMsg = "") {
  const greeting = label ? `Welcome, ${escapeHtml(label)}!` : "You've been invited to Argos";
  const errHtml = errorMsg ? `<div class="err" role="alert">${escapeHtml(errorMsg)}</div>` : "";
  return renderPage(
    "Accept Invite",
    `<h1>${greeting}</h1>
     <p>Enter the email address you want to use for Argos. We'll authorize it in Cloudflare Access so your one-time login PIN can be delivered.</p>
     ${errHtml}
     <form method="POST" action="/claim">
       <input type="hidden" name="t" value="${escapeHtml(token)}" />
       <label for="email">Email Address</label>
       <input id="email" name="email" type="email" required autocomplete="email" placeholder="you@example.com" autofocus />
       <button class="btn" type="submit">Authorize Email &amp; Continue</button>
     </form>`,
    errorMsg ? 400 : 200
  );
}

export async function handleRequest(request, env, fetchFn = fetch) {
  const url = new URL(request.url);
  const path = url.pathname;
  const nowSec = Math.floor(Date.now() / 1000);
  const argosUrl = String(env.ARGOS_APP_URL || "https://argos.awdball.com/").trim();

  if (path === "/health" && request.method === "GET") {
    return new Response(JSON.stringify({ status: "ok", worker: "argos-invite-gate" }), {
      status: 200,
      headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
    });
  }

  if (path === "/api/revoke" && request.method === "POST") {
    const auth = request.headers.get("authorization") || "";
    const bearer = auth.toLowerCase().startsWith("bearer ") ? auth.slice(7).trim() : "";
    const ok = await timingSafeEqualStrings(bearer, String(env.INVITE_HMAC_SECRET || "").trim());
    if (!ok) {
      return new Response(JSON.stringify({ error: "Unauthorized" }), {
        status: 401,
        headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
      });
    }
    let body;
    try {
      body = await request.json();
    } catch {
      return new Response(JSON.stringify({ error: "Invalid JSON" }), {
        status: 400,
        headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
      });
    }
    const jti = String(body?.jti || "").trim();
    if (!jti) {
      return new Response(JSON.stringify({ error: "Missing jti" }), {
        status: 400,
        headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
      });
    }
    if (env.INVITES_KV) {
      await env.INVITES_KV.put(`revoked:${jti}`, "1", { expirationTtl: 2592000 });
    }
    return new Response(JSON.stringify({ revoked: jti }), {
      status: 200,
      headers: { "Content-Type": "application/json", ...SECURITY_HEADERS },
    });
  }

  if (path === "/" && request.method === "GET") {
    const rawToken = url.searchParams.get("t") || "";
    const verified = await verifyInviteToken(rawToken, env.INVITE_HMAC_SECRET, nowSec);
    if (!verified.ok) {
      return renderPage(
        "Invalid Invite",
        `<h1>Invite unavailable</h1><div class="err">${escapeHtml(verified.error)}</div>
         <p>Ask the Argos admin to generate a fresh invite link.</p>`,
        verified.status
      );
    }
    const state = await checkInviteState(env, verified.claims);
    if (!state.ok) {
      return renderPage(
        "Invite Unavailable",
        `<h1>Invite unavailable</h1><div class="err">${escapeHtml(state.error)}</div>
         <a class="btn btn-secondary" href="${escapeHtml(argosUrl)}">Already authorized? Open Argos</a>`,
        state.status
      );
    }
    return renderClaimForm(verified.raw, verified.claims.label);
  }

  if ((path === "/claim" || path === "/") && request.method === "POST") {
    const ctype = (request.headers.get("content-type") || "").toLowerCase();
    let rawToken = "";
    let email = "";
    if (ctype.includes("application/json")) {
      const data = await request.json().catch(() => ({}));
      rawToken = String(data?.t || "");
      email = String(data?.email || "");
    } else {
      const form = await request.formData().catch(() => null);
      rawToken = String(form?.get("t") || "");
      email = String(form?.get("email") || "");
    }

    const verified = await verifyInviteToken(rawToken, env.INVITE_HMAC_SECRET, nowSec);
    if (!verified.ok) {
      return renderPage(
        "Invalid Invite",
        `<h1>Invite unavailable</h1><div class="err">${escapeHtml(verified.error)}</div>`,
        verified.status
      );
    }
    const state = await checkInviteState(env, verified.claims);
    if (!state.ok) {
      return renderPage(
        "Invite Unavailable",
        `<h1>Invite unavailable</h1><div class="err">${escapeHtml(state.error)}</div>
         <a class="btn btn-secondary" href="${escapeHtml(argosUrl)}">Open Argos</a>`,
        state.status
      );
    }

    const cleanEmail = email.trim().toLowerCase();
    if (!EMAIL_RE.test(cleanEmail)) {
      return renderClaimForm(verified.raw, verified.claims.label, "Please enter a valid email address.");
    }

    try {
      await syncCfAccessAllowEmail(cleanEmail, env, fetchFn);
    } catch (err) {
      return renderClaimForm(
        verified.raw,
        verified.claims.label,
        err instanceof Error ? err.message : "Could not authorize email."
      );
    }

    if (env.INVITES_KV) {
      await env.INVITES_KV.put(
        `uses:${verified.claims.jti}`,
        String(state.uses + 1),
        { expirationTtl: kvTtl(verified.claims.exp, nowSec) }
      );
    }

    const waitSec = Math.max(
      15,
      Math.min(120, Number.parseInt(String(env.PROPAGATION_WAIT_SECONDS || DEFAULT_PROPAGATION_WAIT_SECONDS), 10) || DEFAULT_PROPAGATION_WAIT_SECONDS)
    );
    const nonce = generateNonce();
    const heading = verified.claims.label
      ? `Thanks for accepting the invite to Argos, ${escapeHtml(verified.claims.label)}!`
      : "Thanks for accepting the invite to Argos!";
    const jokesJson = JSON.stringify(PROPAGATION_JOKES).replace(/</g, "\\u003c");

    return renderPage(
      "Authorizing Access",
      `<h1>${heading}</h1>
       <div class="ok">Added <code>${escapeHtml(cleanEmail)}</code> to the authorization gate</div>
       <p>We&apos;re adding your address to the Cloudflare Access gate. Please wait for a short edge propagation delay so Google login or your one-time PIN recognizes you right away.</p>
       <div class="gate-status" id="gate-status">
         <progress aria-label="Propagating access policy to edge servers" class="loading-spinner" id="gate-spinner"></progress>
         <div class="gate-status-text" aria-live="polite" id="gate-msg">
           Syncing access edge nodes&hellip; <span class="gate-countdown" id="gate-timer">${waitSec}s</span>
         </div>
       </div>
       <div class="bar-wrap">
         <progress class="prop-bar" id="prop-bar" max="${waitSec}" value="0"></progress>
       </div>
       <div class="joke-box">
         <p class="joke-text" id="joke-text">${escapeHtml(PROPAGATION_JOKES[0])}</p>
         <div class="joke-controls">
           <button type="button" class="btn-mini" id="joke-pause">Pause jokes</button>
           <button type="button" class="btn-mini" id="joke-next">Next joke</button>
         </div>
       </div>
       <a class="btn" id="continue-btn" href="${escapeHtml(argosUrl)}" aria-disabled="true" tabindex="-1">Authorizing edge access (${waitSec}s)&hellip;</a>
       <p style="margin-top:.75rem;margin-bottom:0;font-size:.82rem;">Once ready, sign in using <strong>Google</strong> or <strong>One-time PIN</strong> with <code>${escapeHtml(cleanEmail)}</code>.</p>
       <noscript>
         <p style="margin-top:.75rem;margin-bottom:0;">JavaScript is turned off — please wait ~${waitSec} seconds before clicking: <a href="${escapeHtml(argosUrl)}">Continue to Argos &rarr;</a></p>
       </noscript>
       <script nonce="${nonce}">
         (() => {
           const total = ${waitSec};
           let left = total;
           let jokeIdx = 0;
           let paused = false;
           const jokes = ${jokesJson};
           const timerEl = document.getElementById("gate-timer");
           const msgEl = document.getElementById("gate-msg");
           const spinnerEl = document.getElementById("gate-spinner");
           const barEl = document.getElementById("prop-bar");
           const btnEl = document.getElementById("continue-btn");
           const jokeEl = document.getElementById("joke-text");
           const pauseBtn = document.getElementById("joke-pause");
           const nextBtn = document.getElementById("joke-next");

           function showNextJoke() {
             jokeIdx = (jokeIdx + 1) % jokes.length;
             if (jokeEl) jokeEl.textContent = jokes[jokeIdx];
           }
           if (nextBtn) nextBtn.addEventListener("click", showNextJoke);
           if (pauseBtn) {
             pauseBtn.addEventListener("click", () => {
               paused = !paused;
               pauseBtn.textContent = paused ? "Resume jokes" : "Pause jokes";
             });
           }

           const jokeInterval = setInterval(() => {
             if (!paused && left > 0) showNextJoke();
           }, 6500);

           const tick = setInterval(() => {
             left = Math.max(0, left - 1);
             if (barEl) barEl.value = total - left;
             if (left > 0) {
               if (timerEl) timerEl.textContent = left + "s";
               if (btnEl) btnEl.textContent = "Authorizing edge access (" + left + "s)\u2026";
               return;
             }
             clearInterval(tick);
             clearInterval(jokeInterval);
             if (spinnerEl) spinnerEl.remove();
             if (msgEl) {
               msgEl.textContent = "\u2713 Edge authorization propagated — ready to sign in!";
               msgEl.style.color = "#7ee787";
               msgEl.style.fontWeight = "600";
             }
             if (btnEl) {
               btnEl.removeAttribute("aria-disabled");
               btnEl.removeAttribute("tabindex");
               btnEl.textContent = "Continue to Argos \u2192";
             }
           }, 1000);
         })();
       </script>`,
      200,
      nonce
    );
  }

  return new Response("Not Found", { status: 404, headers: SECURITY_HEADERS });
}

export default {
  async fetch(request, env) {
    return handleRequest(request, env, fetch);
  },
};

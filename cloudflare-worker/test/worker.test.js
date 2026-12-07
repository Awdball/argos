import test from "node:test";
import assert from "node:assert/strict";
import { handleRequest } from "../src/worker.js";

function toB64Url(input) {
  const bytes = typeof input === "string" ? new TextEncoder().encode(input) : new Uint8Array(input);
  let bin = "";
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

async function signInvite(claims, secret) {
  const payloadB64 = toB64Url(JSON.stringify(claims));
  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const sig = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(payloadB64));
  return `${payloadB64}.${toB64Url(sig)}`;
}

function makeKv() {
  const store = new Map();
  return {
    async get(k) {
      return store.has(k) ? store.get(k) : null;
    },
    async put(k, v) {
      store.set(k, String(v));
    },
  };
}

function makeEnv(kv = makeKv()) {
  return {
    INVITE_HMAC_SECRET: "test-hmac-secret-12345",
    ARGOS_APP_URL: "https://argos.awdball.com/",
    CF_ACCESS_API_TOKEN: "cf-tok",
    CF_ACCESS_ACCOUNT_ID: "acc-1",
    CF_ACCESS_APP_ID: "app-1",
    CF_ACCESS_POLICY_ID: "pol-1",
    INVITES_KV: kv,
  };
}

test("GET / renders claim form for valid HMAC invite and rejects bad signature", async () => {
  const env = makeEnv();
  const token = await signInvite(
    { j: "abc123", m: 1, e: Math.floor(Date.now() / 1000) + 3600, l: "Matt" },
    env.INVITE_HMAC_SECRET
  );

  const okRes = await handleRequest(new Request(`https://invite.awdball.com/?t=${encodeURIComponent(token)}`), env);
  assert.equal(okRes.status, 200);
  const okBody = await okRes.text();
  assert.match(okBody, /Welcome, Matt!/);
  assert.match(okBody, /name="email"/);

  const badRes = await handleRequest(
    new Request(`https://invite.awdball.com/?t=${encodeURIComponent(token.slice(0, -1) + "X")}`),
    env
  );
  assert.equal(badRes.status, 403);
});

test("POST /claim authorizes email in Cloudflare Access policy and consumes single-use invite", async () => {
  const env = makeEnv();
  const token = await signInvite(
    { j: "jti-claim-1", m: 1, e: Math.floor(Date.now() / 1000) + 3600, l: "Tommy" },
    env.INVITE_HMAC_SECRET
  );

  const putCalls = [];
  const fakeFetch = async (url, init = {}) => {
    if ((init.method || "GET") === "GET") {
      return new Response(
        JSON.stringify({
          success: true,
          result: {
            name: "Allow Argos Users",
            decision: "allow",
            reusable: true,
            include: [{ email: { email: "reed.fiegener@gmail.com" } }],
            exclude: [],
            require: [],
          },
        }),
        { status: 200 }
      );
    }
    putCalls.push({ url, body: JSON.parse(init.body) });
    return new Response(JSON.stringify({ success: true, result: {} }), { status: 200 });
  };

  const form = new URLSearchParams({ t: token, email: "Tommy@Example.com" });
  const res = await handleRequest(
    new Request("https://invite.awdball.com/claim", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: form.toString(),
    }),
    env,
    fakeFetch
  );
  assert.equal(res.status, 200);
  const html = await res.text();
  assert.match(html, /Thanks for accepting the invite to Argos, Tommy!/);
  assert.match(html, /tommy@example\.com/);
  assert.match(html, /https:\/\/argos\.awdball\.com\//);
  assert.match(html, /short edge propagation delay/);
  assert.match(html, /id="joke-pause"/);
  const csp = res.headers.get("content-security-policy") || "";
  const nonceMatch = csp.match(/script-src 'nonce-([^']+)'/);
  assert.ok(nonceMatch, "expected script-src nonce in CSP header");
  assert.ok(html.includes(`<script nonce="${nonceMatch[1]}">`), "expected matching inline script nonce");
  assert.equal(putCalls.length, 1);
  assert.deepEqual(putCalls[0].body.include, [
    { email: { email: "reed.fiegener@gmail.com" } },
    { email: { email: "tommy@example.com" } },
  ]);

  const replayRes = await handleRequest(
    new Request(`https://invite.awdball.com/?t=${encodeURIComponent(token)}`),
    env,
    fakeFetch
  );
  assert.equal(replayRes.status, 410);
});

test("POST /api/revoke marks invite revoked in KV", async () => {
  const env = makeEnv();
  const token = await signInvite(
    { j: "jti-rev-1", m: 1, e: Math.floor(Date.now() / 1000) + 3600, l: "Test" },
    env.INVITE_HMAC_SECRET
  );

  const unauthRes = await handleRequest(
    new Request("https://invite.awdball.com/api/revoke", {
      method: "POST",
      headers: { Authorization: "Bearer wrong", "Content-Type": "application/json" },
      body: JSON.stringify({ jti: "jti-rev-1" }),
    }),
    env
  );
  assert.equal(unauthRes.status, 401);

  const revRes = await handleRequest(
    new Request("https://invite.awdball.com/api/revoke", {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.INVITE_HMAC_SECRET}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ jti: "jti-rev-1" }),
    }),
    env
  );
  assert.equal(revRes.status, 200);

  const afterRes = await handleRequest(
    new Request(`https://invite.awdball.com/?t=${encodeURIComponent(token)}`),
    env
  );
  assert.equal(afterRes.status, 410);
});

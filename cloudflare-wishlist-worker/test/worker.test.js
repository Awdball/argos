import test from "node:test";
import assert from "node:assert/strict";
import { handleRequest } from "../src/worker.js";

function makeKv() {
  const store = new Map();
  return {
    async get(k) {
      return store.has(k) ? store.get(k) : null;
    },
    async put(k, v) {
      store.set(k, String(v));
    },
    async delete(k) {
      store.delete(k);
    },
  };
}

function makeEnv(kv = makeKv()) {
  return {
    WISHLIST_PUSH_SECRET: "wl-push-secret-test-123",
    WISHLISTS_KV: kv,
  };
}

test("PUT snapshot, render public page with safe escaping, and handle anonymous claim/unclaim", async () => {
  const env = makeEnv();
  const token = "wl_abc123def456ghi789";

  // Unauthorized push rejected
  const unauth = await handleRequest(
    new Request(`https://argos-wishlists.awdball.workers.dev/api/snapshot/${token}`, {
      method: "PUT",
      headers: { Authorization: "Bearer wrong", "Content-Type": "application/json" },
      body: JSON.stringify({ items: [] }),
    }),
    env
  );
  assert.equal(unauth.status, 401);

  // Authorized push succeeds
  const putRes = await handleRequest(
    new Request(`https://argos-wishlists.awdball.workers.dev/api/snapshot/${token}`, {
      method: "PUT",
      headers: {
        Authorization: `Bearer ${env.WISHLIST_PUSH_SECRET}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        owner_name: "Reed <script>alert(1)</script>",
        allow_claim: true,
        items: [
          {
            id: 42,
            name: "Aeromotive Regulator",
            category: "automotive",
            wishlist_notes: "Blue anodized preferred",
            retail_baseline_usd: 199.99,
            current_price_usd: 169.99,
            retailer_name: "Summit Racing",
            buy_url: "https://www.summitracing.com/parts/aei-13304",
            retailer_options: [
              { name: "Summit Racing", domain: "summitracing.com", url: "https://www.summitracing.com/parts/aei-13304", price_usd: 169.99 },
              { name: "Speedway Motors", domain: "speedwaymotors.com", url: "https://www.speedwaymotors.com/aei-13304", price_usd: 179.99 },
            ],
            image_url: "javascript:alert(1)",
            claimed: false,
          },
        ],
      }),
    }),
    env
  );
  assert.equal(putRes.status, 200);

  // Public GET renders escaped HTML, drops javascript: URL, keeps https:// link
  const getRes = await handleRequest(
    new Request(`https://argos-wishlists.awdball.workers.dev/?s=${token}`),
    env
  );
  assert.equal(getRes.status, 200);
  const html = await getRes.text();
  assert.match(html, /Aeromotive Regulator/);
  assert.match(html, /\$169\.99/);
  assert.match(html, /Pick retailer \(2\)/);
  assert.match(html, /Speedway Motors/);
  assert.doesNotMatch(html, /<script>alert/);
  assert.doesNotMatch(html, /javascript:alert/);

  // Public POST /claim sets cookie and marks claimed
  const claimForm = new URLSearchParams({ s: token, item_id: "42", action: "claim" });
  const claimRes = await handleRequest(
    new Request("https://argos-wishlists.awdball.workers.dev/claim", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: claimForm.toString(),
    }),
    env
  );
  assert.equal(claimRes.status, 303);
  const setCookie = claimRes.headers.get("set-cookie") || "";
  assert.match(setCookie, /argos_wl_claims=/);
  const cookieHeader = setCookie.split(";")[0];

  // /api/claims reflects claimed item ID 42
  const apiClaims = await handleRequest(
    new Request(`https://argos-wishlists.awdball.workers.dev/api/claims/${token}`, {
      headers: { Authorization: `Bearer ${env.WISHLIST_PUSH_SECRET}` },
    }),
    env
  );
  assert.deepEqual(await apiClaims.json(), { claimed_item_ids: [42] });

  // Original claimer sees Unclaim button; stranger sees Claimed anonymously
  const ownerViewer = await handleRequest(
    new Request(`https://argos-wishlists.awdball.workers.dev/?s=${token}`, {
      headers: { Cookie: cookieHeader },
    }),
    env
  );
  assert.match(await ownerViewer.text(), />Unclaim</);

  const otherViewer = await handleRequest(
    new Request(`https://argos-wishlists.awdball.workers.dev/?s=${token}`),
    env
  );
  assert.match(await otherViewer.text(), /Claimed anonymously/);

  // DELETE revokes snapshot cleanly
  const delRes = await handleRequest(
    new Request(`https://argos-wishlists.awdball.workers.dev/api/snapshot/${token}`, {
      method: "DELETE",
      headers: { Authorization: `Bearer ${env.WISHLIST_PUSH_SECRET}` },
    }),
    env
  );
  assert.equal(delRes.status, 200);
  const goneRes = await handleRequest(
    new Request(`https://argos-wishlists.awdball.workers.dev/?s=${token}`),
    env
  );
  assert.equal(goneRes.status, 404);
});

test("eBay Marketplace Account Deletion GET challenge and POST webhook", async () => {
  const { createHash } = await import("node:crypto");
  const verToken = "argos_ebay_madn_verify_token_1234567890abcd";
  const endpoint = "https://argos-wishlists.awdball.workers.dev/ebay/account-deletion";
  const env = { ...makeEnv(), EBAY_MADN_VERIFICATION_TOKEN: verToken };
  const challenge = "test-challenge-code-xyz";
  const expected = createHash("sha256")
    .update(`${challenge}${verToken}${endpoint}`)
    .digest("hex");

  const getRes = await handleRequest(
    new Request(`${endpoint}?challenge_code=${challenge}`),
    env
  );
  assert.equal(getRes.status, 200);
  assert.deepEqual(await getRes.json(), { challengeResponse: expected });

  const postRes = await handleRequest(
    new Request(endpoint, { method: "POST", body: JSON.stringify({ metadata: { topic: "MARKETPLACE_ACCOUNT_DELETION" } }) }),
    env
  );
  assert.equal(postRes.status, 200);
});

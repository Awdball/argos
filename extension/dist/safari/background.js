const DEFAULT_ORIGIN = "https://argos.awdball.com";

const ext = globalThis.browser ?? globalThis.chrome;

async function getConfig() {
  const res = await ext.storage.local.get(["argosOrigin", "apiToken"]);
  return {
    argosOrigin: (res.argosOrigin || DEFAULT_ORIGIN).replace(/\/+$/, ""),
    apiToken: res.apiToken || "",
  };
}

function extractPageMetadataInPage() {
  const url = window.location.href;
  const ogTitle =
    document.querySelector('meta[property="og:title"]')?.getAttribute("content") ||
    document.querySelector('meta[name="twitter:title"]')?.getAttribute("content") ||
    "";
  const h1Text = document.querySelector("h1")?.textContent?.trim() || "";
  const title = (ogTitle || h1Text || document.title || "").trim().slice(0, 220);
  const ogImage =
    document.querySelector('meta[property="og:image"]')?.getAttribute("content") ||
    document.querySelector('meta[name="twitter:image"]')?.getAttribute("content") ||
    "";

  let priceUsd = null;
  const priceMeta =
    document.querySelector('meta[property="product:price:amount"]')?.getAttribute("content") ||
    document.querySelector('meta[property="og:price:amount"]')?.getAttribute("content") ||
    document.querySelector('[itemprop="price"]')?.getAttribute("content");
  if (priceMeta) {
    const n = Number.parseFloat(priceMeta.replace(/[^0-9.]/g, ""));
    if (Number.isFinite(n) && n > 0) priceUsd = n;
  }

  if (priceUsd === null) {
    for (const el of document.querySelectorAll('script[type="application/ld+json"]')) {
      try {
        const parsed = JSON.parse(el.textContent || "");
        const items = Array.isArray(parsed) ? parsed : [parsed];
        for (const item of items) {
          const offers = item?.offers;
          const offerList = Array.isArray(offers) ? offers : offers ? [offers] : [];
          for (const offer of offerList) {
            const p = Number.parseFloat(String(offer?.price ?? "").replace(/[^0-9.]/g, ""));
            if (Number.isFinite(p) && p > 0) {
              priceUsd = p;
              break;
            }
          }
          if (priceUsd !== null) break;
        }
      } catch {
        // ignore invalid JSON-LD
      }
      if (priceUsd !== null) break;
    }
  }

  return { url, title, priceUsd, imageUrl: ogImage };
}

function showInPageToast(message, isError) {
  const existing = document.getElementById("argos-clip-toast");
  if (existing) existing.remove();
  const el = document.createElement("div");
  el.id = "argos-clip-toast";
  el.textContent = message;
  el.style.cssText = [
    "position:fixed",
    "bottom:18px",
    "right:18px",
    "z-index:2147483647",
    "padding:10px 14px",
    "border-radius:8px",
    "font:500 13px/1.4 -apple-system,BlinkMacSystemFont,Segoe UI,sans-serif",
    "color:#fff",
    `background:${isError ? "#b42318" : "#0f6b63"}`,
    "box-shadow:0 8px 24px rgba(0,0,0,0.28)",
  ].join(";");
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

async function clipToArgos(payload) {
  const { argosOrigin, apiToken } = await getConfig();
  if (!apiToken) {
    throw new Error("Configure your Argos API token in the extension popup first.");
  }
  const resp = await fetch(`${argosOrigin}/api/extension/clip`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${apiToken}`,
    },
    body: JSON.stringify(payload),
  });
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try {
      const data = await resp.json();
      if (data?.detail) msg = data.detail;
    } catch {
      // ignore non-json
    }
    throw new Error(msg);
  }
  return await resp.json();
}

ext.runtime.onInstalled.addListener(async () => {
  try {
    await ext.contextMenus.removeAll();
    ext.contextMenus.create({
      id: "argos-add-watch",
      title: "Add page to Argos Deal / Stock Watch",
      contexts: ["page", "link"],
    });
    ext.contextMenus.create({
      id: "argos-add-wishlist",
      title: "Add page to Argos Wishlist",
      contexts: ["page", "link"],
    });
  } catch (err) {
    console.warn("Context menu setup skipped:", err);
  }
});

ext.contextMenus.onClicked.addListener(async (info, tab) => {
  if (!tab?.id) return;
  const isWishlist = info.menuItemId === "argos-add-wishlist";
  try {
    let meta = { url: info.linkUrl || tab.url || "", title: tab.title || "", priceUsd: null, imageUrl: "" };
    if (!info.linkUrl) {
      const [res] = await ext.scripting.executeScript({
        target: { tabId: tab.id },
        func: extractPageMetadataInPage,
      });
      if (res?.result) meta = res.result;
    }
    await clipToArgos({
      url: meta.url,
      title: meta.title,
      price_usd: meta.priceUsd,
      image_url: meta.imageUrl,
      watch_mode: "in_stock",
      is_wishlisted: isWishlist,
      wishlist_visibility: isWishlist ? "circle" : "private",
    });
    await ext.action.setBadgeText({ text: "OK" });
    await ext.scripting.executeScript({
      target: { tabId: tab.id },
      func: showInPageToast,
      args: [isWishlist ? "Saved to Argos Wishlist & Watchlist!" : "Saved to Argos Watchlist!", false],
    });
    setTimeout(async () => {
      await ext.action.setBadgeText({ text: "" });
    }, 2500);
  } catch (err) {
    await ext.action.setBadgeText({ text: "ERR" });
    try {
      await ext.scripting.executeScript({
        target: { tabId: tab.id },
        func: showInPageToast,
        args: [err?.message || "Could not save to Argos", true],
      });
    } catch {
      // restricted page
    }
  }
});

ext.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  (async () => {
    if (message?.type === "EXTRACT_ACTIVE_TAB") {
      const [tab] = await ext.tabs.query({ active: true, currentWindow: true });
      if (!tab?.id) {
        sendResponse({ error: "No active tab" });
        return;
      }
      try {
        const [res] = await ext.scripting.executeScript({
          target: { tabId: tab.id },
          func: extractPageMetadataInPage,
        });
        sendResponse({ data: res?.result || { url: tab.url || "", title: tab.title || "" } });
      } catch {
        sendResponse({ data: { url: tab.url || "", title: tab.title || "", priceUsd: null, imageUrl: "" } });
      }
      return;
    }
    if (message?.type === "CLIP_TO_ARGOS") {
      try {
        const item = await clipToArgos(message.payload);
        sendResponse({ ok: true, item });
      } catch (err) {
        sendResponse({ ok: false, error: err?.message || "Clip failed" });
      }
      return;
    }
    sendResponse({ ok: false, error: "Unknown message type" });
  })();
  return true;
});

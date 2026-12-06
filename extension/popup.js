const ext = globalThis.browser ?? globalThis.chrome;
const DEFAULT_ORIGIN = "https://argos.awdball.com";

function $(id) {
  return document.getElementById(id);
}

function setStatus(msg, isError = false) {
  const el = $("status");
  el.textContent = msg;
  el.style.color = isError ? "#b42318" : "";
}

async function init() {
  const stored = await ext.storage.local.get(["argosOrigin", "apiToken"]);
  $("argos-origin").value = stored.argosOrigin || DEFAULT_ORIGIN;
  $("api-token").value = stored.apiToken || "";
  if (!stored.apiToken) {
    $("settings-panel").classList.remove("hidden");
  }

  $("toggle-settings").addEventListener("click", () => {
    $("settings-panel").classList.toggle("hidden");
  });

  $("item-wishlist").addEventListener("change", () => {
    $("wishlist-opts").classList.toggle("hidden", !$("item-wishlist").checked);
  });

  $("save-settings").addEventListener("click", async () => {
    const argosOrigin = $("argos-origin").value.trim().replace(/\/+$/, "") || DEFAULT_ORIGIN;
    const apiToken = $("api-token").value.trim();
    await ext.storage.local.set({ argosOrigin, apiToken });
    setStatus("Settings saved.");
    $("settings-panel").classList.add("hidden");
  });

  $("detect-tab").addEventListener("click", async () => {
    const origin = $("argos-origin").value.trim().replace(/\/+$/, "") || DEFAULT_ORIGIN;
    try {
      const resp = await fetch(`${origin}/api/extension/bootstrap`, { credentials: "include" });
      if (!resp.ok) throw new Error("Sign into Argos in a browser tab first, or paste your API token.");
      const data = await resp.json();
      if (!data.api_token) throw new Error("No API token returned.");
      $("api-token").value = data.api_token;
      await ext.storage.local.set({ argosOrigin: origin, apiToken: data.api_token });
      setStatus(`Connected as @${data.user?.username || "user"}.`);
      $("settings-panel").classList.add("hidden");
    } catch (err) {
      setStatus(err?.message || "Auto-connect failed.", true);
    }
  });

  const resp = await ext.runtime.sendMessage({ type: "EXTRACT_ACTIVE_TAB" });
  const meta = resp?.data || {};
  $("item-title").value = meta.title || "";
  $("item-url").value = meta.url || "";
  if (meta.priceUsd) {
    $("item-price").value = String(meta.priceUsd);
  }
  $("clip-form").dataset.imageUrl = meta.imageUrl || "";

  $("clip-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("submit-btn");
    btn.disabled = true;
    setStatus("Saving...");

    const isWishlisted = $("item-wishlist").checked;
    const priceVal = Number.parseFloat($("item-price").value);
    const payload = {
      url: $("item-url").value.trim(),
      title: $("item-title").value.trim(),
      price_usd: Number.isFinite(priceVal) && priceVal > 0 ? priceVal : null,
      image_url: $("clip-form").dataset.imageUrl || "",
      watch_mode: $("item-mode").value,
      is_hot: $("item-hot").checked,
      is_wishlisted: isWishlisted,
      wishlist_visibility: isWishlisted ? $("wishlist-vis").value : "private",
      wishlist_notes: isWishlisted ? $("wishlist-notes").value.trim() : "",
    };

    const result = await ext.runtime.sendMessage({ type: "CLIP_TO_ARGOS", payload });
    btn.disabled = false;
    if (result?.ok) {
      setStatus("Saved! Argos is researching prices in the background.");
    } else {
      setStatus(result?.error || "Failed to save.", true);
    }
  });
}

void init();

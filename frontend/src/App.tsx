import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { AdminView, applyArgosTheme, ProfileDialog } from "./components/AdminAndProfile";
import { InviteOnboardingView, ResetPasswordView, SignInView } from "./components/AuthViews";
import { DealFeedbackStrip } from "./components/DealFeedbackStrip";
import { HintButton } from "./components/HintButton";
import {
  PriceProvenanceTip,
  buildBaselineLines,
  buildBestObservedLines,
} from "./components/PriceProvenanceTip";
import { TargetPriceReasoning } from "./components/TargetPriceReasoning";
import { WatchDetailDialog } from "./components/WatchDetailDialog";
import { WishlistsView } from "./components/WishlistsView";
import { apiJson, formatMoney, formatRelativeTime, safeHref } from "./lib/api";
import type { AuthState, DashboardPayload, WatchItemView, WishlistVisibility } from "./types";

type PageKey = "watches" | "deals" | "wishlists" | "admin";

interface BootstrapData {
  authenticated?: boolean;
  require_auth?: boolean;
  user?: AuthState["user"];
  dashboard?: DashboardPayload;
}

function readBootstrap(): BootstrapData {
  try {
    const el = document.getElementById("argos-bootstrap");
    if (el?.textContent) return JSON.parse(el.textContent) as BootstrapData;
  } catch {
    // ignore malformed bootstrap
  }
  return {};
}

function routePathForPage(p: PageKey): string {
  if (p === "watches") return "/";
  return `/${p}`;
}

function pageFromLocation(): { page: PageKey; inviteToken?: string; resetToken?: string } {
  const path = window.location.pathname;
  if (path.startsWith("/invite/")) {
    return { page: "watches", inviteToken: path.slice("/invite/".length) };
  }
  if (path.startsWith("/reset/")) {
    return { page: "watches", resetToken: path.slice("/reset/".length) };
  }
  if (path.startsWith("/wishlists")) return { page: "wishlists" };
  if (path.startsWith("/deals")) return { page: "deals" };
  if (path.startsWith("/admin")) return { page: "admin" };
  return { page: "watches" };
}

export function App() {
  const initialBoot = useMemo(() => readBootstrap(), []);
  const loc = useMemo(() => pageFromLocation(), []);

  const [auth, setAuth] = useState<AuthState>({
    authenticated: Boolean(initialBoot.authenticated),
    require_auth: Boolean(initialBoot.require_auth),
    auth_method: "bootstrap",
    user: initialBoot.user || null,
    remaining_recovery_codes: 0,
  });
  const [dashboard, setDashboard] = useState<DashboardPayload | null>(initialBoot.dashboard || null);
  const [page, setPage] = useState<PageKey>(loc.page);
  const [inviteToken, setInviteToken] = useState<string | undefined>(loc.inviteToken);
  const [resetToken, setResetToken] = useState<string | undefined>(loc.resetToken);
  const [filterText, setFilterText] = useState("");
  const [ownerFilter, setOwnerFilter] = useState<"mine" | "all">("mine");
  const [recipientFilter, setRecipientFilter] = useState<"all" | "mine" | "gifts">("all");
  const [sortBy, setSortBy] = useState<"newest" | "deals" | "name">("newest");
  const [selectedItem, setSelectedItem] = useState<{ item: WatchItemView; wishlistReadOnly: boolean } | null>(null);
  const [profileOpen, setProfileOpen] = useState(false);
  const [toast, setToast] = useState("");
  const [toastFocusWithin, setToastFocusWithin] = useState(false);
  const toastRef = useRef<HTMLDivElement | null>(null);
  const [justAdded, setJustAdded] = useState<WatchItemView | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);

  // Quick Add state
  const [quickMode, setQuickMode] = useState<"deal" | "in_stock">("deal");
  const [quickInput, setQuickInput] = useState("");
  const [quickWatchUrl, setQuickWatchUrl] = useState("");
  const [quickStockName, setQuickStockName] = useState("");
  const [quickMaxPrice, setQuickMaxPrice] = useState("");
  const [quickHot, setQuickHot] = useState(false);
  const [quickWishlist, setQuickWishlist] = useState(false);
  const [quickWlVis, setQuickWlVis] = useState<WishlistVisibility>("circle");
  const [adding, setAdding] = useState(false);

  // Inline Locale setup state (when locale_configured is false)
  const [locPostal, setLocPostal] = useState("");
  const [locCity, setLocCity] = useState("");
  const [savingLocale, setSavingLocale] = useState(false);

  const notify = useCallback((msg: string) => {
    setToast(msg);
  }, []);

  useEffect(() => {
    const el = toastRef.current;
    if (el && "showPopover" in el) {
      try {
        if (toast && !el.matches(":popover-open")) el.showPopover();
        else if (!toast && el.matches(":popover-open")) el.hidePopover();
      } catch {
        // fallback when popover state unavailable
      }
    }
    if (!toast || toastFocusWithin) return;
    const t = setTimeout(() => setToast(""), 4800);
    return () => clearTimeout(t);
  }, [toast, toastFocusWithin]);

  const loadAll = useCallback(async () => {
    try {
      const authState = await apiJson<AuthState>("/api/auth/me");
      setAuth(authState);
      if (authState.authenticated || !authState.require_auth) {
        const dash = await apiJson<DashboardPayload>("/api/dashboard");
        setDashboard(dash);
        setRefreshTick((n) => n + 1);
      } else {
        setDashboard(null);
      }
    } catch {
      // auth check handles login fallback
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  useEffect(() => {
    const onStorage = (e: StorageEvent) => {
      if (e.key === "argos-theme") {
        applyArgosTheme(e.newValue || "system");
      }
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, []);

  useEffect(() => {
    if (!auth.authenticated && auth.require_auth) return;
    const es = new EventSource("/api/events");
    es.addEventListener("sync", () => {
      void loadAll();
    });
    return () => es.close();
  }, [auth.authenticated, auth.require_auth, loadAll]);

  // Sync aria-invalid after blur/input/invalid for assistive technologies
  useEffect(() => {
    const syncEl = (el: EventTarget | null) => {
      if (!(el instanceof HTMLInputElement || el instanceof HTMLSelectElement || el instanceof HTMLTextAreaElement)) {
        return;
      }
      const isInvalid = el.matches(":user-invalid");
      el.setAttribute("aria-invalid", isInvalid ? "true" : "false");
    };
    const onBlur = (e: Event) => syncEl(e.target);
    const onInvalid = (e: Event) => syncEl(e.target);
    const onInput = (e: Event) => {
      if (e.target instanceof HTMLElement && e.target.hasAttribute("aria-invalid")) {
        syncEl(e.target);
      }
    };
    document.addEventListener("blur", onBlur, true);
    document.addEventListener("invalid", onInvalid, true);
    document.addEventListener("input", onInput);
    return () => {
      document.removeEventListener("blur", onBlur, true);
      document.removeEventListener("invalid", onInvalid, true);
      document.removeEventListener("input", onInput);
    };
  }, []);

  function navigate(next: PageKey) {
    setPage(next);
    window.history.pushState({}, "", routePathForPage(next));
  }

  async function saveInlineLocale(e: FormEvent) {
    e.preventDefault();
    if (!auth.user || !locPostal.trim() || !locCity.trim()) return;
    setSavingLocale(true);
    try {
      let clSlug = locCity.split(",")[0].replace(/[^a-zA-Z]/g, "").toLowerCase();
      try {
        const info = await apiJson<{ suggested_slug: string }>(
          `/api/geo/lookup?postal=${encodeURIComponent(locPostal.trim())}`
        );
        if (info.suggested_slug) clSlug = info.suggested_slug;
      } catch {
        // fallback to derived slug
      }
      await apiJson(`/api/users/${auth.user.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          home_postal: locPostal.trim(),
          home_city: locCity.trim(),
          craigslist_site: clSlug,
          facebook_city_slug: clSlug,
        }),
      });
      notify("Local secondhand search area saved.");
      await loadAll();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Could not save location");
    } finally {
      setSavingLocale(false);
    }
  }

  async function handleQuickAdd(e: FormEvent) {
    e.preventDefault();
    const raw = quickInput.trim();
    if (!raw) return;
    const isUrl = /^https?:\/\//i.test(raw);
    const effectiveMode = quickMode === "in_stock" || isUrl ? "in_stock" : "deal";
    const resolvedWatchUrl = isUrl ? raw : quickWatchUrl.trim();
    setAdding(true);
    try {
      const created = await apiJson<WatchItemView>("/api/items/induct", {
        method: "POST",
        body: JSON.stringify({
          raw_request: raw,
          custom_name: quickStockName.trim() ? quickStockName.trim() : undefined,
          watch_mode: effectiveMode,
          watch_url: resolvedWatchUrl,
          max_price_usd: quickMaxPrice ? Number(quickMaxPrice) : undefined,
          is_hot: quickHot,
          auto_activate: true,
          async_research: true,
          is_wishlisted: quickWishlist,
          wishlist_visibility: quickWlVis,
        }),
      });
      setQuickInput("");
      setQuickWatchUrl("");
      setQuickStockName("");
      setQuickMaxPrice("");
      setQuickHot(false);
      setQuickWishlist(false);
      setJustAdded(created);
      notify(
        effectiveMode === "in_stock"
          ? `Added "${created.name}" to Availability Hunt.`
          : `Added "${created.name}". Researching prices in background.`
      );
      await loadAll();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Could not add watch item");
    } finally {
      setAdding(false);
    }
  }

  async function updateWishlistQuick(
    item: WatchItemView,
    nextWishlisted: boolean,
    nextVis?: WishlistVisibility
  ) {
    const resolvedVis: WishlistVisibility =
      nextVis ??
      (nextWishlisted && item.wishlist_visibility === "private"
        ? auth.user?.default_wishlist_visibility && auth.user.default_wishlist_visibility !== "private"
          ? auth.user.default_wishlist_visibility
          : "circle"
        : item.wishlist_visibility);

    setDashboard((prev) => {
      if (!prev) return prev;
      return {
        ...prev,
        items: prev.items.map((it) =>
          it.id === item.id
            ? { ...it, is_wishlisted: nextWishlisted, wishlist_visibility: resolvedVis }
            : it
        ),
      };
    });

    try {
      await apiJson(`/api/items/${item.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          is_wishlisted: nextWishlisted,
          wishlist_visibility: resolvedVis,
        }),
      });
      notify(
        nextWishlisted
          ? `Added "${item.name}" to wishlist (${resolvedVis.replace("_", " ")}).`
          : `Removed "${item.name}" from wishlist.`
      );
      void loadAll();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Could not update wishlist");
      void loadAll();
    }
  }

  async function toggleGiftRecipientQuick(item: WatchItemView, giftListId: number) {
    const currentIds = new Set<number>(
      item.gift_list_ids && item.gift_list_ids.length > 0
        ? item.gift_list_ids
        : item.gift_list_id
        ? [item.gift_list_id]
        : []
    );
    if (currentIds.has(giftListId)) {
      currentIds.delete(giftListId);
    } else {
      currentIds.add(giftListId);
    }
    const nextIds = Array.from(currentIds).sort((a, b) => a - b);
    try {
      await apiJson(`/api/items/${item.id}`, {
        method: "PATCH",
        body: JSON.stringify({ gift_list_ids: nextIds }),
      });
      notify(nextIds.length > 0 ? "Updated gift recipients." : "Moved back to personal watches.");
      await loadAll();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Failed to update gift recipients");
    }
  }

  async function handleListingFeedback(listingId: number, action: string) {
    // Only optimistically remove pruning/quiescing actions; "great_deal" confirms without hiding
    if (action !== "great_deal") {
      setDashboard((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          items: prev.items.map((it) => ({
            ...it,
            viable_secondhand_deals: it.viable_secondhand_deals.filter((d) => d.id !== listingId),
          })),
          all_secondhand_deals: prev.all_secondhand_deals.filter((d) => d.id !== listingId),
        };
      });
    }
    try {
      await apiJson(`/api/listings/${listingId}/feedback`, {
        method: "POST",
        body: JSON.stringify({ action }),
      });
      const label =
        action === "great_deal"
          ? "Confirmed as a great deal."
          : action === "expired"
          ? "Pruned listing as expired / sold."
          : `Saved feedback (${action.replace("_", " ")}).`;
      notify(label);
      void loadAll();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Feedback failed");
      void loadAll();
    }
  }

  async function logout() {
    await apiJson("/api/auth/logout", { method: "POST" });
    setDashboard(null);
    await loadAll();
  }

  if (inviteToken) {
    return (
      <InviteOnboardingView
        token={inviteToken}
        onComplete={() => {
          setInviteToken(undefined);
          window.history.replaceState({}, "", "/");
          void loadAll();
        }}
      />
    );
  }

  if (resetToken) {
    return (
      <ResetPasswordView
        token={resetToken}
        onComplete={() => {
          setResetToken(undefined);
          window.history.replaceState({}, "", "/");
          void loadAll();
        }}
      />
    );
  }

  if (!auth.authenticated && auth.require_auth) {
    return <SignInView onAuthenticated={() => void loadAll()} />;
  }

  const visibleItems = (dashboard?.items || [])
    .filter((it) => {
      if (ownerFilter === "mine" && auth.user && it.user_id !== auth.user.id) return false;
      const itemIsGift = Boolean((it.gift_list_ids && it.gift_list_ids.length > 0) || it.gift_list_id);
      if (recipientFilter === "mine" && itemIsGift) return false;
      if (recipientFilter === "gifts" && !itemIsGift) return false;
      if (filterText.trim()) {
        const q = filterText.trim().toLowerCase();
        return (
          it.name.toLowerCase().includes(q) ||
          it.category.toLowerCase().includes(q) ||
          it.raw_request.toLowerCase().includes(q)
        );
      }
      return true;
    })
    .sort((a, b) => {
      const aActive = a.research_status === "queued" || a.research_status === "researching" || a.id === justAdded?.id;
      const bActive = b.research_status === "queued" || b.research_status === "researching" || b.id === justAdded?.id;
      if (aActive !== bActive) return aActive ? -1 : 1;
      if (sortBy === "name") return a.name.localeCompare(b.name);
      if (sortBy === "deals") return b.viable_secondhand_deals.length - a.viable_secondhand_deals.length || b.id - a.id;
      return b.id - a.id;
    });

  const liveJustAdded = justAdded
    ? dashboard?.items.find((x) => x.id === justAdded.id) || justAdded
    : null;

  const activeSelected = selectedItem
    ? selectedItem.wishlistReadOnly
      ? selectedItem.item
      : dashboard?.items.find((x) => x.id === selectedItem.item.id) || selectedItem.item
    : null;

  return (
    <>
      <header className="site-header">
        <div className="header-inner">
          <a
            href="/"
            className="brand"
            onClick={(e) => {
              e.preventDefault();
              navigate("watches");
            }}
          >
            <span className="brand-mark">Argos</span>
            <span className="brand-sub">
              {auth.user ? `@${auth.user.username}` : "Deal & Wishlist Watch"}
            </span>
          </a>

          <nav className="nav-links" aria-label="Main">
            <button
              type="button"
              className="nav-btn"
              aria-current={page === "watches" ? "page" : undefined}
              onClick={() => navigate("watches")}
            >
              My Watches
            </button>
            <button
              type="button"
              className="nav-btn"
              aria-current={page === "deals" ? "page" : undefined}
              onClick={() => navigate("deals")}
            >
              Deals Feed
            </button>
            <button
              type="button"
              className="nav-btn"
              aria-current={page === "wishlists" ? "page" : undefined}
              onClick={() => navigate("wishlists")}
            >
              Wishlists
            </button>
            {auth.user?.is_admin ? (
              <button
                type="button"
                className="nav-btn"
                aria-current={page === "admin" ? "page" : undefined}
                onClick={() => navigate("admin")}
              >
                Admin
              </button>
            ) : null}
          </nav>

          <div className="header-actions">
            <button type="button" className="btn btn-sm" onClick={() => setProfileOpen(true)}>
              Account
            </button>
            {auth.auth_method === "cf_access" ? (
              <a href="/cdn-cgi/access/logout" className="btn btn-sm">
                Sign out (CF)
              </a>
            ) : auth.require_auth ? (
              <button type="button" className="btn btn-sm" onClick={() => void logout()}>
                Sign out
              </button>
            ) : null}
          </div>
        </div>
      </header>

      <main className="main-container">
        {auth.user && !auth.user.locale_configured ? (
          <section
            className="panel"
            aria-label="Required: Set your local secondhand search area"
            style={{ maxWidth: "560px", margin: "2rem auto", borderColor: "var(--accent)", padding: "1.35rem" }}
          >
            <h1 style={{ margin: "0 0 0.35rem", fontSize: "1.2rem" }}>
              Welcome! Set your search location first
            </h1>
            <p style={{ margin: "0 0 1rem", fontSize: "0.9rem", color: "var(--text-muted)" }}>
              Before adding watches, Argos needs your ZIP code and town/city so Craigslist and
              Facebook Marketplace search your local area instead of another region.
            </p>
            <form onSubmit={saveInlineLocale} className="quick-add-options" style={{ marginTop: 0 }}>
              <div className="inline-field">
                <label htmlFor="banner-postal">ZIP Code</label>
                <input
                  id="banner-postal"
                  type="text"
                  required
                  autoFocus
                  inputMode="numeric"
                  autoComplete="postal-code"
                  placeholder="e.g., 32766"
                  style={{ width: "120px" }}
                  value={locPostal}
                  onChange={(e) => {
                    const v = e.target.value;
                    setLocPostal(v);
                    if (/^\d{5}$/.test(v.trim())) {
                      apiJson<{ label: string }>(`/api/geo/lookup?postal=${v.trim()}`)
                        .then((info) => {
                          if (info.label) setLocCity(info.label);
                        })
                        .catch(() => {});
                    }
                  }}
                />
              </div>
              <div className="inline-field" style={{ flex: "1 1 200px" }}>
                <label htmlFor="banner-city">Town / City</label>
                <input
                  id="banner-city"
                  type="text"
                  required
                  placeholder="e.g., Oviedo, FL"
                  value={locCity}
                  onChange={(e) => setLocCity(e.target.value)}
                />
              </div>
              <button type="submit" className="btn btn-primary" disabled={savingLocale}>
                {savingLocale ? "Saving..." : "Save Location & Continue"}
              </button>
            </form>
          </section>
        ) : null}

        {(!auth.user || auth.user.locale_configured) && page === "watches" ? (
          <>
            <section className="panel quick-add-bar" aria-label="Add item to watch">
              <form onSubmit={handleQuickAdd}>
                <div className="quick-add-header">
                  <fieldset className="mode-switch">
                    <legend className="visually-hidden">Watch type</legend>
                    <label className={`mode-pill ${quickMode === "deal" ? "is-active" : ""}`}>
                      <input
                        type="radio"
                        name="watch_mode"
                        value="deal"
                        checked={quickMode === "deal"}
                        onChange={() => setQuickMode("deal")}
                      />
                      <span>Best Price (Deal Hunt)</span>
                    </label>
                    <button
                      type="button"
                      className="target-hint-icon mode-hint-btn"
                      aria-label="About Deal Hunt mode"
                      aria-expanded="false"
                      {...({
                        interestfor: "tip-mode-deal",
                        popovertarget: "tip-mode-deal",
                        popovertargetaction: "show",
                      } as Record<string, string>)}
                    >
                      ?
                    </button>
                    <div
                      id="tip-mode-deal"
                      role="tooltip"
                      {...({ popover: "hint" } as Record<string, string>)}
                      className="action-tip"
                    >
                      For abundantly available items: search marketplaces, retailers, and local listings and alert only when landed price is at or below your target.
                    </div>

                    <label className={`mode-pill ${quickMode === "in_stock" ? "is-active" : ""}`}>
                      <input
                        type="radio"
                        name="watch_mode"
                        value="in_stock"
                        checked={quickMode === "in_stock"}
                        onChange={() => setQuickMode("in_stock")}
                      />
                      <span>Back in Stock (Availability)</span>
                    </label>
                    <button
                      type="button"
                      className="target-hint-icon mode-hint-btn"
                      aria-label="About Availability Hunt mode"
                      aria-expanded="false"
                      {...({
                        interestfor: "tip-mode-stock",
                        popovertarget: "tip-mode-stock",
                        popovertargetaction: "show",
                      } as Record<string, string>)}
                    >
                      ?
                    </button>
                    <div
                      id="tip-mode-stock"
                      role="tooltip"
                      {...({ popover: "hint" } as Record<string, string>)}
                      className="action-tip"
                    >
                      For hard-to-find or sold-out items: search all retailers &amp; marketplaces (plus an optional direct URL) and alert whenever stock is available for purchase (at any price, or up to your optional Max Price Cap).
                    </div>
                  </fieldset>
                  <span id="qa-mode-help" className="quick-add-help">
                    {quickMode === "in_stock"
                      ? "Enter a product name or URL — alerts as soon as any matching retailer or the direct URL has stock available."
                      : "Describe the product & model number — or switch to Availability Hunt to alert whenever stock is found."}
                  </span>
                </div>

                <div className="quick-add-row">
                  <div className="quick-add-input-wrap">
                    <label htmlFor="qa-input" className="quick-add-label">
                      Product Name, Model, or Direct URL
                    </label>
                    <input
                      id="qa-input"
                      name="raw_request"
                      type="text"
                      enterKeyHint="done"
                      aria-describedby="qa-mode-help"
                      placeholder={
                        quickMode === "in_stock"
                          ? "e.g. NeeDoh Dream Drop, or paste https:// product URL"
                          : "e.g. Milwaukee M18 Fuel blower 3017-20, or paste https:// URL for stock check"
                      }
                      value={quickInput}
                      onChange={(e) => {
                        const val = e.target.value;
                        setQuickInput(val);
                        if (quickMode === "deal" && /^https?:\/\//i.test(val.trim())) {
                          setQuickMode("in_stock");
                        }
                      }}
                      required
                    />
                  </div>
                  <HintButton
                    type="submit"
                    className="btn btn-primary"
                    style={{ alignSelf: "end" }}
                    disabled={adding}
                    hint={
                      quickMode === "in_stock"
                        ? "Search retailers, marketplaces, and optional direct URL for any available stock."
                        : "Research retail prices, targets, and start scanning marketplaces."
                    }
                  >
                    {adding
                      ? "Adding..."
                      : quickMode === "in_stock"
                      ? "Watch Availability"
                      : "Add Watch"}
                  </HintButton>
                </div>

                <div className="quick-add-options">
                  <div className="inline-field">
                    <label htmlFor="qa-max">
                      {quickMode === "in_stock" ? "Max Price Cap ($)" : "Target Price ($)"}
                    </label>
                    <button
                      type="button"
                      className="target-hint-icon mode-hint-btn"
                      aria-label="How Target Price works"
                      aria-expanded="false"
                      {...({
                        interestfor: "tip-deal-target",
                        popovertarget: "tip-deal-target",
                        popovertargetaction: "show",
                      } as Record<string, string>)}
                    >
                      ?
                    </button>
                    <div
                      id="tip-deal-target"
                      role="tooltip"
                      {...({ popover: "hint" } as Record<string, string>)}
                      className="action-tip"
                    >
                      {quickMode === "in_stock"
                        ? "Optional anti-scalper ceiling — leave blank to alert at any price when in stock, or set a maximum dollar amount you are willing to pay."
                        : "Optional — leave blank for Auto. Argos validates the exact model, samples live retail prices, checks sold comps & local listings, and sets New/Used deal targets dynamically. Enter your own dollar cap here to override AI research."}
                    </div>
                    <input
                      id="qa-max"
                      type="number"
                      step="0.01"
                      min="1"
                      placeholder={quickMode === "in_stock" ? "Any price" : "Auto"}
                      style={{ width: "96px" }}
                      value={quickMaxPrice}
                      onChange={(e) => setQuickMaxPrice(e.target.value)}
                    />
                  </div>
                  {!/^https?:\/\//i.test(quickInput.trim()) ? (
                    <div className="inline-field">
                      <label htmlFor="qa-stock-url">Direct Stock URL (opt)</label>
                      <input
                        id="qa-stock-url"
                        name="watch_url"
                        type="url"
                        autoCorrect="off"
                        autoCapitalize="none"
                        spellCheck={false}
                        placeholder="https://..."
                        style={{ width: "180px" }}
                        value={quickWatchUrl}
                        onChange={(e) => setQuickWatchUrl(e.target.value)}
                      />
                    </div>
                  ) : (
                    <div className="inline-field">
                      <label htmlFor="qa-stock-name">Item Name</label>
                      <input
                        id="qa-stock-name"
                        name="custom_name"
                        type="text"
                        placeholder="Auto-detected"
                        style={{ width: "170px" }}
                        value={quickStockName}
                        onChange={(e) => setQuickStockName(e.target.value)}
                      />
                    </div>
                  )}
                  <label className="checkbox-row">
                    <input type="checkbox" checked={quickHot} onChange={(e) => setQuickHot(e.target.checked)} />
                    Hot priority
                  </label>
                  <label className="checkbox-row">
                    <input
                      type="checkbox"
                      checked={quickWishlist}
                      onChange={(e) => setQuickWishlist(e.target.checked)}
                    />
                    Add to Wishlist
                  </label>
                  {quickWishlist ? (
                    <div className="inline-field">
                      <label htmlFor="qa-vis">Share with</label>
                      <select
                        id="qa-vis"
                        value={quickWlVis}
                        onChange={(e) => setQuickWlVis(e.target.value as WishlistVisibility)}
                      >
                        <option value="circle">My Circle</option>
                        <option value="all_users">Everyone</option>
                        <option value="private">Private</option>
                      </select>
                    </div>
                  ) : null}
                </div>
              </form>

              {liveJustAdded ? (
                <div className="inline-confirm" role="status">
                  <div>
                    <strong>Added &ldquo;{liveJustAdded.name}&rdquo;</strong>
                    <span style={{ color: "var(--text-muted)", marginLeft: "0.5rem" }}>
                      {liveJustAdded.research_status === "ready"
                        ? "Research complete — shown at top of your watchlist."
                        : liveJustAdded.research_status === "failed"
                        ? `Research hit an error: ${liveJustAdded.research_error || "check details"}`
                        : "Researching prices & retailers in background..."}
                    </span>
                  </div>
                  <div style={{ display: "flex", gap: "0.4rem" }}>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => setSelectedItem({ item: liveJustAdded, wishlistReadOnly: false })}
                    >
                      Inspect
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => setJustAdded(null)}
                    >
                      Dismiss
                    </button>
                  </div>
                </div>
              ) : null}
            </section>

            <div className="toolbar">
              <search>
                <input
                  type="search"
                  aria-label="Filter watches"
                  placeholder="Filter watches..."
                  value={filterText}
                  onChange={(e) => setFilterText(e.target.value)}
                  style={{ minHeight: "38px", width: "min(280px, 100%)" }}
                />
              </search>

              <div className="toolbar-group">
                <div className="inline-field">
                  <label htmlFor="watch-sort">Sort:</label>
                  <select
                    id="watch-sort"
                    value={sortBy}
                    onChange={(e) => setSortBy(e.target.value as "newest" | "deals" | "name")}
                  >
                    <option value="newest">Newest first</option>
                    <option value="deals">Most deals</option>
                    <option value="name">Name (A–Z)</option>
                  </select>
                </div>
                {(dashboard?.gift_lists?.length || 0) > 0 ? (
                  <div className="inline-field">
                    <label htmlFor="recipient-scope">For:</label>
                    <select
                      id="recipient-scope"
                      value={recipientFilter}
                      onChange={(e) => setRecipientFilter(e.target.value as "all" | "mine" | "gifts")}
                    >
                      <option value="all">All</option>
                      <option value="mine">For Me</option>
                      <option value="gifts">Gifts for Others</option>
                    </select>
                  </div>
                ) : null}
                {(dashboard?.users.length || 0) > 1 ? (
                  <div className="inline-field">
                    <label htmlFor="owner-scope">Scope:</label>
                    <select
                      id="owner-scope"
                      value={ownerFilter}
                      onChange={(e) => setOwnerFilter(e.target.value as "mine" | "all")}
                    >
                      <option value="mine">My Watches</option>
                      <option value="all">All Family Watches</option>
                    </select>
                  </div>
                ) : null}
                <span style={{ fontSize: "0.85rem", color: "var(--text-muted)" }}>
                  {visibleItems.length} watch{visibleItems.length === 1 ? "" : "es"}
                </span>
              </div>
            </div>

            {visibleItems.length === 0 ? (
              <div className="panel">
                <p style={{ margin: 0, color: "var(--text-muted)" }}>
                  No watches match this filter. Paste a URL or type an item above to start monitoring.
                </p>
              </div>
            ) : (
              <div className="watch-grid">
                {visibleItems.map((item, idx) => {
                  const topDeal = item.viable_secondhand_deals[0];
                  const topDealHref = topDeal ? safeHref(topDeal.url) : undefined;
                  const stockHref = item.watch_mode === "in_stock" ? safeHref(item.watch_url) : undefined;
                  const isHighlighted = item.id === liveJustAdded?.id;
                  const itemGlIds =
                    item.gift_list_ids && item.gift_list_ids.length > 0
                      ? item.gift_list_ids
                      : item.gift_list_id
                      ? [item.gift_list_id]
                      : [];
                  const isGift = itemGlIds.length > 0;
                  return (
                    <article
                      key={item.id}
                      className={`watch-card${isHighlighted ? " watch-card-recent" : ""}${
                        isGift ? " watch-card--gift" : ""
                      }`}
                    >
                      <div className="watch-card-top">
                        <img
                          src={item.image_endpoint}
                          alt=""
                          className="watch-thumb"
                          fetchPriority={idx < 2 ? "high" : undefined}
                          loading={idx < 2 ? undefined : "lazy"}
                        />
                        <div>
                          <h2 className="watch-title">
                            <button
                              type="button"
                              onClick={() => setSelectedItem({ item, wishlistReadOnly: false })}
                            >
                              {item.name}
                            </button>
                          </h2>
                          <div className="badge-row">
                            {item.research_status !== "ready" ? (
                              <span className="badge badge-accent">
                                {item.research_status === "failed" ? "Research failed" : "Researching..."}
                              </span>
                            ) : null}
                            {item.is_hot ? <span className="badge badge-accent">Hot</span> : null}
                            {item.watch_mode === "wishlist_only" ? (
                              <span className="badge badge-gift">Wishlist Link</span>
                            ) : null}
                            {item.watch_mode === "in_stock" ? (
                              <span
                                className={`badge ${
                                  item.last_stock_state === "in_stock" ? "badge-teal" : ""
                                }`}
                              >
                                {item.last_stock_state === "in_stock"
                                  ? "In Stock"
                                  : item.last_stock_state === "out_of_stock"
                                  ? "Out of Stock"
                                  : "Stock Watch"}
                              </span>
                            ) : null}
                            {item.is_wishlisted && !isGift ? <span className="badge">Wishlist</span> : null}
                            {isGift ? (
                              <span className="badge badge-gift">
                                Gift: {item.gift_recipient_name || item.gift_list_name || "Other"}
                              </span>
                            ) : null}
                          </div>
                        </div>
                      </div>

                      <div className="price-strip">
                        <div>
                          <span className="price-cell-label">Retail Baseline</span>
                          <PriceProvenanceTip
                            valueText={formatMoney(item.retail_baseline_usd)}
                            title="Where Retail Baseline Came From"
                            ariaLabel={`Retail baseline ${formatMoney(item.retail_baseline_usd)} — show source`}
                            lines={buildBaselineLines(item)}
                          />
                        </div>
                        <div>
                          <span className="price-cell-label">Best Observed</span>
                          <PriceProvenanceTip
                            valueText={formatMoney(item.best_retail?.price_usd ?? topDeal?.landed_cost_usd)}
                            title="Where Best Observed Price Came From"
                            ariaLabel={`Best observed price ${formatMoney(item.best_retail?.price_usd ?? topDeal?.landed_cost_usd)} — show source`}
                            lines={buildBestObservedLines(item, topDeal)}
                          />
                        </div>
                        <div>
                          <span className="price-cell-label">Target</span>
                          <TargetPriceReasoning item={item} />
                        </div>
                      </div>

                      <div className="watch-card-body">
                        {item.watch_mode === "in_stock" && stockHref ? (
                          <div className="deal-preview">
                            <div className="deal-preview-head">
                              <span>Product page monitor</span>
                              <a href={stockHref} target="_blank" rel="noreferrer noopener">
                                Open page &rarr;
                              </a>
                            </div>
                          </div>
                        ) : null}

                        {topDeal ? (
                          <div className="deal-preview">
                            <div className="deal-preview-head">
                              <span>
                                {topDeal.provider_display || topDeal.provider}
                                {topDeal.meets_target ? " · At target" : ""}
                                {topDeal.verification_status === "verified_live"
                                  ? ` · Verified ${formatRelativeTime(topDeal.last_verified_at || topDeal.last_seen_at)}`
                                  : ""}
                              </span>
                              <strong className="num">
                                {formatMoney(topDeal.landed_cost_usd)}
                                {topDeal.shipping_usd > 0 ? ` (+$${topDeal.shipping_usd.toFixed(0)} ship)` : ""}
                              </strong>
                            </div>
                            {topDealHref ? (
                              <a href={topDealHref} target="_blank" rel="noreferrer noopener">
                                {topDeal.title}
                              </a>
                            ) : (
                              <span>{topDeal.title}</span>
                            )}
                            {topDeal.score_breakdown?.spec_note || topDeal.deal_reason ? (
                              <div style={{ fontSize: "0.75rem", color: "var(--text-muted)", marginTop: "0.2rem" }}>
                                {topDeal.score_breakdown?.spec_note || topDeal.deal_reason}
                              </div>
                            ) : null}
                            <DealFeedbackStrip
                              listingId={topDeal.id}
                              compact
                              onFeedback={handleListingFeedback}
                            />
                          </div>
                        ) : (
                          <span style={{ color: "var(--text-muted)", fontSize: "0.83rem" }}>
                            {item.watch_mode === "wishlist_only"
                              ? item.wishlist_notes || "Static wishlist link (no price scraping)"
                              : item.research_status === "ready"
                              ? `Watching ${item.retailer_matrix.length} retailer benchmark${
                                  item.retailer_matrix.length === 1 ? "" : "s"
                                }`
                              : item.induction_summary}
                          </span>
                        )}
                        {item.structured_spec &&
                        (item.structured_spec.brand ||
                          item.structured_spec.kit_geometry ||
                          item.structured_spec.must_be_genuine ||
                          (item.structured_spec.excludes && item.structured_spec.excludes.length > 0)) ? (
                          <div className="badge-row" style={{ marginTop: "0.45rem" }}>
                            {item.structured_spec.brand ? (
                              <span className="badge">Brand: {item.structured_spec.brand}</span>
                            ) : null}
                            {item.structured_spec.kit_geometry ? (
                              <span className="badge">Kit: {item.structured_spec.kit_geometry}</span>
                            ) : null}
                            {item.structured_spec.must_be_genuine ? (
                              <span className="badge badge-teal">Genuine Only</span>
                            ) : null}
                            {item.structured_spec.excludes && item.structured_spec.excludes.length > 0 ? (
                              <span className="badge">
                                Excludes {item.structured_spec.excludes.length} term
                                {item.structured_spec.excludes.length === 1 ? "" : "s"}
                              </span>
                            ) : null}
                          </div>
                        ) : null}
                      </div>

                      <div className="watch-card-actions">
                        {!auth.user || item.user_id === auth.user.id ? (
                          <div className="card-wl-controls">
                            {!isGift ? (
                              <label className="checkbox-row">
                                <input
                                  type="checkbox"
                                  checked={item.is_wishlisted}
                                  onChange={(e) => void updateWishlistQuick(item, e.target.checked)}
                                />
                                Wishlist
                              </label>
                            ) : null}
                            {item.is_wishlisted && !isGift ? (
                              <select
                                className="card-wl-vis"
                                aria-label={`Wishlist visibility for ${item.name}`}
                                value={item.wishlist_visibility}
                                onChange={(e) =>
                                  void updateWishlistQuick(
                                    item,
                                    true,
                                    e.target.value as WishlistVisibility
                                  )
                                }
                              >
                                <option value="circle">My Circle</option>
                                <option value="all_users">Everyone</option>
                                <option value="selected_users">Selected</option>
                                <option value="private">Private</option>
                              </select>
                            ) : null}
                            {(dashboard?.gift_lists || []).filter((gl) => !gl.is_unified).length > 0 ? (
                              <div style={{ display: "flex", flexWrap: "wrap", gap: "0.25rem" }}>
                                {(dashboard?.gift_lists || [])
                                  .filter((gl) => !gl.is_unified)
                                  .map((gl) => {
                                    const active = itemGlIds.includes(gl.id);
                                    return (
                                      <button
                                        key={gl.id}
                                        type="button"
                                        className={`btn btn-sm ${active ? "badge-gift" : ""}`}
                                        aria-pressed={active}
                                        onClick={() => void toggleGiftRecipientQuick(item, gl.id)}
                                      >
                                        {active ? `✓ ${gl.recipient_name}` : gl.recipient_name}
                                      </button>
                                    );
                                  })}
                              </div>
                            ) : null}
                          </div>
                        ) : (
                          <span style={{ fontSize: "0.8rem", color: "var(--text-muted)" }}>
                            @{item.owner?.username || "member"}
                          </span>
                        )}
                        <HintButton
                          className="btn btn-sm"
                          hint="Open retailer price table, active deal candidates, scan cadence, and watch settings."
                          onClick={() => setSelectedItem({ item, wishlistReadOnly: false })}
                        >
                          Inspect ({item.viable_secondhand_deals.length})
                        </HintButton>
                      </div>
                    </article>
                  );
                })}
              </div>
            )}
          </>
        ) : null}

        {(!auth.user || auth.user.locale_configured) && page === "deals" && dashboard ? (() => {
          const myWatchIds = new Set(
            dashboard.items.filter((it) => !auth.user || it.user_id === auth.user.id).map((it) => it.id)
          );
          const myDeals = dashboard.all_secondhand_deals.filter((d) => myWatchIds.has(d.watch_item_id));
          return (
          <section>
            <h1 style={{ fontSize: "1.25rem", marginTop: 0 }}>Best Active Deals Across Watches</h1>
            {myDeals.length === 0 ? (
              <div className="panel">No active deals right now.</div>
            ) : (
              <div className="watch-grid">
                {myDeals.map((deal) => {
                  const href = safeHref(deal.url);
                  return (
                    <article key={deal.id} className="watch-card">
                      <div className="watch-card-body" style={{ borderBlockStart: "none" }}>
                        <div className="deal-preview-head">
                          <span className="badge">{deal.provider_display || deal.provider}</span>
                          <strong className="num" style={{ fontSize: "1.05rem" }}>
                            {formatMoney(deal.landed_cost_usd)}
                          </strong>
                        </div>
                        <div>
                          <div style={{ fontSize: "0.8rem", color: "var(--text-muted)" }}>{deal.watch_name}</div>
                          {href ? (
                            <a href={href} target="_blank" rel="noreferrer noopener" style={{ fontWeight: 600 }}>
                              {deal.title}
                            </a>
                          ) : (
                            <strong>{deal.title}</strong>
                          )}
                        </div>
                        <DealFeedbackStrip
                          listingId={deal.id}
                          onFeedback={handleListingFeedback}
                        />
                      </div>
                    </article>
                  );
                })}
              </div>
            )}
          </section>
          );
        })() : null}

        {(!auth.user || auth.user.locale_configured) && page === "wishlists" ? (
          <WishlistsView
            refreshSignal={refreshTick}
            notify={notify}
            onOpenItem={(item) =>
              setSelectedItem({
                item,
                wishlistReadOnly: Boolean(auth.user && item.user_id !== auth.user.id),
              })
            }
          />
        ) : null}

        {(!auth.user || auth.user.locale_configured) && page === "admin" && auth.user?.is_admin && dashboard ? (
          <AdminView dashboard={dashboard} onRefresh={() => void loadAll()} notify={notify} />
        ) : null}
      </main>

      <WatchDetailDialog
        item={activeSelected}
        users={dashboard?.users || []}
        giftLists={dashboard?.gift_lists || []}
        currentUserId={auth.user?.id}
        readOnlyWishlistMode={Boolean(selectedItem?.wishlistReadOnly)}
        onClose={() => setSelectedItem(null)}
        onUpdated={() => void loadAll()}
        onListingFeedback={handleListingFeedback}
        notify={notify}
      />

      <ProfileDialog
        open={profileOpen}
        auth={auth}
        onClose={() => setProfileOpen(false)}
        onSaved={() => void loadAll()}
        notify={notify}
      />

      <div aria-live="polite" className="visually-hidden">
        {toast}
      </div>
      <div role="region" aria-label="Notifications" className="toast-region">
        <div
          ref={toastRef}
          {...({ popover: "manual" } as Record<string, string>)}
          className="toast-banner"
          hidden={!toast}
          onFocus={() => setToastFocusWithin(true)}
          onBlur={() => setToastFocusWithin(false)}
        >
          <span>{toast}</span>
          <button
            type="button"
            className="btn btn-sm"
            aria-label="Close notification"
            onClick={() => setToast("")}
          >
            Dismiss
          </button>
        </div>
      </div>
    </>
  );
}

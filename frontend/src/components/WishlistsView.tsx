import { useEffect, useState } from "react";
import { apiJson, formatMoney, safeHref } from "../lib/api";
import type { GiftListSummary, WatchItemView, WishlistPayload, WishlistVisibility } from "../types";
import { HintButton } from "./HintButton";
import {
  PriceProvenanceTip,
  buildBaselineLines,
  buildBestObservedLines,
} from "./PriceProvenanceTip";
import { TargetPriceReasoning } from "./TargetPriceReasoning";

interface WishlistsViewProps {
  onOpenItem: (item: WatchItemView) => void;
  notify: (msg: string) => void;
  refreshSignal: number;
}

export function WishlistsView({ onOpenItem, notify, refreshSignal }: WishlistsViewProps) {
  const [tab, setTab] = useState<"shared" | "mine" | "gifts">("shared");
  const [data, setData] = useState<WishlistPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [defaultVis, setDefaultVis] = useState<WishlistVisibility>("private");
  const [circleIds, setCircleIds] = useState<number[]>([]);
  const [savingCircle, setSavingCircle] = useState(false);
  const [savingPublic, setSavingPublic] = useState(false);
  const [newGiftName, setNewGiftName] = useState("");
  const [newGiftRecipient, setNewGiftRecipient] = useState("");
  const [newGiftUnified, setNewGiftUnified] = useState(false);
  const [creatingGift, setCreatingGift] = useState(false);
  const [customTitle, setCustomTitle] = useState("");
  const [customUrl, setCustomUrl] = useState("");
  const [customNotes, setCustomNotes] = useState("");
  const [customAmount, setCustomAmount] = useState("");
  const [customListIds, setCustomListIds] = useState<number[]>([]);
  const [addingCustom, setAddingCustom] = useState(false);

  async function loadWishlists() {
    try {
      const payload = await apiJson<WishlistPayload>("/api/wishlists");
      setData(payload);
      setDefaultVis(payload.default_wishlist_visibility);
      setCircleIds(payload.circle_viewer_ids);
    } catch (err) {
      notify(err instanceof Error ? err.message : "Failed to load wishlists");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void loadWishlists();
  }, [refreshSignal]);

  async function toggleClaim(item: WatchItemView) {
    const claimedByMe = item.claim?.claimed_by_me;
    try {
      if (claimedByMe) {
        await apiJson(`/api/wishlists/items/${item.id}/claim`, { method: "DELETE" });
        notify(`Removed claim for "${item.name}".`);
      } else {
        await apiJson(`/api/wishlists/items/${item.id}/claim`, {
          method: "POST",
          body: JSON.stringify({ note: "" }),
        });
        notify(`Marked "${item.name}" as Already claimed.`);
      }
      await loadWishlists();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Could not update gift claim");
    }
  }

  async function saveCircle() {
    setSavingCircle(true);
    try {
      await apiJson("/api/wishlists/circle", {
        method: "PUT",
        body: JSON.stringify({
          default_wishlist_visibility: defaultVis,
          viewer_ids: circleIds,
        }),
      });
      notify("Wishlist sharing settings updated.");
      await loadWishlists();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Failed to save wishlist settings");
    } finally {
      setSavingCircle(false);
    }
  }

  async function createGiftList() {
    const name = newGiftName.trim();
    const recipient = newGiftRecipient.trim() || name;
    if (!name) return;
    setCreatingGift(true);
    try {
      await apiJson<GiftListSummary>("/api/gift-lists", {
        method: "POST",
        body: JSON.stringify({
          name,
          recipient_name: recipient,
          allow_claim: true,
          is_unified: newGiftUnified,
        }),
      });
      setNewGiftName("");
      setNewGiftRecipient("");
      setNewGiftUnified(false);
      notify(`Created secret gift list "${name}" for ${recipient}.`);
      await loadWishlists();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Failed to create gift list");
    } finally {
      setCreatingGift(false);
    }
  }

  async function updateGiftList(
    gl: GiftListSummary,
    patch: { allow_claim?: boolean; regenerate_token?: boolean; collaborator_user_ids?: number[] }
  ) {
    try {
      await apiJson(`/api/gift-lists/${gl.id}`, {
        method: "PATCH",
        body: JSON.stringify(patch),
      });
      notify(patch.regenerate_token ? `Regenerated share link for "${gl.name}".` : `Updated "${gl.name}".`);
      await loadWishlists();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Failed to update gift list");
    }
  }

  async function removeGiftList(gl: GiftListSummary) {
    try {
      await apiJson(`/api/gift-lists/${gl.id}`, { method: "DELETE" });
      notify(`Deleted gift list "${gl.name}".`);
      await loadWishlists();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Failed to delete gift list");
    }
  }

  async function addCustomWishlistLink() {
    const title = customTitle.trim();
    const url = customUrl.trim();
    if (!title) return;
    setAddingCustom(true);
    try {
      await apiJson("/api/items/induct", {
        method: "POST",
        body: JSON.stringify({
          raw_request: title,
          custom_name: title,
          watch_mode: "wishlist_only",
          pinned_url: url,
          watch_url: url,
          wishlist_notes: customNotes.trim(),
          max_price_usd: customAmount ? Number(customAmount) : undefined,
          is_wishlisted: customListIds.length === 0,
          wishlist_visibility: customListIds.length === 0 ? defaultVis : "private",
          gift_list_ids: customListIds,
          auto_activate: true,
        }),
      });
      setCustomTitle("");
      setCustomUrl("");
      setCustomNotes("");
      setCustomAmount("");
      setCustomListIds([]);
      notify(`Added "${title}" to wishlist.`);
      await loadWishlists();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Failed to add custom wishlist link");
    } finally {
      setAddingCustom(false);
    }
  }

  async function updatePublicShare(opts: { enabled: boolean; rotate?: boolean; allow_claim?: boolean }) {
    setSavingPublic(true);
    try {
      await apiJson("/api/wishlists/public-share", {
        method: "POST",
        body: JSON.stringify(opts),
      });
      notify(
        !opts.enabled
          ? "Public wishlist link disabled."
          : opts.rotate
            ? "Generated a new public wishlist link (old link revoked)."
            : "Public wishlist link updated."
      );
      await loadWishlists();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Could not update public share link");
    } finally {
      setSavingPublic(false);
    }
  }

  function toggleCircleMember(uid: number) {
    setCircleIds((prev) => (prev.includes(uid) ? prev.filter((x) => x !== uid) : [...prev, uid]));
  }

  return (
    <section>
      <div className="tablist" role="tablist" aria-label="Wishlist sections">
        <button
          type="button"
          role="tab"
          id="tab-shared-wishlists"
          aria-selected={tab === "shared"}
          onClick={() => setTab("shared")}
        >
          Shared With Me ({data?.shared.reduce((acc, g) => acc + g.items.length, 0) ?? 0})
        </button>
        <button
          type="button"
          role="tab"
          id="tab-my-wishlist"
          aria-selected={tab === "mine"}
          onClick={() => setTab("mine")}
        >
          My Wishlist ({data?.mine.length ?? 0})
        </button>
        <button
          type="button"
          role="tab"
          id="tab-gift-lists"
          aria-selected={tab === "gifts"}
          onClick={() => setTab("gifts")}
        >
          Gift Lists ({data?.gift_lists?.length ?? 0})
        </button>
      </div>

      <div role="tabpanel" aria-labelledby="tab-shared-wishlists" hidden={tab !== "shared"}>
        {loading ? (
          <p style={{ color: "var(--text-muted)" }}>Loading shared wishlists...</p>
        ) : !data?.shared.length ? (
          <div className="panel">
            <p style={{ margin: 0, color: "var(--text-muted)" }}>
              No friends or family have shared wishlist items with you yet.
            </p>
          </div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: "1.5rem" }}>
            {data.shared.map((group) => (
              <div key={group.owner.id}>
                <h2 style={{ fontSize: "1.1rem", marginBottom: "0.75rem" }}>
                  {group.owner.display_name}&apos;s Wishlist
                </h2>
                <div className="watch-grid">
                  {group.items.map((item) => {
                    const isClaimed = Boolean(item.claim?.is_claimed);
                    const claimedByMe = Boolean(item.claim?.claimed_by_me);
                    const safeRetailRows = (item.retailer_matrix || []).filter((r) => Boolean(safeHref(r.url)));
                    const primaryHref = safeHref(item.pinned_url || item.best_retail?.url || safeRetailRows[0]?.url || item.watch_url);
                    const primaryName = item.best_retail?.name || safeRetailRows[0]?.name || "Retailer";
                    const primaryPrice = item.best_retail?.price_usd ?? safeRetailRows[0]?.price_usd;
                    return (
                      <article key={item.id} className="watch-card">
                        <div className="watch-card-top">
                          <img
                            src={item.image_endpoint}
                            alt=""
                            className="watch-thumb"
                            loading="lazy"
                          />
                          <div>
                            <h3 className="watch-title">
                              <button type="button" onClick={() => onOpenItem(item)}>
                                {item.name}
                              </button>
                            </h3>
                            <div className="badge-row">
                              <span className={`badge ${isClaimed ? "badge-accent" : "badge-teal"}`}>
                                {isClaimed ? "Already claimed" : "Available"}
                              </span>
                              {item.watch_mode === "in_stock" ? (
                                <span className="badge">
                                  Stock: {item.last_stock_state.replace("_", " ")}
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
                              lines={buildBaselineLines(item)}
                            />
                          </div>
                          <div>
                            <span className="price-cell-label">Best Observed</span>
                            <PriceProvenanceTip
                              valueText={formatMoney(
                                item.best_retail?.price_usd ?? item.best_secondhand?.landed_cost_usd
                              )}
                              title="Where Best Observed Price Came From"
                              lines={buildBestObservedLines(item)}
                            />
                          </div>
                          <div>
                            <span className="price-cell-label">Target</span>
                            <TargetPriceReasoning item={item} />
                          </div>
                        </div>

                        <div className="watch-card-body">
                          {item.wishlist_notes ? (
                            <p style={{ margin: 0 }}>{item.wishlist_notes}</p>
                          ) : null}

                          {primaryHref ? (
                            <div className="deal-preview">
                              <div className="deal-preview-head">
                                <span>Best retailer: {primaryName}</span>
                                <strong className="num">
                                  {primaryPrice !== null && primaryPrice !== undefined
                                    ? formatMoney(primaryPrice)
                                    : "Store"}
                                </strong>
                              </div>
                              <a href={primaryHref} target="_blank" rel="noreferrer noopener">
                                Open at {primaryName} &rarr;
                              </a>
                              {safeRetailRows.length > 1 ? (
                                <details className="alt-retailers">
                                  <summary>Choose retailer ({safeRetailRows.length})</summary>
                                  <ul className="alt-list">
                                    {safeRetailRows.slice(0, 6).map((row) => {
                                      const rUrl = safeHref(row.url);
                                      if (!rUrl) return null;
                                      return (
                                        <li key={row.domain}>
                                          <a href={rUrl} target="_blank" rel="noreferrer noopener">
                                            <span>{row.name}</span>
                                            <span className="num">
                                              {row.price_usd !== null && row.price_usd !== undefined
                                                ? formatMoney(row.price_usd)
                                                : row.status_label || "Store"}{" "}
                                              &rarr;
                                            </span>
                                          </a>
                                        </li>
                                      );
                                    })}
                                  </ul>
                                </details>
                              ) : null}
                            </div>
                          ) : null}

                          {item.viable_secondhand_deals.slice(0, 1).map((deal) => {
                            const href = safeHref(deal.url);
                            return (
                              <div key={deal.id} className="deal-preview">
                                <div className="deal-preview-head">
                                  <span>{deal.provider_display || deal.provider}</span>
                                  <strong className="num">{formatMoney(deal.landed_cost_usd)}</strong>
                                </div>
                                <span style={{ color: "var(--text-muted)" }}>{deal.title}</span>
                                {href ? (
                                  <a href={href} target="_blank" rel="noreferrer noopener">
                                    Open deal &rarr;
                                  </a>
                                ) : null}
                              </div>
                            );
                          })}
                        </div>

                        <div className="watch-card-actions">
                          <HintButton
                            className="btn btn-sm"
                            hint="Open retailer prices, deal targets, and active listings in read-only mode."
                            onClick={() => onOpenItem(item)}
                          >
                            Full Market Research
                          </HintButton>
                          {claimedByMe ? (
                            <HintButton
                              className="btn btn-sm"
                              hint="Release your anonymous gift reservation so others can claim it."
                              onClick={() => void toggleClaim(item)}
                            >
                              Unclaim Gift
                            </HintButton>
                          ) : isClaimed ? (
                            <span style={{ fontSize: "0.82rem", color: "var(--text-muted)" }}>
                              Already claimed anonymously
                            </span>
                          ) : (
                            <HintButton
                              className="btn btn-sm btn-teal"
                              hint="Anonymously reserve this gift for other shoppers. The owner cannot see claims."
                              onClick={() => void toggleClaim(item)}
                            >
                              Mark Purchased
                            </HintButton>
                          )}
                        </div>
                      </article>
                    );
                  })}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      <div role="tabpanel" aria-labelledby="tab-my-wishlist" hidden={tab !== "mine"}>
        <div className="panel" style={{ marginBottom: "1.25rem" }}>
          <h2 style={{ marginTop: 0, fontSize: "1.05rem" }}>Who can see my shared wishlist</h2>
          <p style={{ color: "var(--text-muted)", fontSize: "0.88rem", marginTop: 0 }}>
            Gift claims stay strictly hidden from you so surprises aren&apos;t spoiled.
          </p>

          <div className="quick-add-options">
            <div className="inline-field">
              <label htmlFor="wl-default-vis">Default for new wishlist items:</label>
              <select
                id="wl-default-vis"
                value={defaultVis}
                onChange={(e) => setDefaultVis(e.target.value as WishlistVisibility)}
              >
                <option value="private">Private (only me)</option>
                <option value="circle">My Shared Circle</option>
                <option value="all_users">Everyone (Members + Public Link)</option>
              </select>
            </div>
          </div>

          {data?.shareable_users.length ? (
            <fieldset style={{ border: "1px solid var(--border-color)", borderRadius: "6px", marginTop: "0.75rem" }}>
              <legend style={{ fontSize: "0.85rem", fontWeight: 600, paddingInline: "0.4rem" }}>
                My Shared Circle Members
              </legend>
              <div style={{ display: "flex", flexWrap: "wrap", gap: "0.5rem 1rem" }}>
                {data.shareable_users.map((u) => (
                  <label key={u.id} className="checkbox-row">
                    <input
                      type="checkbox"
                      checked={circleIds.includes(u.id)}
                      onChange={() => toggleCircleMember(u.id)}
                    />
                    {u.display_name} (@{u.username})
                  </label>
                ))}
              </div>
            </fieldset>
          ) : (
            <p style={{ color: "var(--text-muted)", fontSize: "0.85rem" }}>
              Invite friends or family first so you can share wishlists with them.
            </p>
          )}

          <div className="action-group" style={{ marginTop: "0.75rem" }}>
            <HintButton
              className="btn btn-primary btn-sm"
              disabled={savingCircle}
              hint="Save your default wishlist privacy level and trusted Circle viewers."
              onClick={() => void saveCircle()}
            >
              {savingCircle ? "Saving..." : "Save wishlist sharing"}
            </HintButton>
          </div>

          {data?.public_share?.worker_configured ? (
            <div style={{ marginTop: "1rem", paddingTop: "0.9rem", borderTop: "1px solid var(--border)" }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.75rem", flexWrap: "wrap" }}>
                <div>
                  <strong style={{ fontSize: "0.94rem" }}>Public Share Link (No Login Required)</strong>
                  <p style={{ margin: "0.2rem 0 0", fontSize: "0.82rem", color: "var(--text-muted)" }}>
                    Includes only items set to <strong>Everyone</strong> visibility — never your email, ZIP, or local deals.
                  </p>
                </div>
                {data.public_share.enabled ? (
                  <HintButton
                    className="btn btn-sm btn-danger"
                    disabled={savingPublic}
                    hint="Delete your public snapshot from the edge link so anyone opening the URL sees 404."
                    onClick={() => void updatePublicShare({ enabled: false })}
                  >
                    Disable Link
                  </HintButton>
                ) : (
                  <HintButton
                    className="btn btn-sm btn-teal"
                    disabled={savingPublic}
                    hint="Publish a sanitized, no-login snapshot of your Everyone-visible wishlist items."
                    onClick={() =>
                      void updatePublicShare({
                        enabled: true,
                        allow_claim: data.public_share?.allow_claim ?? true,
                      })
                    }
                  >
                    {savingPublic ? "Enabling..." : "Enable Public Link"}
                  </HintButton>
                )}
              </div>

              {data.public_share.enabled && data.public_share.share_url ? (
                <div style={{ marginTop: "0.65rem", display: "flex", flexDirection: "column", gap: "0.55rem" }}>
                  <div className="action-group" style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap" }}>
                    <input
                      type="text"
                      readOnly
                      aria-label="Public wishlist share URL"
                      value={data.public_share.share_url}
                      className="mono"
                      style={{ flex: "1 1 260px", fontSize: "0.82rem" }}
                    />
                    <HintButton
                      className="btn btn-sm"
                      hint="Copy your public wishlist link to the clipboard."
                      onClick={() => {
                        void navigator.clipboard.writeText(data.public_share?.share_url || "");
                        notify("Public wishlist link copied.");
                      }}
                    >
                      Copy
                    </HintButton>
                    <HintButton
                      className="btn btn-sm"
                      disabled={savingPublic}
                      hint="Generate a new public link and immediately revoke the current one."
                      onClick={() =>
                        void updatePublicShare({
                          enabled: true,
                          rotate: true,
                          allow_claim: data.public_share?.allow_claim,
                        })
                      }
                    >
                      Rotate Link
                    </HintButton>
                  </div>
                  <label className="checkbox-row" style={{ fontSize: "0.84rem" }}>
                    <input
                      type="checkbox"
                      checked={data.public_share.allow_claim}
                      disabled={savingPublic}
                      onChange={(e) =>
                        void updatePublicShare({ enabled: true, allow_claim: e.target.checked })
                      }
                    />
                    Allow non-logged-in visitors to claim gifts anonymously
                  </label>
                </div>
              ) : null}
            </div>
          ) : null}
        </div>

        {!data?.mine.length ? (
          <div className="panel">
            <p style={{ margin: 0, color: "var(--text-muted)" }}>
              No items on your wishlist yet. Add an item above or toggle &ldquo;Include on
              wishlist&rdquo; inside any watch card.
            </p>
          </div>
        ) : (
          <div className="watch-grid">
            {data.mine.map((item) => (
              <article key={item.id} className="watch-card">
                <div className="watch-card-top">
                  <img src={item.image_endpoint} alt="" className="watch-thumb" loading="lazy" />
                  <div>
                    <h3 className="watch-title">
                      <button type="button" onClick={() => onOpenItem(item)}>
                        {item.name}
                      </button>
                    </h3>
                    <div className="badge-row">
                      <span className="badge">Visibility: {item.wishlist_visibility}</span>
                    </div>
                  </div>
                </div>
                {item.wishlist_notes ? (
                  <div className="watch-card-body">
                    <p style={{ margin: 0 }}>{item.wishlist_notes}</p>
                  </div>
                ) : null}
                <div className="watch-card-actions">
                  <span style={{ fontSize: "0.82rem", color: "var(--text-muted)" }}>
                    Best: {formatMoney(item.best_retail?.price_usd ?? item.retail_baseline_usd)}
                  </span>
                  <button type="button" className="btn btn-sm" onClick={() => onOpenItem(item)}>
                    Manage sharing
                  </button>
                </div>
              </article>
            ))}
          </div>
        )}
      </div>

      <div role="tabpanel" aria-labelledby="tab-gift-lists" hidden={tab !== "gifts"}>
        <div className="panel" style={{ marginBottom: "1rem" }}>
          <h2 style={{ fontSize: "1.05rem", marginTop: 0 }}>Secret Gift Lists (For Kids &amp; Others)</h2>
          <p style={{ marginTop: 0, color: "var(--text-muted)", fontSize: "0.88rem" }}>
            Create separate wishlists for your kids or others using watches from your watchlist. Items assigned to a
            gift list are hidden from your personal wishlist and circle, and each list gets its own Cloudflare family
            share link.
          </p>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: "0.65rem", alignItems: "end" }}>
            <div className="field">
              <label htmlFor="gl-recipient">Recipient Name</label>
              <input
                id="gl-recipient"
                type="text"
                placeholder="e.g. Leo"
                value={newGiftRecipient}
                onChange={(e) => setNewGiftRecipient(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="gl-name">List Title</label>
              <input
                id="gl-name"
                type="text"
                placeholder="e.g. Leo's Birthday"
                value={newGiftName}
                onChange={(e) => setNewGiftName(e.target.value)}
              />
            </div>
            <div>
              <label className="checkbox-row" style={{ marginBottom: "0.45rem" }}>
                <input
                  type="checkbox"
                  checked={newGiftUnified}
                  onChange={(e) => setNewGiftUnified(e.target.checked)}
                />
                Unified list (combines all recipients into one link)
              </label>
              <button
                type="button"
                className="btn btn-primary"
                disabled={creatingGift || !newGiftName.trim()}
                onClick={() => void createGiftList()}
              >
                {creatingGift ? "Creating..." : "Create Gift List"}
              </button>
            </div>
          </div>
        </div>

        <div className="panel" style={{ marginBottom: "1rem" }}>
          <h2 style={{ fontSize: "1.05rem", marginTop: 0 }}>Add Non-Researchable Item / Link (529 Fund, Donation, Experience)</h2>
          <p style={{ marginTop: 0, color: "var(--text-muted)", fontSize: "0.88rem" }}>
            Add links like a 529 college fund, charity donation, or experience directly to a list without running price scraping or AI research.
          </p>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: "0.65rem" }}>
            <div className="field">
              <label htmlFor="cw-title">Title</label>
              <input
                id="cw-title"
                type="text"
                placeholder="e.g. Ethan's 529 College Fund"
                value={customTitle}
                onChange={(e) => setCustomTitle(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="cw-url">Link URL</label>
              <input
                id="cw-url"
                type="url"
                placeholder="https://..."
                value={customUrl}
                onChange={(e) => setCustomUrl(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="cw-amount">Suggested Amount ($ optional)</label>
              <input
                id="cw-amount"
                type="number"
                step="0.01"
                placeholder="Any amount"
                value={customAmount}
                onChange={(e) => setCustomAmount(e.target.value)}
              />
            </div>
          </div>
          <div className="field" style={{ marginTop: "0.6rem" }}>
            <label htmlFor="cw-notes">Comment / Note for Family</label>
            <input
              id="cw-notes"
              type="text"
              placeholder="e.g. Any contribution toward college savings is appreciated!"
              value={customNotes}
              onChange={(e) => setCustomNotes(e.target.value)}
            />
          </div>
          {(data?.gift_lists || []).filter((gl) => !gl.is_unified).length > 0 ? (
            <div style={{ display: "flex", flexWrap: "wrap", gap: "0.75rem", alignItems: "center", marginTop: "0.65rem", fontSize: "0.86rem" }}>
              <span style={{ color: "var(--text-muted)" }}>Add to list(s):</span>
              {(data?.gift_lists || [])
                .filter((gl) => !gl.is_unified)
                .map((gl) => {
                  const checked = customListIds.includes(gl.id);
                  return (
                    <label key={gl.id} className="checkbox-row">
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={(e) =>
                          setCustomListIds((prev) =>
                            e.target.checked
                              ? Array.from(new Set([...prev, gl.id]))
                              : prev.filter((id) => id !== gl.id)
                          )
                        }
                      />
                      {gl.recipient_name} ({gl.name})
                    </label>
                  );
                })}
            </div>
          ) : null}
          <div style={{ marginTop: "0.75rem" }}>
            <button
              type="button"
              className="btn btn-primary"
              disabled={addingCustom || !customTitle.trim()}
              onClick={() => void addCustomWishlistLink()}
            >
              {addingCustom ? "Adding..." : "Add Wishlist Link"}
            </button>
          </div>
        </div>

        {!data?.gift_lists?.length ? (
          <div className="panel">
            <p style={{ margin: 0, color: "var(--text-muted)" }}>
              No gift lists yet. Create one above, then assign watches to it from any watch card.
            </p>
          </div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: "1.25rem" }}>
            {data.gift_lists.map((gl) => (
              <div key={gl.id} className="panel watch-card--gift">
                <div style={{ display: "flex", flexWrap: "wrap", justifyContent: "space-between", gap: "0.75rem", alignItems: "center" }}>
                  <div>
                    <h3 style={{ margin: 0, fontSize: "1.05rem" }}>
                      {gl.name}{" "}
                      <span className="badge badge-gift">
                        {gl.is_unified ? `Unified (${gl.recipient_name})` : `For ${gl.recipient_name}`}
                      </span>
                      {gl.is_owner === false ? (
                        <span className="badge" style={{ marginLeft: "0.35rem" }}>
                          Co-managed
                        </span>
                      ) : null}
                    </h3>
                    <div style={{ fontSize: "0.82rem", color: "var(--text-muted)", marginTop: "0.25rem" }}>
                      {(gl.items || []).length} item{(gl.items || []).length === 1 ? "" : "s"}
                    </div>
                  </div>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: "0.45rem", alignItems: "center" }}>
                    <label className="checkbox-row" style={{ marginRight: "0.5rem" }}>
                      <input
                        type="checkbox"
                        checked={gl.allow_claim}
                        onChange={(e) => void updateGiftList(gl, { allow_claim: e.target.checked })}
                      />
                      Allow family claim
                    </label>
                    {gl.share_url ? (
                      <>
                        <button
                          type="button"
                          className="btn btn-sm btn-teal"
                          onClick={() => {
                            void navigator.clipboard?.writeText(gl.share_url);
                            notify(`Copied ${gl.recipient_name}'s Cloudflare link.`);
                          }}
                        >
                          Copy Share Link
                        </button>
                        <a
                          className="btn btn-sm"
                          href={gl.share_url}
                          target="_blank"
                          rel="noreferrer noopener"
                        >
                          Open Link
                        </a>
                      </>
                    ) : null}
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => void updateGiftList(gl, { regenerate_token: true })}
                    >
                      New Link
                    </button>
                    {gl.is_owner !== false ? (
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => void removeGiftList(gl)}
                      >
                        Delete
                      </button>
                    ) : null}
                  </div>
                </div>
                {gl.is_owner !== false && (data?.shareable_users?.length || 0) > 0 ? (
                  <div style={{ display: "flex", flexWrap: "wrap", gap: "0.65rem", alignItems: "center", marginTop: "0.55rem", fontSize: "0.84rem" }}>
                    <span style={{ color: "var(--text-muted)" }}>Co-managers:</span>
                    {(data?.shareable_users || []).map((u) => {
                      const curCollabs = gl.collaborator_user_ids || [];
                      const isCollab = curCollabs.includes(u.id);
                      return (
                        <label key={u.id} className="checkbox-row">
                          <input
                            type="checkbox"
                            checked={isCollab}
                            onChange={(e) => {
                              const next = e.target.checked
                                ? Array.from(new Set([...curCollabs, u.id]))
                                : curCollabs.filter((id) => id !== u.id);
                              void updateGiftList(gl, { collaborator_user_ids: next });
                            }}
                          />
                          {u.display_name || u.username}
                        </label>
                      );
                    })}
                  </div>
                ) : null}
                {gl.share_url ? (
                  <div style={{ marginTop: "0.5rem", fontSize: "0.8rem", color: "var(--text-muted)", wordBreak: "break-all" }}>
                    {gl.share_url}
                  </div>
                ) : null}
                {(gl.items || []).length > 0 ? (
                  <div className="watch-grid" style={{ marginTop: "0.85rem" }}>
                    {(gl.items || []).map((item) => (
                      <article key={item.id} className="watch-card watch-card--gift">
                        <div className="watch-card-top">
                          <img src={item.image_endpoint} alt="" className="watch-thumb" loading="lazy" />
                          <div>
                            <h4 className="watch-title">
                              <button type="button" onClick={() => onOpenItem(item)}>
                                {item.name}
                              </button>
                            </h4>
                            <div className="badge-row">
                              <span className="badge badge-gift">
                                Gift: {item.gift_recipient_name || gl.recipient_name}
                              </span>
                            </div>
                          </div>
                        </div>
                        <div className="watch-card-actions">
                          <span style={{ fontSize: "0.82rem", color: "var(--text-muted)" }}>
                            Best: {formatMoney(item.best_retail?.price_usd ?? item.retail_baseline_usd)}
                          </span>
                          <button type="button" className="btn btn-sm" onClick={() => onOpenItem(item)}>
                            Inspect
                          </button>
                        </div>
                      </article>
                    ))}
                  </div>
                ) : null}
              </div>
            ))}
          </div>
        )}
      </div>
    </section>
  );
}

import { useEffect, useState } from "react";
import { apiJson, formatMoney, safeHref } from "../lib/api";
import type { WatchItemView, WishlistPayload, WishlistVisibility } from "../types";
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
  const [tab, setTab] = useState<"shared" | "mine">("shared");
  const [data, setData] = useState<WishlistPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [defaultVis, setDefaultVis] = useState<WishlistVisibility>("private");
  const [circleIds, setCircleIds] = useState<number[]>([]);
  const [savingCircle, setSavingCircle] = useState(false);
  const [savingPublic, setSavingPublic] = useState(false);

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
    </section>
  );
}

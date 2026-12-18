import { useEffect, useState, type FormEvent } from "react";
import { apiJson, formatMoney, formatRelativeTime, safeHref } from "../lib/api";
import type { GiftListSummary, UserProfile, WatchItemView, WishlistVisibility } from "../types";
import { DealFeedbackStrip } from "./DealFeedbackStrip";
import { HintButton } from "./HintButton";
import { NativeDialog } from "./NativeDialog";
import { PriceProvenanceTip, buildRetailerRowLines } from "./PriceProvenanceTip";

interface WatchDetailDialogProps {
  item: WatchItemView | null;
  users: UserProfile[];
  giftLists?: GiftListSummary[];
  currentUserId?: number | null;
  readOnlyWishlistMode?: boolean;
  onClose: () => void;
  onUpdated: () => void;
  onListingFeedback: (listingId: number, action: string) => Promise<void>;
  notify: (msg: string) => void;
}

export function WatchDetailDialog({
  item,
  users,
  giftLists = [],
  currentUserId,
  readOnlyWishlistMode = false,
  onClose,
  onUpdated,
  onListingFeedback,
  notify,
}: WatchDetailDialogProps) {
  const [name, setName] = useState("");
  const [newTarget, setNewTarget] = useState("");
  const [usedTarget, setUsedTarget] = useState("");
  const [radius, setRadius] = useState("20");
  const [maxActiveDeals, setMaxActiveDeals] = useState("5");
  const [northAmericaOnly, setNorthAmericaOnly] = useState(true);
  const [watchMode, setWatchMode] = useState<"deal" | "in_stock">("deal");
  const [watchUrl, setWatchUrl] = useState("");
  const [isWishlisted, setIsWishlisted] = useState(false);
  const [vis, setVis] = useState<WishlistVisibility>("private");
  const [wlNotes, setWlNotes] = useState("");
  const [giftListIds, setGiftListIds] = useState<number[]>([]);
  const [pinnedUrl, setPinnedUrl] = useState("");
  const [vsGender, setVsGender] = useState("");
  const [vsSize, setVsSize] = useState("");
  const [vsColors, setVsColors] = useState("");
  const [vsInclude, setVsInclude] = useState("");
  const [vsExclude, setVsExclude] = useState("");
  const [specBrand, setSpecBrand] = useState("");
  const [specKit, setSpecKit] = useState("");
  const [specGenuine, setSpecGenuine] = useState(false);
  const [specExcludes, setSpecExcludes] = useState("");
  const [sharedIds, setSharedIds] = useState<number[]>([]);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!item) return;
    setName(item.name);
    setNewTarget(item.new_deal_target_usd ? String(item.new_deal_target_usd) : "");
    setUsedTarget(item.used_deal_target_usd ? String(item.used_deal_target_usd) : "");
    setRadius(String(item.radius_miles || 20));
    setMaxActiveDeals(String(item.max_active_deals ?? 5));
    setNorthAmericaOnly(item.north_america_only !== false);
    setWatchMode(item.watch_mode === "in_stock" ? "in_stock" : "deal");
    setWatchUrl(item.watch_url || "");
    setIsWishlisted(Boolean(item.is_wishlisted));
    setVis(item.wishlist_visibility || "private");
    setWlNotes(item.wishlist_notes || "");
    setGiftListIds(
      item.gift_list_ids && item.gift_list_ids.length > 0
        ? item.gift_list_ids
        : item.gift_list_id
        ? [item.gift_list_id]
        : []
    );
    setPinnedUrl(item.pinned_url || "");
    const vs = item.variant_specs || {};
    setVsGender(vs.gender || "");
    setVsSize(vs.size || "");
    setVsColors((vs.colors || []).join(", "));
    setVsInclude((vs.must_include || []).join(", "));
    setVsExclude((vs.must_exclude || []).join(", "));
    const ss = item.structured_spec || {};
    setSpecBrand(ss.brand || "");
    setSpecKit(ss.kit_geometry || "");
    setSpecGenuine(Boolean(ss.must_be_genuine));
    setSpecExcludes((ss.excludes || []).join(", "));
    setSharedIds(item.shared_viewer_ids || []);
  }, [item]);

  if (!item) {
    return (
      <NativeDialog open={false} onClose={onClose} titleId="watch-dlg-title" title="Item">
        <div />
      </NativeDialog>
    );
  }

  const otherUsers = users.filter((u) => u.id !== item.user_id && u.id !== currentUserId);
  const isOwnerView = !readOnlyWishlistMode;

  async function saveChanges(e: FormEvent) {
    e.preventDefault();
    if (!item) return;
    setSaving(true);
    try {
      await apiJson(`/api/items/${item.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          name: name.trim(),
          new_deal_target_usd: newTarget ? Number(newTarget) : null,
          used_deal_target_usd: usedTarget ? Number(usedTarget) : null,
          radius_miles: radius ? Number(radius) : 20,
          max_active_deals: maxActiveDeals !== "" ? Number(maxActiveDeals) : 5,
          north_america_only: northAmericaOnly,
          watch_mode: watchMode,
          watch_url: watchUrl.trim(),
          is_wishlisted: isWishlisted,
          wishlist_visibility: vis,
          wishlist_notes: wlNotes.trim(),
          gift_list_ids: giftListIds,
          pinned_url: pinnedUrl.trim(),
          variant_specs: {
            ...(vsGender.trim() ? { gender: vsGender.trim() } : {}),
            ...(vsSize.trim() ? { size: vsSize.trim() } : {}),
            ...(vsColors.trim() ? { colors: vsColors.split(",").map((s) => s.trim()).filter(Boolean) } : {}),
            ...(vsInclude.trim() ? { must_include: vsInclude.split(",").map((s) => s.trim()).filter(Boolean) } : {}),
            ...(vsExclude.trim() ? { must_exclude: vsExclude.split(",").map((s) => s.trim()).filter(Boolean) } : {}),
          },
          structured_spec: {
            ...(item.structured_spec || {}),
            brand: specBrand.trim(),
            kit_geometry: specKit.trim(),
            must_be_genuine: specGenuine,
            excludes: specExcludes.split(",").map((s) => s.trim()).filter(Boolean),
          },
          shared_viewer_ids: vis === "selected_users" ? sharedIds : undefined,
        }),
      });
      notify(`Saved "${name.trim()}".`);
      onUpdated();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Failed to save item");
    } finally {
      setSaving(false);
    }
  }

  async function runAction(action: "hot" | "status" | "reinduct" | "check" | "delete" | "refresh_img") {
    if (!item) return;
    try {
      if (action === "hot") {
        await apiJson(`/api/items/${item.id}`, {
          method: "PATCH",
          body: JSON.stringify({ is_hot: !item.is_hot }),
        });
        notify(item.is_hot ? "Removed Hot priority." : "Marked as Hot priority.");
      } else if (action === "status") {
        const next = item.status === "active" ? "paused" : "active";
        await apiJson(`/api/items/${item.id}`, {
          method: "PATCH",
          body: JSON.stringify({ status: next }),
        });
        notify(`Watch is now ${next}.`);
      } else if (action === "reinduct") {
        await apiJson(`/api/items/${item.id}/reinduct?async_research=true`, { method: "POST" });
        notify("Queued background re-research.");
      } else if (action === "check") {
        await apiJson(`/api/items/${item.id}/check`, { method: "POST" });
        notify("Scan finished.");
      } else if (action === "refresh_img") {
        await apiJson(`/api/items/${item.id}/refresh-image`, {
          method: "POST",
          body: JSON.stringify({ alternative: true }),
        });
        notify("Refreshed product image.");
      } else if (action === "delete") {
        await apiJson(`/api/items/${item.id}`, { method: "DELETE" });
        notify(`Removed "${item.name}".`);
        onClose();
      }
      onUpdated();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Action failed");
    }
  }

  async function reportRetailer(domain: string, act: "remove" | "scrape_issue" | "expired") {
    if (!item) return;
    try {
      await apiJson(`/api/items/${item.id}/retailer-feedback`, {
        method: "POST",
        body: JSON.stringify({ domain, action: act }),
      });
      const msg =
        act === "remove"
          ? `Removed ${domain}.`
          : act === "expired"
          ? `Cleared expired / 404 price for ${domain}.`
          : `Logged scraper gap for ${domain}.`;
      notify(msg);
      onUpdated();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Failed to submit retailer feedback");
    }
  }

  return (
    <NativeDialog open={Boolean(item)} onClose={onClose} titleId="watch-dlg-title" title={item.name}>
      <div style={{ display: "grid", gridTemplateColumns: "96px 1fr", gap: "1rem", marginBottom: "1rem" }}>
        <img src={item.image_endpoint} alt="" className="watch-thumb" style={{ width: 96, height: 96 }} />
        <div>
          <div className="badge-row" style={{ marginTop: 0 }}>
            <span className="badge">{item.watch_mode === "in_stock" ? "Availability Hunt" : "Deal Hunt"}</span>
            <span className="badge">{item.status}</span>
            {item.research_status !== "ready" ? (
              <span className="badge badge-accent">Research: {item.research_status}</span>
            ) : null}
            <span className="badge">Checked {formatRelativeTime(item.last_checked_at)}</span>
          </div>
          {item.induction_summary ? (
            <p style={{ margin: "0.5rem 0 0", fontSize: "0.88rem", color: "var(--text-muted)" }}>
              {item.induction_summary}
            </p>
          ) : null}
          {isOwnerView ? (
            <div className="action-group" style={{ display: "flex", flexWrap: "wrap", gap: "0.4rem", marginTop: "0.6rem" }}>
              <HintButton
                className="btn btn-sm"
                hint="Prioritize this watch to scan more frequently."
                onClick={() => void runAction("hot")}
              >
                {item.is_hot ? "Unmark Hot" : "Mark Hot"}
              </HintButton>
              <HintButton
                className="btn btn-sm"
                hint="Pause stops scheduled scans while keeping history; Activate resumes scanning."
                onClick={() => void runAction("status")}
              >
                {item.status === "active" ? "Pause" : "Activate"}
              </HintButton>
              <HintButton
                className="btn btn-sm"
                hint="Run all active marketplaces and retailers for this watch right now."
                onClick={() => void runAction("check")}
              >
                Scan Now
              </HintButton>
              <HintButton
                className="btn btn-sm"
                hint="Re-run AI market research to refresh baseline prices, targets, and retailers."
                onClick={() => void runAction("reinduct")}
              >
                Re-research
              </HintButton>
              <HintButton
                className="btn btn-sm"
                hint="Cycle to another product image if the current thumbnail looks wrong."
                onClick={() => void runAction("refresh_img")}
              >
                Next Image
              </HintButton>
            </div>
          ) : null}
        </div>
      </div>

      {/* Market Research: Retailer Matrix */}
      <h2 style={{ fontSize: "1rem", marginBottom: "0.5rem" }}>Retailer Price Benchmarks</h2>
      {item.retailer_matrix.length === 0 ? (
        <p style={{ color: "var(--text-muted)", fontSize: "0.88rem" }}>
          No retailer benchmarks observed yet.
        </p>
      ) : (
        <div className="table-wrapper" tabIndex={0} role="region" aria-label="Retailer prices">
          <table className="data-table">
            <thead>
              <tr>
                <th>Retailer</th>
                <th>Price</th>
                <th>vs Baseline</th>
                {isOwnerView ? <th>Action</th> : null}
              </tr>
            </thead>
            <tbody>
              {item.retailer_matrix.map((row) => {
                const href = safeHref(row.url);
                return (
                  <tr key={row.domain}>
                    <td data-label="Retailer">
                      {href ? (
                        <a href={href} target="_blank" rel="noreferrer noopener">
                          {row.name}
                        </a>
                      ) : (
                        row.name
                      )}
                      {row.notes ? (
                        <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>{row.notes}</div>
                      ) : null}
                    </td>
                    <td data-label="Price" className="num">
                      <PriceProvenanceTip
                        valueText={formatMoney(row.price_usd ?? row.display_price_usd)}
                        title={`${row.name} Price Source`}
                        ariaLabel={`${row.name} price ${formatMoney(row.price_usd ?? row.display_price_usd)} — show where this price was seeded from`}
                        lines={buildRetailerRowLines(row)}
                        subtleSubtext={row.status_label || null}
                      />
                    </td>
                    <td data-label="vs Baseline" className="num">
                      {row.pct_vs_baseline !== null && row.pct_vs_baseline !== undefined
                        ? row.pct_vs_baseline === 0
                          ? "0%"
                          : `${row.pct_vs_baseline > 0 ? "-" : "+"}${Math.abs(row.pct_vs_baseline)}%`
                        : "—"}
                    </td>
                    {isOwnerView ? (
                      <td data-label="Action">
                        <div className="action-group" style={{ display: "flex", gap: "0.3rem", flexWrap: "wrap" }}>
                          {row.listing_id || (row.price_usd !== null && row.price_usd !== undefined) ? (
                            <HintButton
                              className="btn btn-sm"
                              hint="Remove this price because the listing is out of stock or a dead 404 link."
                              onClick={() =>
                                void (row.listing_id
                                  ? onListingFeedback(row.listing_id, "expired")
                                  : reportRetailer(row.domain, "expired"))
                              }
                            >
                              Expired / 404
                            </HintButton>
                          ) : null}
                          <HintButton
                            className="btn btn-sm"
                            hint="Report a scraper issue or bad price on this retailer so it can be repaired."
                            onClick={() => void reportRetailer(row.domain, "scrape_issue")}
                          >
                            Gap
                          </HintButton>
                          <HintButton
                            className="btn btn-sm"
                            hint="Stop tracking this retailer for this watch."
                            onClick={() => void reportRetailer(row.domain, "remove")}
                          >
                            Remove
                          </HintButton>
                        </div>
                      </td>
                    ) : null}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {/* Secondhand / Active Listings */}
      <h2 style={{ fontSize: "1rem", marginTop: "1.15rem", marginBottom: "0.5rem" }}>
        Active Secondhand &amp; Deal Candidates ({item.viable_secondhand_deals.length})
      </h2>
      {item.viable_secondhand_deals.length === 0 ? (
        <p style={{ color: "var(--text-muted)", fontSize: "0.88rem" }}>
          No active candidates yet.
        </p>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: "0.5rem" }}>
          {item.viable_secondhand_deals.map((lst) => {
            const href = safeHref(lst.url);
            return (
              <div key={lst.id} className="deal-preview">
                <div className="deal-preview-head">
                  <strong>
                    {href ? (
                      <a href={href} target="_blank" rel="noreferrer noopener">
                        {lst.title}
                      </a>
                    ) : (
                      lst.title
                    )}
                  </strong>
                  <span className="num" style={{ fontWeight: 700 }}>
                    {formatMoney(lst.landed_cost_usd)}
                    {lst.shipping_usd > 0 ? (
                      <span style={{ fontSize: "0.75rem", fontWeight: 400, color: "var(--text-muted)", marginLeft: "0.3rem" }}>
                        (+{formatMoney(lst.shipping_usd)} ship)
                      </span>
                    ) : null}
                  </span>
                </div>
                <div style={{ fontSize: "0.8rem", color: "var(--text-muted)" }}>
                  {lst.provider_display || lst.provider} &middot; {lst.location_text || "Online"} &middot;{" "}
                  Score {Math.round(lst.deal_score)} &middot; {lst.deal_reason}
                </div>
                {isOwnerView ? (
                  <DealFeedbackStrip listingId={lst.id} onFeedback={onListingFeedback} />
                ) : null}
              </div>
            );
          })}
        </div>
      )}

      {isOwnerView ? (
        <form onSubmit={saveChanges} style={{ marginTop: "1.25rem", borderTop: "1px solid var(--border-color)", paddingTop: "1rem" }}>
          <h2 style={{ fontSize: "1rem", marginTop: 0 }}>Watch &amp; Wishlist Settings</h2>
          <div className="field">
            <label htmlFor="wd-name">Display name</label>
            <input id="wd-name" type="text" required value={name} onChange={(e) => setName(e.target.value)} />
          </div>

          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: "0.75rem" }}>
            <div className="field">
              <label htmlFor="wd-mode">Alert Goal</label>
              <select
                id="wd-mode"
                value={watchMode}
                onChange={(e) => setWatchMode(e.target.value === "in_stock" ? "in_stock" : "deal")}
              >
                <option value="deal">Deal Hunt (Below Target)</option>
                <option value="in_stock">Availability Hunt (Any In-Stock)</option>
              </select>
            </div>
            <div className="field">
              <label htmlFor="wd-new">
                {watchMode === "in_stock" ? "Max New Price Cap ($)" : "New Target ($)"}
              </label>
              <input
                id="wd-new"
                type="number"
                step="0.01"
                placeholder={watchMode === "in_stock" ? "Any price" : ""}
                value={newTarget}
                onChange={(e) => setNewTarget(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="wd-used">
                {watchMode === "in_stock" ? "Max Used Price Cap ($)" : "Used Target ($)"}
              </label>
              <input
                id="wd-used"
                type="number"
                step="0.01"
                placeholder={watchMode === "in_stock" ? "Any price" : ""}
                value={usedTarget}
                onChange={(e) => setUsedTarget(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="wd-rad">Local Radius (mi)</label>
              <input id="wd-rad" type="number" min={5} max={250} value={radius} onChange={(e) => setRadius(e.target.value)} />
            </div>
            {giftLists.filter((gl) => !gl.is_unified).length > 0 ? (
              <div className="field" style={{ gridColumn: "1 / -1" }}>
                <label>Who is this for? (Leave unchecked for personal)</label>
                <div style={{ display: "flex", flexWrap: "wrap", gap: "0.75rem", marginTop: "0.3rem" }}>
                  {giftLists
                    .filter((gl) => !gl.is_unified)
                    .map((gl) => {
                      const checked = giftListIds.includes(gl.id);
                      return (
                        <label key={gl.id} className="checkbox-row">
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={(e) => {
                              setGiftListIds((prev) =>
                                e.target.checked
                                  ? Array.from(new Set([...prev, gl.id]))
                                  : prev.filter((id) => id !== gl.id)
                              );
                            }}
                          />
                          {gl.recipient_name} ({gl.name})
                        </label>
                      );
                    })}
                </div>
              </div>
            ) : null}
          </div>

          <details style={{ margin: "0.75rem 0", padding: "0.65rem 0.85rem", border: "1px solid var(--border)", borderRadius: "10px" }}>
            <summary style={{ cursor: "pointer", fontWeight: 600, fontSize: "0.9rem" }}>
              Advanced &amp; How Argos Sees This
            </summary>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: "0.75rem", marginTop: "0.75rem" }}>
              <div className="field">
                <label htmlFor="wd-max-deals" title="Keep only the top N highest-scoring deals; weaker deals are retired automatically (0 = unlimited)">
                  Max Kept Deals
                </label>
                <input
                  id="wd-max-deals"
                  type="number"
                  min={0}
                  max={50}
                  value={maxActiveDeals}
                  onChange={(e) => setMaxActiveDeals(e.target.value)}
                />
              </div>
              <div className="field">
                <label htmlFor="wd-spec-brand">Brand</label>
                <input
                  id="wd-spec-brand"
                  type="text"
                  placeholder="e.g. Holley, Milwaukee"
                  value={specBrand}
                  onChange={(e) => setSpecBrand(e.target.value)}
                />
              </div>
              <div className="field">
                <label htmlFor="wd-spec-kit">Kit / Geometry</label>
                <input
                  id="wd-spec-kit"
                  type="text"
                  placeholder="e.g. 2x32GB, bare_tool"
                  value={specKit}
                  onChange={(e) => setSpecKit(e.target.value)}
                />
              </div>
            </div>

            <div className="field" style={{ marginTop: "0.6rem" }}>
              <label htmlFor="wd-spec-excludes">Excluded Terms (comma-separated)</label>
              <input
                id="wd-spec-excludes"
                type="text"
                placeholder="e.g. clone, replica, battery only, ECC"
                value={specExcludes}
                onChange={(e) => setSpecExcludes(e.target.value)}
              />
            </div>

            <div className="field" style={{ marginTop: "0.6rem" }}>
              <label htmlFor="wd-url">Direct Stock Page URL (optional)</label>
              <input
                id="wd-url"
                type="url"
                placeholder="https://store.example.com/product/..."
                value={watchUrl}
                onChange={(e) => setWatchUrl(e.target.value)}
              />
            </div>

            <label className="checkbox-row" style={{ marginTop: "0.5rem" }}>
              <input
                type="checkbox"
                checked={specGenuine}
                onChange={(e) => setSpecGenuine(e.target.checked)}
              />
              Genuine / OEM only (reject clones &amp; replicas)
            </label>

            <label
              className="checkbox-row"
              title="Restrict eBay searches to US, Canada, and Mexico sellers to avoid overseas shipping delays and customs; uncheck to allow worldwide listings."
            >
              <input
                type="checkbox"
                checked={northAmericaOnly}
                onChange={(e) => setNorthAmericaOnly(e.target.checked)}
              />
              North America only (US / CA / MX) on eBay
            </label>
          </details>

          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={isWishlisted}
              onChange={(e) => setIsWishlisted(e.target.checked)}
            />
            Include this item on my Wishlist
          </label>

          {isWishlisted ? (
            <div style={{ marginTop: "0.5rem", paddingLeft: "0.5rem", borderLeft: "2px solid var(--border-color)" }}>
              <div className="field">
                <label htmlFor="wd-vis">Who can see it</label>
                <select id="wd-vis" value={vis} onChange={(e) => setVis(e.target.value as WishlistVisibility)}>
                  <option value="private">Private (only me)</option>
                  <option value="circle">My Shared Circle</option>
                  <option value="all_users">All Argos users</option>
                  <option value="selected_users">Only selected users</option>
                </select>
              </div>

              {vis === "selected_users" && otherUsers.length > 0 ? (
                <fieldset style={{ border: "1px solid var(--border-color)", borderRadius: "6px", marginBottom: "0.75rem" }}>
                  <legend style={{ fontSize: "0.82rem", fontWeight: 600 }}>Select viewers</legend>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: "0.5rem 1rem" }}>
                    {otherUsers.map((u) => (
                      <label key={u.id} className="checkbox-row">
                        <input
                          type="checkbox"
                          checked={sharedIds.includes(u.id)}
                          onChange={() =>
                            setSharedIds((prev) =>
                              prev.includes(u.id) ? prev.filter((x) => x !== u.id) : [...prev, u.id]
                            )
                          }
                        />
                        {u.display_name}
                      </label>
                    ))}
                  </div>
                </fieldset>
              ) : null}

              <div className="field">
                <label htmlFor="wd-notes">Wishlist note for shoppers (size, color, why I want it)</label>
                <textarea
                  id="wd-notes"
                  rows={2}
                  value={wlNotes}
                  onChange={(e) => setWlNotes(e.target.value)}
                />
              </div>
            </div>
          ) : null}

          <fieldset className="field" style={{ border: "1px solid var(--border)", borderRadius: "8px", padding: "0.75rem", marginTop: "0.75rem" }}>
            <legend style={{ fontSize: "0.85rem", fontWeight: 600, padding: "0 0.35rem" }}>
              Exact Version &amp; Apparel Preferences
            </legend>
            <div className="field">
              <label htmlFor="wd-pinned-url">Pinned Product URL (always used as primary wishlist link)</label>
              <input
                id="wd-pinned-url"
                type="url"
                placeholder="https://... (locks exact SKU/edition, e.g. LEAF/PRO page)"
                value={pinnedUrl}
                onChange={(e) => setPinnedUrl(e.target.value)}
              />
            </div>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(140px, 1fr))", gap: "0.5rem" }}>
              <div className="field">
                <label htmlFor="wd-gender">Gender</label>
                <select id="wd-gender" value={vsGender} onChange={(e) => setVsGender(e.target.value)}>
                  <option value="">Any</option>
                  <option value="mens">Men&apos;s</option>
                  <option value="womens">Women&apos;s</option>
                  <option value="unisex">Unisex</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="wd-size">Size</label>
                <input id="wd-size" type="text" placeholder="L, XL, 10.5..." value={vsSize} onChange={(e) => setVsSize(e.target.value)} />
              </div>
              <div className="field">
                <label htmlFor="wd-colors">Preferred Colors</label>
                <input id="wd-colors" type="text" placeholder="Crocodile, Black" value={vsColors} onChange={(e) => setVsColors(e.target.value)} />
              </div>
            </div>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: "0.5rem", marginTop: "0.4rem" }}>
              <div className="field">
                <label htmlFor="wd-must-inc">Required Edition Tokens (use | for OR)</label>
                <input id="wd-must-inc" type="text" placeholder="LEAF|PRO" value={vsInclude} onChange={(e) => setVsInclude(e.target.value)} />
              </div>
              <div className="field">
                <label htmlFor="wd-must-exc">Excluded Edition Tokens</label>
                <input id="wd-must-exc" type="text" placeholder="Commercial, SL, SV" value={vsExclude} onChange={(e) => setVsExclude(e.target.value)} />
              </div>
            </div>
          </fieldset>

          <div className="action-group" style={{ display: "flex", justifyContent: "space-between", marginTop: "1rem", flexWrap: "wrap", gap: "0.5rem" }}>
            <HintButton
              className="btn btn-danger btn-sm"
              hint="Permanently delete this watch and all collected listings."
              onClick={() => void runAction("delete")}
            >
              Delete Watch
            </HintButton>
            <button type="submit" className="btn btn-primary" disabled={saving}>
              {saving ? "Saving..." : "Save Changes"}
            </button>
          </div>
        </form>
      ) : null}
    </NativeDialog>
  );
}

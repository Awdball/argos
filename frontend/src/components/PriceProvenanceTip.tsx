import { useId } from "react";
import { formatMoney, formatRelativeTime } from "../lib/api";
import type { DealListing, RetailerMatrixRow, WatchItemView } from "../types";

interface PriceProvenanceTipProps {
  valueText: string;
  title: string;
  lines: string[];
  ariaLabel?: string;
  subtleSubtext?: string | null;
}

/** Displays a numeric value or status paired with a hover/focus/click popover explaining where the price was seeded from. */
export function PriceProvenanceTip({
  valueText,
  title,
  lines,
  ariaLabel,
  subtleSubtext,
}: PriceProvenanceTipProps) {
  const tipId = useId();
  const cleanLines = lines.filter((l) => Boolean(l && l.trim()));
  if (cleanLines.length === 0) {
    cleanLines.push("No provenance details recorded yet.");
  }

  return (
    <span className="target-wrap" style={{ flexDirection: "column", alignItems: "flex-start", gap: "0.1rem" }}>
      <button
        type="button"
        className="target-trigger price-cell-val"
        aria-label={ariaLabel || `${valueText} — show price source`}
        aria-expanded="false"
        {...({
          interestfor: tipId,
          popovertarget: tipId,
          popovertargetaction: "show",
        } as Record<string, string>)}
      >
        <span>{valueText}</span>
        <span className="target-hint-icon" aria-hidden="true">?</span>
      </button>
      <div
        id={tipId}
        role="tooltip"
        {...({ popover: "hint" } as Record<string, string>)}
        className="target-tip"
      >
        <strong style={{ display: "block", marginBottom: "0.25rem", fontSize: "0.82rem" }}>
          {title}
        </strong>
        <ul style={{ margin: 0, paddingLeft: "1rem", display: "flex", flexDirection: "column", gap: "0.2rem" }}>
          {cleanLines.map((line, idx) => (
            <li key={idx}>{line}</li>
          ))}
        </ul>
      </div>
      {subtleSubtext ? (
        <span style={{ fontSize: "0.75rem", color: "var(--text-muted)", fontWeight: 400 }}>
          {subtleSubtext}
        </span>
      ) : null}
    </span>
  );
}

export function buildBaselineLines(item: WatchItemView): string[] {
  const lines = [...(item.retail_baseline_provenance || [])];
  if (item.retail_baseline_usd && lines.length === 0) {
    lines.push(
      item.watch_mode === "in_stock"
        ? `Captured from the monitored product page (${formatMoney(item.retail_baseline_usd)}).`
        : `Estimated ${formatMoney(item.retail_baseline_usd)} retail baseline from 4-stage induction research.`
    );
  }
  if (!item.retail_baseline_usd) {
    lines.push(
      item.research_status === "ready"
        ? "No retail baseline price was confirmed during initial research."
        : "Pending completion of background price & market research."
    );
  }
  return lines;
}

export function buildBestObservedLines(item: WatchItemView, fallbackDeal?: DealListing | null): string[] {
  const br = item.best_retail;
  if (br) {
    const lines = [
      `Retailer: ${br.name} (${formatMoney(br.price_usd)})${br.is_live ? " — live verified price" : " — researched reference"}.`,
    ];
    if (br.source_detail) lines.push(br.source_detail);
    if (br.observed_at) lines.push(`Observed ${formatRelativeTime(br.observed_at)}.`);
    if (br.url) lines.push(`Source URL: ${br.url}`);
    return lines;
  }
  const d = fallbackDeal ?? item.best_secondhand;
  if (d) {
    const lines = [
      `Secondhand listing via ${d.provider_display || d.provider} (${formatMoney(d.landed_cost_usd)} landed).`,
      d.title,
    ];
    if (d.last_seen_at) lines.push(`Last seen ${formatRelativeTime(d.last_seen_at)}.`);
    return lines;
  }
  return ["No retail or secondhand listing prices observed yet."];
}

export function buildRetailerRowLines(row: RetailerMatrixRow): string[] {
  const lines: string[] = [];
  if (row.source_detail) {
    lines.push(row.source_detail);
  } else {
    lines.push(row.is_live ? `Live scan from ${row.domain}.` : `Researched reference for ${row.domain}.`);
  }
  if (row.observed_at) {
    lines.push(`Last observed: ${formatRelativeTime(row.observed_at)}.`);
  }
  if (row.notes) {
    lines.push(`Research note: ${row.notes}`);
  }
  if (row.url) {
    lines.push(`URL: ${row.url}`);
  }
  return lines;
}

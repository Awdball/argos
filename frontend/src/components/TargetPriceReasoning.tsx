import { useId } from "react";
import { formatMoney } from "../lib/api";
import type { WatchItemView } from "../types";

interface TargetPriceReasoningProps {
  item: WatchItemView;
}

export function TargetPriceReasoning({ item }: TargetPriceReasoningProps) {
  const tipId = useId();
  const isStockWatch = item.watch_mode === "in_stock";
  const displayTarget = isStockWatch
    ? null
    : item.used_deal_target_usd ?? item.new_deal_target_usd;

  const lines: string[] = [];
  if (isStockWatch) {
    lines.push(
      "In-Stock Monitor watches availability only and alerts whenever the product changes from out-of-stock to an orderable state, regardless of price."
    );
  } else {
    if (item.new_deal_target_usd && item.retail_baseline_usd) {
      const pct = Math.round(
        ((item.retail_baseline_usd - item.new_deal_target_usd) / item.retail_baseline_usd) * 100
      );
      lines.push(
        `New target: ${formatMoney(item.new_deal_target_usd)} (${pct > 0 ? `${pct}% below` : "vs"} ${formatMoney(item.retail_baseline_usd)} retail baseline).`
      );
    } else if (item.new_deal_target_usd) {
      lines.push(`New target: ${formatMoney(item.new_deal_target_usd)}.`);
    }
    if (item.used_deal_target_usd && item.retail_baseline_usd) {
      const pct = Math.round(
        ((item.retail_baseline_usd - item.used_deal_target_usd) / item.retail_baseline_usd) * 100
      );
      lines.push(
        `Used target: ${formatMoney(item.used_deal_target_usd)} (${pct > 0 ? `${pct}% below` : "vs"} retail baseline).`
      );
    } else if (item.used_deal_target_usd) {
      lines.push(`Used target: ${formatMoney(item.used_deal_target_usd)}.`);
    }
  }

  if (item.deal_likelihood) lines.push(item.deal_likelihood);
  if (item.induction_summary) lines.push(item.induction_summary);
  if (item.retailer_matrix.length > 0) {
    lines.push(`Compared across ${item.retailer_matrix.length} retailer benchmark${item.retailer_matrix.length === 1 ? "" : "s"}.`);
  }
  if (lines.length === 0) {
    lines.push("No target price reasoning recorded yet.");
  }

  return (
    <span className="target-wrap">
      <button
        type="button"
        className="target-trigger price-cell-val"
        aria-label={
          isStockWatch
            ? "Alerts on any restock — show reasoning"
            : `Target price ${formatMoney(displayTarget)} — show reasoning`
        }
        aria-expanded="false"
        {...({
          interestfor: tipId,
          popovertarget: tipId,
          popovertargetaction: "show",
        } as Record<string, string>)}
      >
        <span>{isStockWatch ? "Any (Restock)" : formatMoney(displayTarget)}</span>
        <span className="target-hint-icon" aria-hidden="true">?</span>
      </button>
      <div
        id={tipId}
        role="tooltip"
        {...({ popover: "hint" } as Record<string, string>)}
        className="target-tip"
      >
        <strong style={{ display: "block", marginBottom: "0.25rem", fontSize: "0.82rem" }}>
          Target Price Reasoning
        </strong>
        <ul style={{ margin: 0, paddingLeft: "1rem", display: "flex", flexDirection: "column", gap: "0.2rem" }}>
          {lines.map((line, i) => (
            <li key={i}>{line}</li>
          ))}
        </ul>
      </div>
    </span>
  );
}

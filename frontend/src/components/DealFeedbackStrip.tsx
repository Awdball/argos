import { HintButton } from "./HintButton";

interface DealFeedbackStripProps {
  listingId: number;
  compact?: boolean;
  onFeedback: (listingId: number, action: string) => void | Promise<void>;
}

/** Shared listing feedback bar across watch cards, deals feed, and inspect dialog. */
export function DealFeedbackStrip({ listingId, compact = false, onFeedback }: DealFeedbackStripProps) {
  return (
    <div className="feedback-strip">
      <HintButton
        className="btn btn-sm btn-teal"
        hint="Confirm this is a genuine deal without hiding it."
        onClick={() => void onFeedback(listingId, "great_deal")}
      >
        Great deal
      </HintButton>
      <HintButton
        className="btn btn-sm"
        hint="Hide at this price and only re-alert if the price drops 15% or more."
        onClick={() => void onFeedback(listingId, "too_expensive")}
      >
        Too high
      </HintButton>
      <HintButton
        className="btn btn-sm"
        hint="Permanently hide this listing as a mismatched item or spam."
        onClick={() => void onFeedback(listingId, "wrong_item")}
      >
        Wrong item
      </HintButton>
      <HintButton
        className="btn btn-sm"
        hint="Remove this listing immediately because it is sold, out of stock, or a dead 404 link."
        onClick={() => void onFeedback(listingId, "expired")}
      >
        Dead Link
      </HintButton>
      {!compact ? (
        <>
          <HintButton
            className="btn btn-sm"
            hint="Temporarily snooze this listing for 14 days without changing your price targets."
            onClick={() => void onFeedback(listingId, "snooze_timing")}
          >
            Snooze 14d
          </HintButton>
          <HintButton
            className="btn btn-sm"
            hint="Mark this item as bought, log the price benchmark, and archive the watch."
            onClick={() => void onFeedback(listingId, "bought")}
          >
            Bought
          </HintButton>
        </>
      ) : null}
    </div>
  );
}

import { useId, type ButtonHTMLAttributes } from "react";

interface HintButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  hint: string;
}

/** Action button paired with an accessible hover/focus/long-press popover tooltip. */
export function HintButton({ hint, type = "button", children, ...rest }: HintButtonProps) {
  const tipId = useId();
  return (
    <>
      <button
        type={type}
        aria-describedby={tipId}
        {...rest}
        {...({ interestfor: tipId } as Record<string, string>)}
      >
        {children}
      </button>
      <div
        id={tipId}
        role="tooltip"
        {...({ popover: "hint" } as Record<string, string>)}
        className="action-tip"
      >
        {hint}
      </div>
    </>
  );
}

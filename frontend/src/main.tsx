import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import "./styles/app.css";
import "./styles/themes.css";

// Switch toggletips to popover="auto" on browsers where popover="hint" falls back to "manual" (e.g. Safari)
const popoverProbe = document.createElement("div");
popoverProbe.popover = "hint";
if (popoverProbe.popover !== "hint") {
  document.addEventListener(
    "beforetoggle",
    (evt) => {
      const target = evt.target;
      const e = evt as ToggleEvent;
      if (!(target instanceof HTMLElement)) return;
      const isToggletip =
        target.getAttribute("popover") === "hint" &&
        target.id &&
        document.querySelector(`[popovertarget="${CSS.escape(target.id)}"]`);
      if (e.newState === "open" && isToggletip) {
        target.popover = "auto";
      }
    },
    true
  );
}

// Keep aria-expanded synchronized from toggle events on popover tooltips
document.addEventListener(
  "toggle",
  (evt) => {
    const target = evt.target;
    if (!(target instanceof HTMLElement) || !target.id) return;
    if (target.getAttribute("popover") !== "hint" && target.getAttribute("role") !== "tooltip") return;
    const isOpen = target.matches(":popover-open");
    document
      .querySelectorAll(`[interestfor="${CSS.escape(target.id)}"]`)
      .forEach((trigger) => {
        if (trigger.hasAttribute("popovertarget") || trigger.hasAttribute("commandfor")) {
          trigger.setAttribute("aria-expanded", String(isOpen));
        }
      });
  },
  true
);

async function loadProgressivePolyfills() {
  if (!Object.hasOwn(HTMLElement.prototype, "popover")) {
    await import("@oddbird/popover-polyfill");
  }
  if (!("interestForElement" in HTMLButtonElement.prototype)) {
    await import("interestfor");
  }
}

void loadProgressivePolyfills();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>
);

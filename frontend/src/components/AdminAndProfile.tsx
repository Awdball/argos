import { useEffect, useState, type FormEvent } from "react";
import { apiJson, formatRelativeTime } from "../lib/api";
import type { AiEndpointsState, AuthState, DashboardPayload, InviteRecord, UserProfile } from "../types";
import { NativeDialog } from "./NativeDialog";

interface ThemeOption {
  id: string;
  label: string;
  subtitle: string;
  swatch: string;
  scheme: "light dark" | "light" | "dark";
}

export const ARGOS_THEMES: ThemeOption[] = [
  { id: "system", label: "System Auto", subtitle: "OS light / dark", swatch: "linear-gradient(135deg, #f6f4ef 50%, #141311 50%)", scheme: "light dark" },
  { id: "light", label: "Argos Light", subtitle: "Warm paper", swatch: "#f6f4ef", scheme: "light" },
  { id: "dark", label: "Argos Dark", subtitle: "Neutral charcoal", swatch: "#1d1c19", scheme: "dark" },
  { id: "cyber", label: "Cyber Slate", subtitle: "Electric cyan", swatch: "#00a8e8", scheme: "dark" },
  { id: "gruvbox", label: "Gruvbox", subtitle: "Warm retro", swatch: "#fe8019", scheme: "dark" },
  { id: "solarized", label: "Solarized", subtitle: "Deep teal", swatch: "#2aa198", scheme: "dark" },
  { id: "e-ink", label: "E-Ink Paper", subtitle: "Zero-motion ink", swatch: "#ffffff", scheme: "light" },
  { id: "e-ink-dark", label: "E-Ink Dark", subtitle: "Mono charcoal", swatch: "#e0e0e0", scheme: "dark" },
  { id: "nord", label: "Nord", subtitle: "Arctic frost", swatch: "#88c0d0", scheme: "dark" },
  { id: "catppuccin-mocha", label: "Catppuccin", subtitle: "Mocha pastel", swatch: "#cba6f7", scheme: "dark" },
  { id: "tokyo-night", label: "Tokyo Night", subtitle: "Indigo storm", swatch: "#7aa2f7", scheme: "dark" },
  { id: "dracula", label: "Dracula", subtitle: "Vampire dark", swatch: "#bd93f9", scheme: "dark" },
  { id: "rose-pine", label: "Rosé Pine", subtitle: "Rose & gold", swatch: "#ebbcba", scheme: "dark" },
  { id: "everforest", label: "Everforest", subtitle: "Sage forest", swatch: "#a7c080", scheme: "dark" },
  { id: "amber-crt", label: "Amber CRT", subtitle: "P3 phosphor", swatch: "#ffb000", scheme: "dark" },
  { id: "parchment", label: "Parchment", subtitle: "Sepia & vellum", swatch: "#d8c39e", scheme: "light" },
];

export function applyArgosTheme(themeId: string): void {
  const found = ARGOS_THEMES.find((t) => t.id === themeId) || ARGOS_THEMES[0];
  if (found.id === "system") {
    document.documentElement.removeAttribute("data-theme");
  } else {
    document.documentElement.setAttribute("data-theme", found.id);
  }
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) meta.setAttribute("content", found.scheme);
}

interface ProfileDialogProps {
  open: boolean;
  auth: AuthState;
  onClose: () => void;
  onSaved: () => void;
  notify: (msg: string) => void;
}

export function ProfileDialog({ open, auth, onClose, onSaved, notify }: ProfileDialogProps) {
  const user = auth.user;
  const [displayName, setDisplayName] = useState("");
  const [postal, setPostal] = useState("");
  const [homeCity, setHomeCity] = useState("");
  const [clSite, setClSite] = useState("");
  const [fbCity, setFbCity] = useState("");
  const [tgChat, setTgChat] = useState("");
  const [poUserKey, setPoUserKey] = useState("");
  const [poDevice, setPoDevice] = useState("");
  const [poAppToken, setPoAppToken] = useState("");
  const [poTokenDirty, setPoTokenDirty] = useState(false);
  const [testingChannel, setTestingChannel] = useState<"pushover" | "telegram" | null>(null);
  const [newPassword, setNewPassword] = useState("");
  const [activeTheme, setActiveTheme] = useState<string>("system");
  const [apiToken, setApiToken] = useState("");
  const [freshCodes, setFreshCodes] = useState<string[] | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!open || !user) return;
    setDisplayName(user.display_name);
    setPostal(user.home_postal);
    setHomeCity(user.home_city || "");
    setClSite(user.craigslist_site);
    setFbCity(user.facebook_city_slug);
    setTgChat(user.telegram_chat_id ? String(user.telegram_chat_id) : "");
    setPoUserKey(user.pushover_user_key || "");
    setPoDevice(user.pushover_device || "");
    setPoAppToken("");
    setPoTokenDirty(false);
    setNewPassword("");
    setFreshCodes(null);
    const stored = localStorage.getItem("argos-theme") || "system";
    setActiveTheme(ARGOS_THEMES.some((t) => t.id === stored) ? stored : "system");
    apiJson<{ api_token: string }>("/api/extension/bootstrap")
      .then((res) => setApiToken(res.api_token))
      .catch(() => {});
  }, [open, user]);

  function selectTheme(nextThemeId: string) {
    setActiveTheme(nextThemeId);
    applyArgosTheme(nextThemeId);
    try {
      if (nextThemeId === "system") localStorage.removeItem("argos-theme");
      else localStorage.setItem("argos-theme", nextThemeId);
    } catch {
      // ignore storage failure
    }
  }

  async function saveProfile(e: FormEvent) {
    e.preventDefault();
    if (!user) return;
    setSaving(true);
    try {
      const payload: Record<string, unknown> = {
        display_name: displayName.trim(),
        home_postal: postal.trim(),
        home_city: homeCity.trim(),
        craigslist_site: clSite.trim(),
        facebook_city_slug: fbCity.trim(),
        telegram_chat_id: tgChat.trim() ? Number(tgChat.trim()) : null,
        pushover_user_key: poUserKey.trim(),
        pushover_device: poDevice.trim(),
      };
      if (poTokenDirty) payload.pushover_api_token = poAppToken.trim();
      if (newPassword.trim()) payload.password = newPassword;
      await apiJson(`/api/users/${user.id}`, {
        method: "PATCH",
        body: JSON.stringify(payload),
      });
      notify("Profile saved.");
      onSaved();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Could not save profile");
    } finally {
      setSaving(false);
    }
  }

  async function saveAndTestNotification(channel: "pushover" | "telegram") {
    if (!user) return;
    setTestingChannel(channel);
    try {
      const notifPatch: Record<string, unknown> =
        channel === "pushover"
          ? {
              pushover_user_key: poUserKey.trim(),
              pushover_device: poDevice.trim(),
              ...(poTokenDirty ? { pushover_api_token: poAppToken.trim() } : {}),
            }
          : {
              telegram_chat_id: tgChat.trim() ? Number(tgChat.trim()) : null,
            };
      await apiJson(`/api/users/${user.id}`, {
        method: "PATCH",
        body: JSON.stringify(notifPatch),
      });
      await apiJson("/api/notifications/test", {
        method: "POST",
        body: JSON.stringify({ channel }),
      });
      notify(channel === "pushover" ? "Test Pushover notification sent!" : "Test Telegram message sent!");
      onSaved();
    } catch (err) {
      notify(err instanceof Error ? err.message : `Could not send ${channel} test notification`);
    } finally {
      setTestingChannel(null);
    }
  }

  async function regenCodes() {
    try {
      const res = await apiJson<{ recovery_codes: string[] }>(
        "/api/auth/recovery-codes/regenerate",
        { method: "POST" }
      );
      setFreshCodes(res.recovery_codes);
      notify("Generated 8 new one-time recovery codes.");
    } catch (err) {
      notify(err instanceof Error ? err.message : "Failed to regenerate codes");
    }
  }

  return (
    <NativeDialog open={open} onClose={onClose} titleId="profile-dlg-title" title="Account & Settings">
      {user ? (
        <div style={{ display: "flex", flexDirection: "column", gap: "1.25rem" }}>
          <form onSubmit={saveProfile}>
            {user.email || auth.auth_method === "cf_access" ? (
              <p style={{ marginTop: 0, fontSize: "0.86rem", color: "var(--text-muted)" }}>
                Cloudflare SSO Email: <strong>{user.email || "Active session"}</strong>
                {auth.auth_method === "cf_access" ? " · Signed in via Cloudflare Access" : ""}
              </p>
            ) : null}
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(200px, 1fr))", gap: "0.75rem" }}>
              <div className="field">
                <label htmlFor="prof-name">Display name</label>
                <input id="prof-name" type="text" required value={displayName} onChange={(e) => setDisplayName(e.target.value)} />
              </div>
              <div className="field">
                <label htmlFor="prof-postal">ZIP / Postal code</label>
                <input id="prof-postal" type="text" value={postal} onChange={(e) => setPostal(e.target.value)} />
              </div>
              <div className="field">
                <label htmlFor="prof-city">Town / City</label>
                <input id="prof-city" type="text" placeholder="e.g., Austin, TX" value={homeCity} onChange={(e) => setHomeCity(e.target.value)} />
              </div>
              <div className="field">
                <label htmlFor="prof-cl">Craigslist city slug</label>
                <input id="prof-cl" type="text" value={clSite} onChange={(e) => setClSite(e.target.value)} />
              </div>
              <div className="field">
                <label htmlFor="prof-fb">Facebook Marketplace city</label>
                <input id="prof-fb" type="text" value={fbCity} onChange={(e) => setFbCity(e.target.value)} />
              </div>

              <div className="field">
                <label htmlFor="prof-pw">Change password (optional)</label>
                <input
                  id="prof-pw"
                  type="password"
                  minLength={8}
                  autoComplete="new-password"
                  placeholder="Leave blank to keep current"
                  value={newPassword}
                  onChange={(e) => setNewPassword(e.target.value)}
                />
              </div>
            </div>
            <button type="submit" className="btn btn-primary" disabled={saving}>
              {saving ? "Saving..." : "Save Profile"}
            </button>
          </form>

          <div className="panel">
            <h2 style={{ marginTop: 0, marginBottom: "0.35rem", fontSize: "1rem" }}>
              Deal Notifications (Pushover &amp; Telegram)
            </h2>
            <p style={{ marginTop: 0, fontSize: "0.84rem", color: "var(--text-muted)" }}>
              Configure Pushover, Telegram, or both to get instant alerts when a watch hits your target price.
            </p>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(250px, 1fr))", gap: "0.85rem" }}>
              <div style={{ border: "1px solid var(--border)", borderRadius: "8px", padding: "0.8rem" }}>
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.5rem", marginBottom: "0.5rem" }}>
                  <strong>Pushover</strong>
                  <a href="https://pushover.net/" target="_blank" rel="noreferrer" style={{ fontSize: "0.82rem" }}>
                    pushover.net ↗
                  </a>
                </div>
                <div className="field">
                  <label htmlFor="prof-po-user">Pushover User Key</label>
                  <input
                    id="prof-po-user"
                    type="text"
                    placeholder="30-char User Key"
                    value={poUserKey}
                    onChange={(e) => setPoUserKey(e.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="prof-po-dev">Device Name (optional)</label>
                  <input
                    id="prof-po-dev"
                    type="text"
                    placeholder="Blank = all your devices"
                    value={poDevice}
                    onChange={(e) => setPoDevice(e.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="prof-po-tok">
                    App API Token{" "}
                    {auth.notifications?.pushover_server_app_configured
                      ? "(optional override)"
                      : user.has_pushover_api_token
                        ? "(saved — leave blank to keep)"
                        : "(required if no server key)"}
                  </label>
                  <input
                    id="prof-po-tok"
                    type="password"
                    autoComplete="off"
                    placeholder={
                      user.has_pushover_api_token
                        ? "Saved (enter to replace)"
                        : auth.notifications?.pushover_server_app_configured
                          ? "Server token active"
                          : "From pushover.net/apps/build"
                    }
                    value={poAppToken}
                    onChange={(e) => {
                      setPoAppToken(e.target.value);
                      setPoTokenDirty(true);
                    }}
                  />
                </div>
                <div style={{ display: "flex", gap: "0.5rem", alignItems: "center", flexWrap: "wrap" }}>
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={testingChannel === "pushover" || !poUserKey.trim()}
                    onClick={() => void saveAndTestNotification("pushover")}
                  >
                    {testingChannel === "pushover" ? "Sending..." : "Save & Test Pushover"}
                  </button>
                  {user.has_pushover_api_token ? (
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => {
                        setPoAppToken("");
                        setPoTokenDirty(true);
                        notify("App token will clear on save.");
                      }}
                    >
                      Clear Token
                    </button>
                  ) : null}
                </div>
                <details style={{ marginTop: "0.65rem", fontSize: "0.81rem", color: "var(--text-muted)" }}>
                  <summary style={{ cursor: "pointer", fontWeight: 600 }}>How to configure on your device</summary>
                  <ol style={{ margin: "0.45rem 0 0", paddingLeft: "1.15rem", lineHeight: 1.45 }}>
                    <li>
                      Install the Pushover app (<a href="https://pushover.net/clients" target="_blank" rel="noreferrer">iOS / Android / Desktop</a>) and sign in (30-day free trial).
                    </li>
                    <li>
                      Copy <strong>Your User Key</strong> from your <a href="https://pushover.net/" target="_blank" rel="noreferrer">Pushover dashboard</a> and paste it above.
                    </li>
                    <li>
                      {auth.notifications?.pushover_server_app_configured
                        ? "Optional: enter a Device Name from Pushover to target one device."
                        : <>Create an application at <a href="https://pushover.net/apps/build" target="_blank" rel="noreferrer">pushover.net/apps/build</a> and paste its API Token above (unless the admin configures a shared server token).</>}
                    </li>
                    <li>Click <strong>Save &amp; Test Pushover</strong> to confirm alerts reach your device.</li>
                  </ol>
                </details>
              </div>

              <div style={{ border: "1px solid var(--border)", borderRadius: "8px", padding: "0.8rem" }}>
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.5rem", marginBottom: "0.5rem" }}>
                  <strong>Telegram</strong>
                  <a href="https://t.me/awdargos_bot" target="_blank" rel="noreferrer" style={{ fontSize: "0.82rem" }}>
                    @awdargos_bot ↗
                  </a>
                </div>
                <div className="field">
                  <label htmlFor="prof-tg">Telegram Chat ID</label>
                  <input
                    id="prof-tg"
                    type="text"
                    inputMode="numeric"
                    placeholder="e.g., 123456789"
                    value={tgChat}
                    onChange={(e) => setTgChat(e.target.value)}
                  />
                </div>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={testingChannel === "telegram" || !tgChat.trim()}
                  onClick={() => void saveAndTestNotification("telegram")}
                >
                  {testingChannel === "telegram" ? "Sending..." : "Save & Test Telegram"}
                </button>
                <details style={{ marginTop: "0.65rem", fontSize: "0.81rem", color: "var(--text-muted)" }}>
                  <summary style={{ cursor: "pointer", fontWeight: 600 }}>How to configure on your device</summary>
                  <ol style={{ margin: "0.45rem 0 0", paddingLeft: "1.15rem", lineHeight: 1.45 }}>
                    <li>
                      Install <a href="https://telegram.org/" target="_blank" rel="noreferrer">Telegram</a> on your phone or desktop.
                    </li>
                    <li>
                      Open <a href="https://t.me/awdargos_bot" target="_blank" rel="noreferrer">@awdargos_bot</a> and tap <strong>Start</strong> (or send <code>/id</code>) — the bot replies with your numeric Chat ID.
                    </li>
                    <li>Paste that Chat ID above and click <strong>Save &amp; Test Telegram</strong>.</li>
                  </ol>
                </details>
              </div>
            </div>
          </div>

          <div className="panel">
            <h2 style={{ marginTop: 0, fontSize: "1rem" }}>Theme &amp; Appearance</h2>
            <div className="theme-grid" role="radiogroup" aria-label="Color themes">
              {ARGOS_THEMES.map((t) => (
                <button
                  key={t.id}
                  type="button"
                  role="radio"
                  aria-checked={activeTheme === t.id}
                  className="theme-card"
                  onClick={() => selectTheme(t.id)}
                >
                  <span className="theme-swatch" style={{ background: t.swatch }} />
                  <span>
                    <span className="theme-title" style={{ display: "block" }}>{t.label}</span>
                    <span className="theme-desc" style={{ display: "block" }}>{t.subtitle}</span>
                  </span>
                </button>
              ))}
            </div>
          </div>

          <div className="panel">
            <h2 style={{ marginTop: 0, fontSize: "1rem" }}>Recovery Codes &amp; Browser Extension Token</h2>
            <p style={{ margin: "0 0 0.6rem", fontSize: "0.86rem", color: "var(--text-muted)" }}>
              Remaining unused recovery codes: <strong>{auth.remaining_recovery_codes}</strong>
            </p>
            <button type="button" className="btn btn-sm" onClick={() => void regenCodes()}>
              Regenerate 8 Recovery Codes
            </button>

            {freshCodes ? (
              <div className="recovery-grid">
                {freshCodes.map((c) => (
                  <div key={c} className="recovery-code-box mono">
                    {c}
                  </div>
                ))}
              </div>
            ) : null}

            {apiToken ? (
              <div style={{ marginTop: "0.9rem" }}>
                <label htmlFor="prof-api-token" style={{ fontSize: "0.84rem", fontWeight: 600, display: "block", marginBottom: "0.25rem" }}>
                  Browser Extension / CLI API Token
                </label>
                <div style={{ display: "flex", gap: "0.5rem" }}>
                  <input id="prof-api-token" type="text" readOnly value={apiToken} className="mono" style={{ flex: 1, fontSize: "0.82rem" }} />
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => {
                      void navigator.clipboard.writeText(apiToken);
                      notify("API token copied.");
                    }}
                  >
                    Copy
                  </button>
                </div>
              </div>
            ) : null}
          </div>
        </div>
      ) : null}
    </NativeDialog>
  );
}

interface AdminViewProps {
  dashboard: DashboardPayload;
  onRefresh: () => void;
  notify: (msg: string) => void;
}

export function AdminView({ dashboard, onRefresh, notify }: AdminViewProps) {
  const [invites, setInvites] = useState<InviteRecord[]>([]);
  const [invEmail, setInvEmail] = useState("");
  const [invLabel, setInvLabel] = useState("");
  const [invMaxUses, setInvMaxUses] = useState("1");
  const [createdInviteUrl, setCreatedInviteUrl] = useState("");
  const [cfAllowEmails, setCfAllowEmails] = useState<string[] | null>(null);
  const [cfProtectedEmails, setCfProtectedEmails] = useState<string[]>([]);
  const [cfAddEmail, setCfAddEmail] = useState("");
  const [resetUrlResult, setResetUrlResult] = useState("");
  const [validating, setValidating] = useState(false);
  const [valReport, setValReport] = useState<{
    ok: boolean;
    summary: { total: number; passed: number; failed: number };
    synthetic_checks: Array<{ name: string; passed: boolean; detail: string; duration_ms: number }>;
    live_audit_checks: Array<{ name: string; passed: boolean; detail: string; duration_ms: number }>;
  } | null>(null);
  const [aiState, setAiState] = useState<AiEndpointsState | null>(null);
  const [selectedEpId, setSelectedEpId] = useState("local-ollama");
  const [epName, setEpName] = useState("");
  const [epBaseUrl, setEpBaseUrl] = useState("");
  const [epModel, setEpModel] = useState("");
  const [epFormat, setEpFormat] = useState<"auto" | "ollama" | "openai">("auto");
  const [epApiKey, setEpApiKey] = useState("");
  const [epKeyDirty, setEpKeyDirty] = useState(false);
  const [epClearKey, setEpClearKey] = useState(false);
  const [epFeatures, setEpFeatures] = useState<Record<string, boolean>>({ induction: true, deal_vetting: true });
  const [aiSaving, setAiSaving] = useState(false);
  const [aiTesting, setAiTesting] = useState(false);
  const [aiTestResult, setAiTestResult] = useState<{ ok: boolean; detail: string } | null>(null);

  function syncEditorFromEndpoint(state: AiEndpointsState, epId: string) {
    setSelectedEpId(epId);
    const ep = state.endpoints.find((e) => e.id === epId);
    setAiTestResult(null);
    if (!ep) return;
    setEpName(ep.name);
    setEpBaseUrl(ep.base_url);
    setEpModel(ep.model);
    setEpFormat(ep.api_format || "auto");
    setEpApiKey("");
    setEpKeyDirty(false);
    setEpClearKey(false);
    setEpFeatures({ induction: true, deal_vetting: true, ...(ep.authorized_features || {}) });
  }

  async function loadInvites() {
    try {
      const [rows, cfRes, aiRes] = await Promise.all([
        apiJson<InviteRecord[]>("/api/invites"),
        apiJson<{ configured: boolean; emails: string[]; protected_emails?: string[] }>(
          "/api/cloudflare/allow-emails"
        ).catch(() => null),
        apiJson<AiEndpointsState>("/api/admin/ai-endpoints").catch(() => null),
      ]);
      setInvites(rows);
      if (cfRes?.configured) {
        setCfAllowEmails(cfRes.emails);
        setCfProtectedEmails((cfRes.protected_emails || []).map((e) => e.toLowerCase()));
      }
      if (aiRes) {
        setAiState(aiRes);
        const firstEditable = aiRes.endpoints.some((e) => e.id === aiRes.active_endpoint_id)
          ? aiRes.active_endpoint_id
          : aiRes.endpoints[0]?.id || "local-ollama";
        syncEditorFromEndpoint(aiRes, firstEditable);
      }
    } catch {
      // ignore if not admin
    }
  }

  useEffect(() => {
    void loadInvites();
  }, []);

  async function createInvite(e: FormEvent) {
    e.preventDefault();
    try {
      const res = await apiJson<{
        invite_url: string;
        invite_mode?: string;
        invited_email?: string | null;
        cf_access_synced?: boolean;
        cf_access_error?: string;
      }>("/api/invites", {
        method: "POST",
        body: JSON.stringify({
          invited_email: invEmail.trim(),
          label: invLabel.trim(),
          max_uses: Number(invMaxUses) || 1,
          expires_hours: 168,
        }),
      });
      setCreatedInviteUrl(res.invite_url);
      setInvEmail("");
      setInvLabel("");
      if (res.invited_email && res.cf_access_synced) {
        notify(`Invite created and ${res.invited_email} added to Cloudflare Access!`);
      } else if (res.invited_email && res.cf_access_error) {
        notify(`Invite created, but Cloudflare sync failed: ${res.cf_access_error}`);
      } else if (res.invite_mode === "worker_edge") {
        notify("Self-serve invite link created — your friend can enter their own email on arrival.");
      } else {
        notify("Invite link created.");
      }
      await loadInvites();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Could not create invite");
    }
  }

  async function addAllowEmail(e: FormEvent) {
    e.preventDefault();
    if (!cfAddEmail.trim()) return;
    try {
      const res = await apiJson<{ email: string }>("/api/cloudflare/allow-email", {
        method: "POST",
        body: JSON.stringify({ email: cfAddEmail.trim() }),
      });
      setCfAddEmail("");
      notify(`Added ${res.email} to Cloudflare Access.`);
      await loadInvites();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Could not add email to Cloudflare Access");
    }
  }

  async function revokeInvite(id: number) {
    const res = await apiJson<{ cf_access_removed?: boolean }>(`/api/invites/${id}`, { method: "DELETE" });
    notify(
      res.cf_access_removed
        ? "Invite revoked and unredeemed email removed from Cloudflare Access."
        : "Invite revoked."
    );
    await loadInvites();
  }

  async function clearInactiveInvites() {
    const res = await apiJson<{ deleted: number }>("/api/invites/cleanup", { method: "DELETE" });
    notify(`Cleared ${res.deleted} inactive invite(s).`);
    await loadInvites();
  }

  async function removeAllowEmail(email: string) {
    if (!window.confirm(`Remove ${email} from Cloudflare Access?`)) return;
    try {
      await apiJson(`/api/cloudflare/allow-email?email=${encodeURIComponent(email)}`, {
        method: "DELETE",
      });
      notify(`Removed ${email} from Cloudflare Access.`);
      await loadInvites();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Could not remove email");
    }
  }

  async function deleteUserAccount(u: UserProfile) {
    if (
      !window.confirm(
        `Delete @${u.username} (${u.display_name}), their watches, and revoke their Cloudflare Access email?`
      )
    ) {
      return;
    }
    try {
      const res = await apiJson<{ deleted_watches: number; cf_access_removed: boolean }>(
        `/api/users/${u.id}?revoke_cf_access=true`,
        { method: "DELETE" }
      );
      notify(
        `Deleted @${u.username} (${res.deleted_watches} watch${res.deleted_watches === 1 ? "" : "es"} removed${
          res.cf_access_removed ? ", Cloudflare access revoked" : ""
        }).`
      );
      await loadInvites();
      onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : "Could not delete user");
    }
  }

  async function createResetLink(u: UserProfile) {
    try {
      const res = await apiJson<{ reset_url: string }>(`/api/users/${u.id}/reset-link`, {
        method: "POST",
      });
      setResetUrlResult(res.reset_url);
      notify(`Created 15-minute reset link for ${u.username}.`);
    } catch (err) {
      notify(err instanceof Error ? err.message : "Failed to create reset link");
    }
  }

  async function runValidationSuite() {
    setValidating(true);
    try {
      const report = await apiJson<NonNullable<typeof valReport>>("/api/admin/validate", {
        method: "POST",
      });
      setValReport(report);
      notify(
        report.ok
          ? `Validation passed: ${report.summary.passed}/${report.summary.total} checks OK.`
          : `Validation found ${report.summary.failed} issue(s) across ${report.summary.total} checks.`
      );
    } catch (err) {
      notify(err instanceof Error ? err.message : "Could not run validation suite");
    } finally {
      setValidating(false);
    }
  }

  async function updateGapStatus(gapId: number, status: string) {
    await apiJson(`/api/provider-gaps/${gapId}`, {
      method: "PATCH",
      body: JSON.stringify({ status }),
    });
    notify(`Gap marked ${status}.`);
    onRefresh();
  }

  const inactiveInviteCount = invites.filter((i) => !i.is_active).length;

  async function saveAiConfig(
    nextActiveId?: string,
    overrideEndpoints?: AiEndpointsState["endpoints"],
    saveAsNew: boolean = false
  ) {
    if (!aiState) return;
    setAiSaving(true);
    try {
      const targetId = saveAsNew ? `ep-${Date.now().toString(36)}` : selectedEpId;
      const activeId = nextActiveId ?? aiState.active_endpoint_id;
      const baseList = overrideEndpoints ?? aiState.endpoints;
      const exists = !saveAsNew && baseList.some((e) => e.id === targetId);
      const cloneSourceId =
        saveAsNew && !epKeyDirty && !epClearKey && baseList.some((e) => e.id === selectedEpId)
          ? selectedEpId
          : "";
      const draftEntry = {
        id: targetId,
        name: epName.trim() || "Custom Preset",
        base_url: epBaseUrl.trim(),
        model: epModel.trim(),
        api_format: epFormat,
        authorized_features: epFeatures,
        ...(epKeyDirty ? { api_key: epApiKey.trim(), clear_api_key: epClearKey } : {}),
        ...(cloneSourceId ? { clone_key_from_id: cloneSourceId } : {}),
      };

      const updatedList =
        activeId === "disabled" && overrideEndpoints === undefined && targetId === "disabled"
          ? baseList
          : exists
            ? baseList.map((ep) => (ep.id === targetId ? { ...ep, ...draftEntry } : ep))
            : [...baseList, draftEntry];

      const res = await apiJson<AiEndpointsState>("/api/admin/ai-endpoints", {
        method: "PUT",
        body: JSON.stringify({
          active_endpoint_id: activeId,
          endpoints: updatedList,
        }),
      });
      setAiState(res);
      const editTarget = res.endpoints.some((e) => e.id === targetId)
        ? targetId
        : res.endpoints[0]?.id || "local-ollama";
      syncEditorFromEndpoint(res, editTarget);
      notify(saveAsNew ? `Saved new preset "${epName.trim() || "Custom Preset"}".` : "AI preset configuration saved.");
    } catch (err) {
      notify(err instanceof Error ? err.message : "Failed to save AI configuration");
    } finally {
      setAiSaving(false);
    }
  }

  function applyPreset(presetId: string) {
    if (!aiState || !presetId) return;
    const p = aiState.presets.find((x) => x.preset_id === presetId);
    if (!p) return;
    const newId = `ep-${Date.now().toString(36)}`;
    setSelectedEpId(newId);
    setEpName(p.name);
    setEpBaseUrl(p.base_url);
    setEpModel(p.model);
    setEpFormat(p.api_format);
    setEpApiKey("");
    setEpKeyDirty(true);
    setEpClearKey(false);
    setEpFeatures({ induction: true, deal_vetting: true });
    setAiTestResult(null);
  }

  async function testSelectedAiEndpoint() {
    setAiTesting(true);
    setAiTestResult(null);
    try {
      const res = await apiJson<{ ok: boolean; detail: string }>("/api/admin/ai-endpoints/test", {
        method: "POST",
        body: JSON.stringify({
          id: selectedEpId,
          name: epName.trim(),
          base_url: epBaseUrl.trim(),
          model: epModel.trim(),
          api_format: epFormat,
          api_key: epKeyDirty ? epApiKey.trim() : "",
        }),
      });
      setAiTestResult(res);
    } catch (err) {
      setAiTestResult({ ok: false, detail: err instanceof Error ? err.message : "Test failed" });
    } finally {
      setAiTesting(false);
    }
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "1.25rem" }}>
      {aiState ? (
        <div className="panel">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.75rem", flexWrap: "wrap", marginBottom: "0.4rem" }}>
            <h2 style={{ margin: 0, fontSize: "1.05rem" }}>AI Endpoints &amp; Feature Authorization</h2>
            <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap" }}>
              <select
                aria-label="Add AI Endpoint Preset"
                value=""
                onChange={(e) => applyPreset(e.target.value)}
                style={{ fontSize: "0.84rem" }}
              >
                <option value="">+ Add new AI / OpenAI endpoint...</option>
                {aiState.presets.map((p) => (
                  <option key={p.preset_id} value={p.preset_id}>
                    {p.name}
                  </option>
                ))}
              </select>
            </div>
          </div>
          <p style={{ marginTop: 0, fontSize: "0.84rem", color: "var(--text-muted)" }}>
            Switch between local Ollama and cloud OpenAI-compatible endpoints (such as Google Gemini)
            without restarting Argos, and choose which AI features are authorized on the active endpoint.
          </p>

          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: "0.75rem", marginBottom: "0.85rem" }}>
            <div className="field" style={{ marginBottom: 0 }}>
              <label htmlFor="ai-active-select">Active Runtime Endpoint</label>
              <select
                id="ai-active-select"
                value={aiState.active_endpoint_id}
                onChange={(e) => {
                  const nextActive = e.target.value;
                  if (nextActive !== "disabled") {
                    syncEditorFromEndpoint(aiState, nextActive);
                  }
                  void saveAiConfig(nextActive);
                }}
              >
                {aiState.endpoints.map((ep) => (
                  <option key={ep.id} value={ep.id}>
                    {ep.name} ({ep.model || "unset"})
                  </option>
                ))}
                <option value="disabled">Disabled (Deterministic Only — No AI Calls)</option>
              </select>
            </div>

            <div className="field" style={{ marginBottom: 0 }}>
              <label htmlFor="ai-edit-select">Saved Named Presets</label>
              <select
                id="ai-edit-select"
                value={aiState.endpoints.some((e) => e.id === selectedEpId) ? selectedEpId : "__new__"}
                onChange={(e) => {
                  if (e.target.value !== "__new__") {
                    syncEditorFromEndpoint(aiState, e.target.value);
                  }
                }}
              >
                {aiState.endpoints.map((ep) => (
                  <option key={ep.id} value={ep.id}>
                    {ep.name}
                  </option>
                ))}
                {!aiState.endpoints.some((e) => e.id === selectedEpId) ? (
                  <option value="__new__">* New: {epName || "Custom Preset"}</option>
                ) : null}
              </select>
            </div>
          </div>

          <div style={{ border: "1px solid var(--border)", borderRadius: "8px", padding: "0.85rem" }}>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(210px, 1fr))", gap: "0.75rem" }}>
              <div className="field" style={{ marginBottom: 0 }}>
                <label htmlFor="ai-ep-name">Preset Name</label>
                <input id="ai-ep-name" type="text" value={epName} onChange={(e) => setEpName(e.target.value)} />
              </div>
              <div className="field" style={{ marginBottom: 0 }}>
                <label htmlFor="ai-ep-format">API Format</label>
                <select
                  id="ai-ep-format"
                  value={epFormat}
                  onChange={(e) => setEpFormat(e.target.value as "auto" | "ollama" | "openai")}
                >
                  <option value="auto">Auto (OpenAI if key set, else Ollama)</option>
                  <option value="openai">OpenAI-Compatible (/chat/completions)</option>
                  <option value="ollama">Native Ollama (/api/chat)</option>
                </select>
              </div>
              <div className="field" style={{ marginBottom: 0 }}>
                <label htmlFor="ai-ep-url">BASE URL</label>
                <input
                  id="ai-ep-url"
                  type="url"
                  placeholder="https://generativelanguage.googleapis.com/v1beta/openai"
                  value={epBaseUrl}
                  onChange={(e) => setEpBaseUrl(e.target.value)}
                />
              </div>
              <div className="field" style={{ marginBottom: 0 }}>
                <label htmlFor="ai-ep-model">MODEL</label>
                <input
                  id="ai-ep-model"
                  type="text"
                  placeholder="gemini-3-flash-preview"
                  value={epModel}
                  onChange={(e) => setEpModel(e.target.value)}
                />
              </div>
              <div className="field" style={{ marginBottom: 0 }}>
                <label htmlFor="ai-ep-key">
                  API_KEY{" "}
                  {aiState.endpoints.find((e) => e.id === selectedEpId)?.has_api_key && !epClearKey
                    ? "(saved — leave blank to keep)"
                    : "(optional for local Ollama)"}
                </label>
                <input
                  id="ai-ep-key"
                  type="password"
                  autoComplete="off"
                  placeholder={
                    aiState.endpoints.find((e) => e.id === selectedEpId)?.has_api_key && !epClearKey
                      ? "Saved (enter to replace)"
                      : "Paste API key"
                  }
                  value={epApiKey}
                  onChange={(e) => {
                    setEpApiKey(e.target.value);
                    setEpKeyDirty(true);
                    setEpClearKey(false);
                  }}
                />
              </div>
            </div>

            <div style={{ marginTop: "0.75rem" }}>
              <div style={{ fontSize: "0.84rem", fontWeight: 600, marginBottom: "0.35rem" }}>
                Authorized AI Elements for this Endpoint
              </div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: "0.5rem 1.25rem" }}>
                {Object.entries(aiState.feature_labels).map(([key, label]) => (
                  <label key={key} className="checkbox-row">
                    <input
                      type="checkbox"
                      checked={epFeatures[key] !== false}
                      onChange={(e) =>
                        setEpFeatures((prev) => ({
                          ...prev,
                          [key]: e.target.checked,
                        }))
                      }
                    />
                    {label}
                  </label>
                ))}
              </div>
            </div>

            <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", alignItems: "center", marginTop: "0.85rem" }}>
              <button
                type="button"
                className="btn btn-primary btn-sm"
                disabled={aiSaving || !epName.trim()}
                onClick={() => void saveAiConfig(selectedEpId)}
              >
                {aiSaving ? "Saving..." : "Save & Activate"}
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={aiSaving || !epName.trim()}
                onClick={() => void saveAiConfig(aiState.active_endpoint_id)}
              >
                Save Preset
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={aiSaving || !epName.trim()}
                onClick={() => void saveAiConfig(aiState.active_endpoint_id, undefined, true)}
              >
                Save as New Preset
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={aiTesting || !epBaseUrl.trim() || !epModel.trim()}
                onClick={() => void testSelectedAiEndpoint()}
              >
                {aiTesting ? "Testing..." : "Test Connection"}
              </button>
              {aiState.endpoints.find((e) => e.id === selectedEpId)?.has_api_key ? (
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => {
                    setEpApiKey("");
                    setEpKeyDirty(true);
                    setEpClearKey(true);
                    notify("API key will clear on save.");
                  }}
                >
                  Clear API Key
                </button>
              ) : null}
              {aiState.endpoints.length > 1 && aiState.endpoints.some((e) => e.id === selectedEpId) ? (
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => {
                    const remaining = aiState.endpoints.filter((e) => e.id !== selectedEpId);
                    const nextActive =
                      aiState.active_endpoint_id === selectedEpId
                        ? remaining[0]?.id || "disabled"
                        : aiState.active_endpoint_id;
                    void saveAiConfig(nextActive, remaining);
                  }}
                >
                  Remove Endpoint
                </button>
              ) : null}
              {aiTestResult ? (
                <span
                  style={{
                    fontSize: "0.82rem",
                    color: aiTestResult.ok ? "var(--accent, #16a34a)" : "#dc2626",
                    fontWeight: 600,
                  }}
                >
                  {aiTestResult.ok ? "OK: " : "Failed: "}
                  {aiTestResult.detail}
                </span>
              ) : null}
            </div>
          </div>
        </div>
      ) : null}

      <div className="panel">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.75rem", flexWrap: "wrap", marginBottom: "0.4rem" }}>
          <h2 style={{ margin: 0, fontSize: "1.05rem" }}>Invite Friends &amp; Family</h2>
          {inactiveInviteCount > 0 ? (
            <button type="button" className="btn btn-sm" onClick={() => void clearInactiveInvites()}>
              Clear Inactive ({inactiveInviteCount})
            </button>
          ) : null}
        </div>
        <p style={{ marginTop: 0, fontSize: "0.84rem", color: "var(--text-muted)" }}>
          Leave email blank to generate a self-serve Cloudflare edge invite link (recommended —
          invitees enter their own email securely before hitting your server), or enter their email
          to pre-authorize them immediately.
        </p>
        <form onSubmit={createInvite} style={{ display: "flex", flexWrap: "wrap", gap: "0.75rem", alignItems: "end" }}>
          <div className="field" style={{ marginBottom: 0, flex: "1 1 220px" }}>
            <label htmlFor="inv-email">Invitee Email (optional)</label>
            <input
              id="inv-email"
              type="email"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              placeholder="Optional — leave blank for self-serve"
              value={invEmail}
              onChange={(e) => setInvEmail(e.target.value)}
            />
          </div>
          <div className="field" style={{ marginBottom: 0, flex: "1 1 160px" }}>
            <label htmlFor="inv-lbl">Name / Note (optional)</label>
            <input id="inv-lbl" type="text" placeholder="e.g., Sarah" value={invLabel} onChange={(e) => setInvLabel(e.target.value)} />
          </div>
          <div className="field" style={{ marginBottom: 0, width: "100px" }}>
            <label htmlFor="inv-uses">Max uses</label>
            <input id="inv-uses" type="number" min={1} max={50} value={invMaxUses} onChange={(e) => setInvMaxUses(e.target.value)} />
          </div>
          <button type="submit" className="btn btn-primary">
            Generate Invite Link
          </button>
        </form>

        {createdInviteUrl ? (
          <div style={{ marginTop: "0.85rem", display: "flex", gap: "0.5rem", alignItems: "center" }}>
            <input type="text" readOnly value={createdInviteUrl} className="mono" style={{ flex: 1, fontSize: "0.84rem" }} />
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => {
                void navigator.clipboard.writeText(createdInviteUrl);
                notify("Invite URL copied.");
              }}
            >
              Copy URL
            </button>
          </div>
        ) : null}

        {invites.length > 0 ? (
          <div className="table-wrapper" style={{ marginTop: "1rem" }} tabIndex={0} role="region" aria-label="Invites">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Label</th>
                  <th>Invited Email</th>
                  <th>Uses</th>
                  <th>Status</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {invites.map((inv) => (
                  <tr key={inv.id}>
                    <td data-label="Label">{inv.label || `Invite #${inv.id}`}</td>
                    <td data-label="Email">{inv.invited_email || "—"}</td>
                    <td data-label="Uses" className="num">
                      {inv.uses_count} / {inv.max_uses}
                    </td>
                    <td data-label="Status">
                      {inv.status
                        ? inv.status.charAt(0).toUpperCase() + inv.status.slice(1)
                        : inv.is_active
                          ? "Active"
                          : "Inactive"}
                    </td>
                    <td data-label="Action">
                      {inv.is_active ? (
                        <button type="button" className="btn btn-sm" onClick={() => void revokeInvite(inv.id)}>
                          Revoke
                        </button>
                      ) : (
                        "—"
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
      </div>

      {cfAllowEmails ? (
        <div className="panel">
          <h2 style={{ marginTop: 0, fontSize: "1.05rem" }}>Cloudflare Access Allowed Emails ({cfAllowEmails.length})</h2>
          <p style={{ marginTop: 0, fontSize: "0.84rem", color: "var(--text-muted)" }}>
            Emails authorized to receive One-time PINs at <span className="mono">argos.awdball.com</span>:
          </p>
          <div style={{ display: "flex", flexWrap: "wrap", gap: "0.4rem", marginBottom: "0.75rem" }}>
            {cfAllowEmails.map((em) => {
              const isProtected = cfProtectedEmails.includes(em.toLowerCase());
              return (
                <span key={em} className="badge mono" style={{ display: "inline-flex", alignItems: "center", gap: "0.35rem" }}>
                  <span>{em}</span>
                  {!isProtected ? (
                    <button
                      type="button"
                      aria-label={`Remove ${em} from Cloudflare Access`}
                      title="Remove from Cloudflare Access"
                      onClick={() => void removeAllowEmail(em)}
                      style={{
                        border: 0,
                        background: "transparent",
                        color: "inherit",
                        cursor: "pointer",
                        padding: 0,
                        lineHeight: 1,
                        fontWeight: 700,
                      }}
                    >
                      ×
                    </button>
                  ) : null}
                </span>
              );
            })}
          </div>
          <form onSubmit={addAllowEmail} style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap" }}>
            <input
              type="email"
              aria-label="Add email directly to Cloudflare Access"
              placeholder="Add email to Cloudflare Access..."
              value={cfAddEmail}
              onChange={(e) => setCfAddEmail(e.target.value)}
              style={{ flex: "1 1 220px", minHeight: "38px" }}
            />
            <button type="submit" className="btn btn-sm">
              Authorize Email
            </button>
          </form>
        </div>
      ) : null}

      <div className="panel">
        <h2 style={{ marginTop: 0, fontSize: "1.05rem" }}>Users &amp; Password Reset Links</h2>
        {resetUrlResult ? (
          <div style={{ marginBottom: "0.75rem", display: "flex", gap: "0.5rem" }}>
            <input type="text" readOnly value={resetUrlResult} className="mono" style={{ flex: 1, fontSize: "0.84rem" }} />
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => {
                void navigator.clipboard.writeText(resetUrlResult);
                notify("Reset link copied.");
              }}
            >
              Copy
            </button>
          </div>
        ) : null}
        <div className="table-wrapper" tabIndex={0} role="region" aria-label="Users">
          <table className="data-table">
            <thead>
              <tr>
                <th>Username</th>
                <th>Display Name</th>
                <th>ZIP / City</th>
                <th>Role</th>
                <th>Recovery</th>
              </tr>
            </thead>
            <tbody>
              {dashboard.users.map((u) => (
                <tr key={u.id}>
                  <td data-label="Username" className="mono">@{u.username}</td>
                  <td data-label="Display Name">{u.display_name}</td>
                  <td data-label="ZIP / City">{u.home_postal} ({u.craigslist_site})</td>
                  <td data-label="Role">{u.is_admin ? "Admin" : "Member"}</td>
                  <td data-label="Recovery" style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
                    <button type="button" className="btn btn-sm" onClick={() => void createResetLink(u)}>
                      15m Reset Link
                    </button>
                    {!u.is_admin ? (
                      <button type="button" className="btn btn-sm btn-danger" onClick={() => void deleteUserAccount(u)}>
                        Delete
                      </button>
                    ) : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      <div className="panel">
        <h2 style={{ marginTop: 0, fontSize: "1.05rem" }}>
          Hermes &amp; Scrapers ({dashboard.summary.providers_configured}/{dashboard.summary.providers_total} ready)
        </h2>
        <p style={{ fontSize: "0.88rem", color: "var(--text-muted)" }}>
          Active Hermes op:{" "}
          <strong>{dashboard.hermes.active ? `${dashboard.hermes.active.operation} — ${dashboard.hermes.active.detail}` : "Idle"}</strong>
        </p>

        <div className="table-wrapper" tabIndex={0} role="region" aria-label="Providers">
          <table className="data-table">
            <thead>
              <tr>
                <th>Provider</th>
                <th>Market</th>
                <th>Status</th>
                <th>Calls (Month)</th>
              </tr>
            </thead>
            <tbody>
              {dashboard.providers.map((p) => (
                <tr key={p.name}>
                  <td data-label="Provider">{p.display_name}</td>
                  <td data-label="Market">{p.market_type}</td>
                  <td data-label="Status">{p.configured ? "Configured" : "Disabled"}</td>
                  <td data-label="Calls" className="num">{p.calls_this_month}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        {dashboard.provider_gaps.length > 0 ? (
          <div className="table-wrapper" style={{ marginTop: "1rem" }} tabIndex={0} role="region" aria-label="Provider gaps">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Domain</th>
                  <th>Sample Item</th>
                  <th>Status</th>
                  <th>Update</th>
                </tr>
              </thead>
              <tbody>
                {dashboard.provider_gaps.map((g) => (
                  <tr key={g.id}>
                    <td data-label="Domain">
                      <strong>{g.domain}</strong>
                      <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                        {g.reason} ({formatRelativeTime(g.last_seen_at)})
                      </div>
                    </td>
                    <td data-label="Sample">{g.sample_item}</td>
                    <td data-label="Status">{g.status}</td>
                    <td data-label="Update">
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => void updateGapStatus(g.id, g.status === "open" ? "resolved" : "open")}
                      >
                        {g.status === "open" ? "Resolve" : "Reopen"}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
      </div>

      <div className="panel">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.75rem", flexWrap: "wrap", marginBottom: "0.4rem" }}>
          <h2 style={{ margin: 0, fontSize: "1.05rem" }}>System Functional Validator</h2>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            disabled={validating}
            onClick={() => void runValidationSuite()}
          >
            {validating ? "Running E2E Suite..." : "Run Functional Audit"}
          </button>
        </div>
        <p style={{ marginTop: 0, fontSize: "0.84rem", color: "var(--text-muted)" }}>
          Runs isolated end-to-end checks (stock restock transitions, user target price override, wishlist retailer link hygiene, API &amp; feedback) plus a live database integrity audit.
        </p>
        {valReport ? (
          <div style={{ display: "flex", flexDirection: "column", gap: "0.65rem" }}>
            <div className="badge-row" style={{ marginTop: 0 }}>
              <span className={`badge ${valReport.ok ? "badge-teal" : "badge-accent"}`}>
                {valReport.summary.passed}/{valReport.summary.total} checks passed
              </span>
            </div>
            <div className="table-wrapper" tabIndex={0} role="region" aria-label="Validation results">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Check</th>
                    <th>Status</th>
                    <th>Time</th>
                    <th>Detail</th>
                  </tr>
                </thead>
                <tbody>
                  {[...valReport.synthetic_checks, ...valReport.live_audit_checks].map((c) => (
                    <tr key={c.name}>
                      <td data-label="Check" className="mono">{c.name}</td>
                      <td data-label="Status">
                        <span className={`badge ${c.passed ? "badge-teal" : "badge-accent"}`}>
                          {c.passed ? "PASS" : "FAIL"}
                        </span>
                      </td>
                      <td data-label="Time" className="num">{c.duration_ms}ms</td>
                      <td data-label="Detail">{c.detail}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}

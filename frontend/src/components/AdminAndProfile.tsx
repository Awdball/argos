import { useEffect, useState, type FormEvent } from "react";
import { apiJson, formatRelativeTime } from "../lib/api";
import type { AuthState, DashboardPayload, InviteRecord, UserProfile } from "../types";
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
      };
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
                <label htmlFor="prof-tg">Telegram Chat ID (optional)</label>
                <input id="prof-tg" type="text" inputMode="numeric" value={tgChat} onChange={(e) => setTgChat(e.target.value)} />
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
  const [cfAddEmail, setCfAddEmail] = useState("");
  const [resetUrlResult, setResetUrlResult] = useState("");

  async function loadInvites() {
    try {
      const [rows, cfRes] = await Promise.all([
        apiJson<InviteRecord[]>("/api/invites"),
        apiJson<{ configured: boolean; emails: string[] }>("/api/cloudflare/allow-emails").catch(() => null),
      ]);
      setInvites(rows);
      if (cfRes?.configured) {
        setCfAllowEmails(cfRes.emails);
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
    await apiJson(`/api/invites/${id}`, { method: "DELETE" });
    notify("Invite revoked.");
    await loadInvites();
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

  async function updateGapStatus(gapId: number, status: string) {
    await apiJson(`/api/provider-gaps/${gapId}`, {
      method: "PATCH",
      body: JSON.stringify({ status }),
    });
    notify(`Gap marked ${status}.`);
    onRefresh();
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "1.25rem" }}>
      <div className="panel">
        <h2 style={{ marginTop: 0, fontSize: "1.05rem" }}>Invite Friends &amp; Family</h2>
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
                    <td data-label="Status">{inv.is_active ? "Active" : "Expired / Used"}</td>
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
            {cfAllowEmails.map((em) => (
              <span key={em} className="badge mono">{em}</span>
            ))}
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
                  <td data-label="Recovery">
                    <button type="button" className="btn btn-sm" onClick={() => void createResetLink(u)}>
                      15m Reset Link
                    </button>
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
    </div>
  );
}

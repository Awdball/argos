import { useEffect, useRef, useState, type FormEvent } from "react";
import { apiJson } from "../lib/api";
import type { UserProfile } from "../types";

interface SignInViewProps {
  onAuthenticated: () => void;
}

export function SignInView({ onAuthenticated }: SignInViewProps) {
  const [mode, setMode] = useState<"signin" | "recover">("signin");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [recoveryCode, setRecoveryCode] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [showPw, setShowPw] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function handleSignIn(e: FormEvent) {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      await apiJson("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ username: username.trim(), password }),
      });
      onAuthenticated();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Sign in failed");
    } finally {
      setBusy(false);
    }
  }

  async function handleRecover(e: FormEvent) {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      await apiJson("/api/auth/recover", {
        method: "POST",
        body: JSON.stringify({
          username: username.trim(),
          recovery_code: recoveryCode.trim(),
          new_password: newPassword,
        }),
      });
      onAuthenticated();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Recovery failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="auth-shell">
      <div className="auth-card">
        <h1 style={{ marginTop: 0, fontSize: "1.35rem" }}>
          {mode === "signin" ? "Sign in to Argos" : "Reset password with recovery code"}
        </h1>
        <p style={{ color: "var(--text-muted)", marginTop: "0.25rem", fontSize: "0.9rem" }}>
          {mode === "signin"
            ? "Track deals, in-stock alerts, and shared wishlists."
            : "Use one of your saved 8-character recovery codes. No email required."}
        </p>

        {error ? (
          <div role="alert" style={{ color: "var(--danger)", marginBottom: "0.85rem", fontSize: "0.9rem" }}>
            {error}
          </div>
        ) : null}

        {mode === "signin" ? (
          <form onSubmit={handleSignIn}>
            <div className="field">
              <label htmlFor="login-username">Username</label>
              <input
                id="login-username"
                name="username"
                type="text"
                required
                autoComplete="username"
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck={false}
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                data-error="login-username-err"
              />
              <span id="login-username-err" className="error-msg">
                Enter your username.
              </span>
            </div>

            <div className="field">
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                <label htmlFor="login-password">Password</label>
                <button
                  type="button"
                  className="btn btn-sm"
                  aria-pressed={showPw}
                  onClick={() => setShowPw((v) => !v)}
                >
                  {showPw ? "Hide" : "Show"}
                </button>
              </div>
              <input
                id="login-password"
                name="password"
                type={showPw ? "text" : "password"}
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </div>

            <button type="submit" className="btn btn-primary" style={{ width: "100%" }} disabled={busy}>
              {busy ? "Signing in..." : "Sign in"}
            </button>
          </form>
        ) : (
          <form onSubmit={handleRecover}>
            <div className="field">
              <label htmlFor="rec-username">Username</label>
              <input
                id="rec-username"
                name="username"
                type="text"
                required
                autoComplete="username"
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck={false}
                value={username}
                onChange={(e) => setUsername(e.target.value)}
              />
            </div>

            <div className="field">
              <label htmlFor="rec-code">Recovery code</label>
              <span id="rec-code-hint" className="hint">
                Format: XXXX-XXXX (each code works once)
              </span>
              <input
                id="rec-code"
                name="recovery_code"
                type="text"
                required
                autoCorrect="off"
                autoCapitalize="characters"
                spellCheck={false}
                aria-describedby="rec-code-hint"
                value={recoveryCode}
                onChange={(e) => setRecoveryCode(e.target.value)}
              />
            </div>

            <div className="field">
              <label htmlFor="rec-newpw">New password (min 8 characters)</label>
              <input
                id="rec-newpw"
                name="new_password"
                type="password"
                required
                minLength={8}
                autoComplete="new-password"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                data-error="rec-newpw-err"
              />
              <span id="rec-newpw-err" className="error-msg">
                Password must be at least 8 characters.
              </span>
            </div>

            <button type="submit" className="btn btn-primary" style={{ width: "100%" }} disabled={busy}>
              {busy ? "Resetting..." : "Reset password & sign in"}
            </button>
          </form>
        )}

        <div style={{ marginTop: "1rem", display: "flex", justifyContent: "space-between", fontSize: "0.85rem" }}>
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => {
              setError("");
              setMode(mode === "signin" ? "recover" : "signin");
            }}
          >
            {mode === "signin" ? "Forgot password? Use recovery code" : "Back to sign in"}
          </button>
        </div>
      </div>
    </main>
  );
}

interface InviteOnboardingViewProps {
  token: string;
  onComplete: () => void;
}

export function InviteOnboardingView({ token, onComplete }: InviteOnboardingViewProps) {
  const [checking, setChecking] = useState(true);
  const [inviteLabel, setInviteLabel] = useState("");
  const [invalidReason, setInvalidReason] = useState("");
  const [step, setStep] = useState<1 | 2>(1);
  const stepHeadingRef = useRef<HTMLHeadingElement | null>(null);

  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [ssoEmail, setSsoEmail] = useState<string | null>(null);
  const [postal, setPostal] = useState("");
  const [homeCity, setHomeCity] = useState("");
  const [marketSlug, setMarketSlug] = useState("");
  const [lookingUpZip, setLookingUpZip] = useState(false);
  const [showPw, setShowPw] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [recoveryCodes, setRecoveryCodes] = useState<string[] | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    apiJson<{ valid: boolean; label: string; sso_email?: string | null }>(`/api/invites/${encodeURIComponent(token)}`)
      .then((res) => {
        setInviteLabel(res.label);
        if (res.sso_email) setSsoEmail(res.sso_email);
      })
      .catch((err) => {
        setInvalidReason(err instanceof Error ? err.message : "Invite link is invalid or expired");
      })
      .finally(() => setChecking(false));
  }, [token]);

  useEffect(() => {
    const clean = postal.trim();
    if (!/^\d{5}$/.test(clean)) return;
    let cancelled = false;
    setLookingUpZip(true);
    apiJson<{ label: string; suggested_slug: string }>(
      `/api/geo/lookup?postal=${encodeURIComponent(clean)}`
    )
      .then((info) => {
        if (cancelled) return;
        if (info.label) setHomeCity((prev) => prev || info.label);
        if (info.suggested_slug) setMarketSlug((prev) => prev || info.suggested_slug);
      })
      .catch(() => {
        // user can enter city manually if lookup unavailable
      })
      .finally(() => {
        if (!cancelled) setLookingUpZip(false);
      });
    return () => {
      cancelled = true;
    };
  }, [postal]);

  function handleNextStep(e: FormEvent) {
    e.preventDefault();
    setError("");
    if (username.trim().length < 2) {
      setError("Username must be at least 2 characters.");
      return;
    }
    if (!displayName.trim()) {
      setError("Enter a display name.");
      return;
    }
    if (!ssoEmail && password.length < 8) {
      setError("Password must be at least 8 characters.");
      return;
    }
    if (password && password.length < 8) {
      setError("If setting an optional LAN password, use at least 8 characters.");
      return;
    }
    setStep(2);
    setTimeout(() => stepHeadingRef.current?.focus(), 0);
  }

  async function handleAccept(e: FormEvent) {
    e.preventDefault();
    setError("");
    if (!postal.trim() || !homeCity.trim()) {
      setError("Enter your ZIP code and town/city so Argos knows your secondhand search area.");
      return;
    }
    setBusy(true);
    try {
      const slug = marketSlug.trim().toLowerCase();
      const res = await apiJson<{ user: UserProfile; recovery_codes: string[] }>(
        `/api/invites/${encodeURIComponent(token)}/accept`,
        {
          method: "POST",
          body: JSON.stringify({
            username: username.trim(),
            display_name: displayName.trim(),
            password,
            home_postal: postal.trim(),
            home_city: homeCity.trim(),
            craigslist_site: slug,
            facebook_city_slug: slug,
          }),
        }
      );
      setRecoveryCodes(res.recovery_codes);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not create account");
    } finally {
      setBusy(false);
    }
  }

  async function copyCodes() {
    if (!recoveryCodes) return;
    await navigator.clipboard.writeText(recoveryCodes.join("\n"));
    setCopied(true);
  }

  if (checking) {
    return (
      <main className="auth-shell">
        <div className="auth-card">Checking invite link...</div>
      </main>
    );
  }

  if (invalidReason) {
    return (
      <main className="auth-shell">
        <div className="auth-card">
          <h1 style={{ marginTop: 0 }}>Invite unavailable</h1>
          <p style={{ color: "var(--danger)" }}>{invalidReason}</p>
          <a href="/" className="btn btn-primary">
            Go to sign in
          </a>
        </div>
      </main>
    );
  }

  if (recoveryCodes) {
    return (
      <main className="auth-shell">
        <div className="auth-card">
          <h1 style={{ marginTop: 0, fontSize: "1.3rem" }}>Save your recovery codes</h1>
          <p style={{ color: "var(--text-muted)", fontSize: "0.9rem" }}>
            Argos does not use email. Keep these one-time codes in your password manager so you can
            reset your password anytime if you get locked out.
          </p>
          <div className="recovery-grid">
            {recoveryCodes.map((c) => (
              <div key={c} className="recovery-code-box mono">
                {c}
              </div>
            ))}
          </div>
          <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap" }}>
            <button type="button" className="btn" onClick={copyCodes}>
              {copied ? "Copied!" : "Copy codes"}
            </button>
            <button type="button" className="btn btn-primary" onClick={onComplete}>
              I saved these — enter Argos
            </button>
          </div>
        </div>
      </main>
    );
  }

  return (
    <main className="auth-shell">
      <div className="auth-card">
        <nav aria-label="Account setup progress" style={{ marginBottom: "0.85rem", fontSize: "0.82rem", color: "var(--text-muted)" }}>
          <ol style={{ display: "flex", gap: "1rem", listStyle: "none", padding: 0, margin: 0 }}>
            <li aria-current={step === 1 ? "step" : undefined} style={{ fontWeight: step === 1 ? 700 : 400, color: step === 1 ? "var(--accent)" : undefined }}>
              1. Account &amp; Password
            </li>
            <li aria-current={step === 2 ? "step" : undefined} style={{ fontWeight: step === 2 ? 700 : 400, color: step === 2 ? "var(--accent)" : undefined }}>
              2. Local Search Area
            </li>
          </ol>
        </nav>

        {inviteLabel ? (
          <p style={{ color: "var(--text-muted)", fontSize: "0.85rem", margin: "0 0 0.5rem" }}>
            Invite: {inviteLabel}
          </p>
        ) : null}

        {error ? (
          <div role="alert" style={{ color: "var(--danger)", marginBottom: "0.85rem", fontSize: "0.9rem" }}>
            {error}
          </div>
        ) : null}

        {step === 1 ? (
          <form onSubmit={handleNextStep}>
            <h1 style={{ marginTop: 0, fontSize: "1.3rem" }}>Create your Argos account</h1>
            {ssoEmail ? (
              <p style={{ color: "var(--teal)", fontSize: "0.86rem", marginTop: 0 }}>
                Verified via Cloudflare SSO ({ssoEmail}). No second login required on the web.
              </p>
            ) : null}
            <div className="field">
              <label htmlFor="inv-username">Username</label>
              <input
                id="inv-username"
                name="username"
                type="text"
                required
                minLength={2}
                autoComplete="username"
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck={false}
                value={username}
                onChange={(e) => setUsername(e.target.value)}
              />
            </div>

            <div className="field">
              <label htmlFor="inv-display">Display name</label>
              <input
                id="inv-display"
                name="display_name"
                type="text"
                required
                autoComplete="name"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
              />
            </div>

            <div className="field">
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                <label htmlFor="inv-password">
                  {ssoEmail ? "LAN Password (optional)" : "Password (min 8 characters)"}
                </label>
                <button
                  type="button"
                  className="btn btn-sm"
                  aria-pressed={showPw}
                  onClick={() => setShowPw((v) => !v)}
                >
                  {showPw ? "Hide" : "Show"}
                </button>
              </div>
              <input
                id="inv-password"
                name="password"
                type={showPw ? "text" : "password"}
                required={!ssoEmail}
                minLength={8}
                autoComplete="new-password"
                placeholder={ssoEmail ? "Optional (for LAN access only)" : ""}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                data-error="inv-pw-err"
              />
              <span id="inv-pw-err" className="error-msg">
                Use at least 8 characters.
              </span>
            </div>

            <button type="submit" className="btn btn-primary" style={{ width: "100%" }} enterKeyHint="next">
              Next: Set Local Search Area &rarr;
            </button>
          </form>
        ) : (
          <form onSubmit={handleAccept}>
            <h1 ref={stepHeadingRef} tabIndex={-1} style={{ marginTop: 0, fontSize: "1.3rem" }}>
              Set your local secondhand area
            </h1>
            <p style={{ color: "var(--text-muted)", fontSize: "0.88rem", marginTop: "0.25rem" }}>
              Argos checks Craigslist and Facebook Marketplace within a driving radius (20–60 miles)
              centered on your ZIP code and town. Set yours now so local deals match your area.
            </p>

            <div className="field">
              <label htmlFor="inv-postal">ZIP / Postal code</label>
              <span className="hint" id="inv-postal-hint">
                {lookingUpZip ? "Looking up town..." : "Entering a 5-digit US ZIP auto-fills your city."}
              </span>
              <input
                id="inv-postal"
                name="postal"
                type="text"
                required
                autoFocus
                autoComplete="postal-code"
                inputMode="numeric"
                aria-describedby="inv-postal-hint"
                placeholder="e.g., 78701"
                value={postal}
                onChange={(e) => setPostal(e.target.value)}
              />
            </div>

            <div className="field">
              <label htmlFor="inv-city">Town / City</label>
              <input
                id="inv-city"
                name="home_city"
                type="text"
                required
                placeholder="e.g., Austin, TX"
                value={homeCity}
                onChange={(e) => setHomeCity(e.target.value)}
              />
            </div>

            <div className="field">
              <label htmlFor="inv-market">Craigslist / Marketplace metro (optional)</label>
              <span className="hint" id="inv-market-hint">
                Closest Craigslist subdomain or metro slug (defaults from your town).
              </span>
              <input
                id="inv-market"
                name="market_slug"
                type="text"
                list="market-metro-list"
                aria-describedby="inv-market-hint"
                placeholder="e.g., austin, dallas, houston, denver"
                value={marketSlug}
                onChange={(e) => setMarketSlug(e.target.value)}
              />
              <datalist id="market-metro-list">
                <option value="austin" />
                <option value="dallas" />
                <option value="houston" />
                <option value="sanantonio" />
                <option value="denver" />
                <option value="chicago" />
                <option value="seattle" />
                <option value="atlanta" />
                <option value="phoenix" />
                <option value="losangeles" />
                <option value="newyork" />
              </datalist>
            </div>

            <div style={{ display: "flex", gap: "0.5rem" }}>
              <button
                type="button"
                className="btn"
                enterKeyHint="previous"
                onClick={() => {
                  setError("");
                  setStep(1);
                }}
              >
                &larr; Back
              </button>
              <button
                type="submit"
                className="btn btn-primary"
                style={{ flex: 1 }}
                disabled={busy}
                enterKeyHint="done"
              >
                {busy ? "Creating account..." : "Create Account"}
              </button>
            </div>
          </form>
        )}
      </div>
    </main>
  );
}

interface ResetPasswordViewProps {
  token: string;
  onComplete: () => void;
}

export function ResetPasswordView({ token, onComplete }: ResetPasswordViewProps) {
  const [username, setUsername] = useState("");
  const [invalid, setInvalid] = useState("");
  const [password, setPassword] = useState("");
  const [regen, setRegen] = useState(true);
  const [codes, setCodes] = useState<string[] | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    apiJson<{ username: string }>(`/api/password-reset/${encodeURIComponent(token)}`)
      .then((res) => setUsername(res.username))
      .catch((err) => setInvalid(err instanceof Error ? err.message : "Invalid reset link"));
  }, [token]);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const res = await apiJson<{ recovery_codes?: string[] | null }>(
        `/api/password-reset/${encodeURIComponent(token)}`,
        {
          method: "POST",
          body: JSON.stringify({ new_password: password, regenerate_recovery_codes: regen }),
        }
      );
      if (res.recovery_codes?.length) {
        setCodes(res.recovery_codes);
      } else {
        onComplete();
      }
    } catch (err) {
      setInvalid(err instanceof Error ? err.message : "Reset failed");
    } finally {
      setBusy(false);
    }
  }

  if (invalid) {
    return (
      <main className="auth-shell">
        <div className="auth-card">
          <h1 style={{ marginTop: 0 }}>Reset link unavailable</h1>
          <p style={{ color: "var(--danger)" }}>{invalid}</p>
          <a href="/" className="btn btn-primary">
            Back to Argos
          </a>
        </div>
      </main>
    );
  }

  if (codes) {
    return (
      <main className="auth-shell">
        <div className="auth-card">
          <h1 style={{ marginTop: 0 }}>New password saved</h1>
          <p style={{ color: "var(--text-muted)", fontSize: "0.9rem" }}>
            Save these refreshed recovery codes:
          </p>
          <div className="recovery-grid">
            {codes.map((c) => (
              <div key={c} className="recovery-code-box mono">
                {c}
              </div>
            ))}
          </div>
          <button type="button" className="btn btn-primary" onClick={onComplete}>
            Continue to Argos
          </button>
        </div>
      </main>
    );
  }

  return (
    <main className="auth-shell">
      <div className="auth-card">
        <h1 style={{ marginTop: 0 }}>Set new password</h1>
        <p style={{ color: "var(--text-muted)", fontSize: "0.9rem" }}>
          Resetting password for <strong>{username || "..."}</strong>
        </p>
        <form onSubmit={handleSubmit}>
          <div className="field">
            <label htmlFor="rst-pw">New password (min 8 characters)</label>
            <input
              id="rst-pw"
              type="password"
              required
              minLength={8}
              autoComplete="new-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </div>
          <label className="checkbox-row" style={{ marginBottom: "1rem" }}>
            <input type="checkbox" checked={regen} onChange={(e) => setRegen(e.target.checked)} />
            Generate fresh recovery codes
          </label>
          <button type="submit" className="btn btn-primary" style={{ width: "100%" }} disabled={busy}>
            {busy ? "Saving..." : "Update password"}
          </button>
        </form>
      </div>
    </main>
  );
}

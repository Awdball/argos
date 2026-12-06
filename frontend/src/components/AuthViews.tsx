import { useEffect, useState, type FormEvent } from "react";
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

  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [postal, setPostal] = useState("76227");
  const [showPw, setShowPw] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [recoveryCodes, setRecoveryCodes] = useState<string[] | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    apiJson<{ valid: boolean; label: string }>(`/api/invites/${encodeURIComponent(token)}`)
      .then((res) => {
        setInviteLabel(res.label);
      })
      .catch((err) => {
        setInvalidReason(err instanceof Error ? err.message : "Invite link is invalid or expired");
      })
      .finally(() => setChecking(false));
  }, [token]);

  async function handleAccept(e: FormEvent) {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      const res = await apiJson<{ user: UserProfile; recovery_codes: string[] }>(
        `/api/invites/${encodeURIComponent(token)}/accept`,
        {
          method: "POST",
          body: JSON.stringify({
            username: username.trim(),
            display_name: displayName.trim(),
            password,
            home_postal: postal.trim() || "76227",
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
        <h1 style={{ marginTop: 0, fontSize: "1.35rem" }}>Create your Argos account</h1>
        {inviteLabel ? (
          <p style={{ color: "var(--text-muted)", fontSize: "0.9rem" }}>Invite: {inviteLabel}</p>
        ) : null}

        {error ? (
          <div role="alert" style={{ color: "var(--danger)", marginBottom: "0.85rem", fontSize: "0.9rem" }}>
            {error}
          </div>
        ) : null}

        <form onSubmit={handleAccept}>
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
              <label htmlFor="inv-password">Password (min 8 characters)</label>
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
              required
              minLength={8}
              autoComplete="new-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              data-error="inv-pw-err"
            />
            <span id="inv-pw-err" className="error-msg">
              Use at least 8 characters.
            </span>
          </div>

          <div className="field">
            <label htmlFor="inv-postal">ZIP / Postal code (for local deal radius)</label>
            <input
              id="inv-postal"
              name="postal"
              type="text"
              autoComplete="postal-code"
              inputMode="numeric"
              value={postal}
              onChange={(e) => setPostal(e.target.value)}
            />
          </div>

          <button type="submit" className="btn btn-primary" style={{ width: "100%" }} disabled={busy}>
            {busy ? "Creating account..." : "Create account"}
          </button>
        </form>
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

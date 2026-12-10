import { useState } from "react";
import type { FormEvent } from "react";
import { Navigate, useLocation } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { apiErrorText, resendVerificationRequest } from "../api";
import { useAuth } from "../auth";
import { Spinner } from "../components/Spinner";

/** R16: shown after sign-up (or a 403 login attempt) until the mailbox
 * confirms ownership. Resend is rate-limited server-side (3/hour). */
function CheckYourEmail({
  email,
  onBack,
}: {
  email: string;
  onBack: () => void;
}) {
  const { t } = useTranslation();
  const [resent, setResent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function resend() {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await resendVerificationRequest(email);
      setResent(true);
    } catch (e) {
      setError(apiErrorText(e, t("auth.verify.resendFailed")));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mx-auto mt-8 max-w-sm space-y-4">
      <div className="card space-y-3 p-5 text-center">
        <h1 className="text-lg font-bold">{t("auth.verify.checkTitle")}</h1>
        <p className="text-sm text-slate-600">
          {t("auth.verify.checkBody", { email })}
        </p>
        {resent && <div className="text-sm text-emerald-700">{t("auth.verify.resent")}</div>}
        {error && (
          <div className="text-sm text-red-600" role="alert">
            {error}
          </div>
        )}
        <button type="button" className="btn-primary w-full" onClick={resend} disabled={busy}>
          {busy && <Spinner className="h-3.5 w-3.5 border-white/40 border-t-white" />}
          {t("auth.verify.resend")}
        </button>
        <button
          type="button"
          className="w-full text-center text-xs text-slate-500 hover:text-sky-700"
          onClick={onBack}
        >
          {t("auth.verify.backToLogin")}
        </button>
      </div>
    </div>
  );
}

/** Manager task #0: sign in / sign up. Discovery and the assistant are gated.
 * R16: registration ends on the "check your email" screen; an unverified login
 * (403 email_not_verified) lands on the same screen with a Resend button. */
export default function Auth() {
  const { t } = useTranslation();
  const { token, login, register } = useAuth();
  const location = useLocation();
  const [mode, setMode] = useState<"login" | "register">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // R16: non-null = show the pending-verification screen for this address
  const [pendingEmail, setPendingEmail] = useState<string | null>(null);

  const from = (location.state as { from?: { pathname?: string } } | null)?.from?.pathname ?? "/";

  if (token) return <Navigate to={from} replace />;

  if (pendingEmail) {
    return <CheckYourEmail email={pendingEmail} onBack={() => setPendingEmail(null)} />;
  }

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      if (mode === "login") {
        await login(email.trim(), password);
      } else {
        const res = await register(email.trim(), password);
        if (res.verificationRequired) {
          // R16: no token yet — show the mailbox-confirmation screen
          setPendingEmail(res.email);
          return;
        }
      }
    } catch (err) {
      // R16: unverified credentials => same pending screen, email prefilled
      if (apiErrorText(err) === "email_not_verified") {
        setPendingEmail(email.trim());
        return;
      }
      const fallback = mode === "login" ? t("auth.invalidCreds") : t("auth.registerFailed");
      setError(apiErrorText(err, fallback));
    } finally {
      setBusy(false);
    }
  }

  const tabCls = (active: boolean) =>
    `flex-1 rounded-lg px-3 py-1.5 text-sm font-medium transition ${
      active ? "bg-sky-600 text-white dark:text-slate-950" : "text-slate-600 hover:bg-slate-100"
    }`;

  return (
    <div className="mx-auto mt-8 max-w-sm space-y-4">
      <div className="flex gap-1 rounded-xl bg-slate-100 p-1">
        <button type="button" className={tabCls(mode === "login")} onClick={() => setMode("login")}>
          {t("auth.loginTab")}
        </button>
        <button
          type="button"
          className={tabCls(mode === "register")}
          onClick={() => setMode("register")}
        >
          {t("auth.registerTab")}
        </button>
      </div>

      <form onSubmit={submit} className="card space-y-3 p-5">
        <h1 className="text-lg font-bold">
          {mode === "login" ? t("auth.loginTitle") : t("auth.registerTitle")}
        </h1>
        <div>
          <label htmlFor="auth-email" className="mb-1 block text-xs font-medium text-slate-500">
            {t("common.email")}
          </label>
          <input
            id="auth-email"
            type="email"
            className="input"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            autoComplete="email"
            required
          />
        </div>
        <div>
          <label htmlFor="auth-password" className="mb-1 block text-xs font-medium text-slate-500">
            {t("common.password")}
          </label>
          <input
            id="auth-password"
            type="password"
            className="input"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete={mode === "login" ? "current-password" : "new-password"}
            minLength={8}
            required
          />
        </div>
        {error && (
          <div className="text-sm text-red-600" role="alert">
            {error}
          </div>
        )}
        <button type="submit" className="btn-primary w-full" disabled={busy}>
          {busy && <Spinner className="h-3.5 w-3.5 border-white/40 border-t-white" />}
          {mode === "login" ? t("auth.submitLogin") : t("auth.submitRegister")}
        </button>
        <button
          type="button"
          className="w-full text-center text-xs text-slate-500 hover:text-sky-700"
          onClick={() => {
            setMode(mode === "login" ? "register" : "login");
            setError(null);
          }}
        >
          {mode === "login" ? t("auth.switchToRegister") : t("auth.switchToLogin")}
        </button>
      </form>

      <p className="text-center text-xs text-slate-400">{t("auth.hint")}</p>
    </div>
  );
}

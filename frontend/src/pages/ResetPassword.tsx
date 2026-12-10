import { useState } from "react";
import type { FormEvent } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { api, apiErrorText, TOKEN_KEY } from "../api";
import { Spinner } from "../components/Spinner";

/** R15: consumes the admin-initiated password reset link
 * (?token=...), sets the new password and signs the user in. */
export default function ResetPassword() {
  const { t } = useTranslation();
  const [params] = useSearchParams();
  const token = params.get("token") ?? "";
  const [password, setPassword] = useState("");
  const [state, setState] = useState<"form" | "ok" | "error">("form");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      const { data } = await api.post("/auth/reset-password", { token, new_password: password });
      localStorage.setItem(TOKEN_KEY, data.access_token);
      setState("ok");
      // full reload so the auth context picks up the new token
      setTimeout(() => (window.location.href = "/"), 1200);
    } catch (err) {
      const detail = apiErrorText(err);
      setError(detail === "invalid_token" ? t("admin.resetInvalid") : apiErrorText(err, t("common.error")));
      setState("error");
    } finally {
      setBusy(false);
    }
  }

  if (!token) {
    return (
      <div className="mx-auto mt-8 max-w-sm text-center">
        <div className="card space-y-3 p-6">
          <p className="text-sm text-slate-500">{t("admin.resetMissingToken")}</p>
          <Link to="/auth" className="btn-ghost w-full">
            {t("auth.verify.backToLogin")}
          </Link>
        </div>
      </div>
    );
  }

  return (
    <div className="mx-auto mt-8 max-w-sm space-y-4">
      <div className="card space-y-3 p-5">
        <h1 className="text-lg font-bold">{t("admin.resetTitle")}</h1>
        {state === "ok" ? (
          <p className="text-sm text-emerald-700">{t("admin.resetOk")}</p>
        ) : (
          <form onSubmit={submit} className="space-y-3">
            <div>
              <label htmlFor="new-password" className="mb-1 block text-xs font-medium text-slate-500">
                {t("admin.newPassword")}
              </label>
              <input
                id="new-password"
                type="password"
                className="input"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete="new-password"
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
              {t("admin.resetSubmit")}
            </button>
          </form>
        )}
      </div>
    </div>
  );
}


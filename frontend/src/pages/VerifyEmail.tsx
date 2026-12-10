import { useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { apiErrorText } from "../api";
import { useAuth } from "../auth";
import { Spinner } from "../components/Spinner";

/** R16: consumes the single-use token from the verification email link
 * (?token=...), marks the account verified and signs the user in.
 * The verification call is guarded with a ref so React 18's double-invoked
 * effects cannot POST the token twice (it is single-use by design). */
export default function VerifyEmail() {
  const { t } = useTranslation();
  const { completeEmailVerification, token: authToken } = useAuth();
  const [params] = useSearchParams();
  const token = params.get("token") ?? "";
  const [state, setState] = useState<"pending" | "ok" | "error">("pending");
  const [error, setError] = useState<string | null>(null);
  const started = useRef(false);

  useEffect(() => {
    if (started.current) return;
    started.current = true;
    if (!token) {
      setState("error");
      setError(t("auth.verify.missingToken"));
      return;
    }
    completeEmailVerification(token)
      .then(() => setState("ok"))
      .catch((e) => {
        setState("error");
        const detail = apiErrorText(e);
        if (detail === "token_expired") setError(t("auth.verify.expired"));
        else if (detail === "invalid_token") setError(t("auth.verify.invalid"));
        else setError(t("auth.verify.failed"));
      });
  }, [token, t, completeEmailVerification]);

  if (state === "ok" || (authToken && state !== "error")) {
    // verified: the auth context now holds a fresh access token
    return (
      <div className="mx-auto mt-8 max-w-sm space-y-4 text-center">
        <div className="card space-y-3 p-6">
          <h1 className="text-lg font-bold text-emerald-700">✓ {t("auth.verify.okTitle")}</h1>
          <p className="text-sm text-slate-600">{t("auth.verify.okBody")}</p>
          <Link to="/" className="btn-primary w-full">
            {t("auth.verify.toCatalog")}
          </Link>
        </div>
      </div>
    );
  }

  return (
    <div className="mx-auto mt-8 max-w-sm space-y-4 text-center">
      <div className="card space-y-3 p-6">
        {state === "pending" ? (
          <>
            <Spinner className="mx-auto h-5 w-5" />
            <p className="text-sm text-slate-600">{t("auth.verify.checking")}</p>
          </>
        ) : (
          <>
            <h1 className="text-lg font-bold text-red-600">{t("auth.verify.failTitle")}</h1>
            <p className="text-sm text-slate-600">{error}</p>
            <Link to="/auth" className="btn-ghost w-full">
              {t("auth.verify.backToLogin")}
            </Link>
          </>
        )}
      </div>
    </div>
  );
}

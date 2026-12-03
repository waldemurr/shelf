import { useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { useAuth } from "../auth";

/** Manager task #5: own profile. Saved/notes/history land here once the
 *  backend exposes those endpoints. */
export default function Account() {
  const { t } = useTranslation();
  const { user, logout } = useAuth();
  const navigate = useNavigate();

  if (!user) return null;

  const rows: [string, string][] = [
    [t("account.email"), user.email],
    [t("account.userId"), user.id],
    [t("account.locale"), user.locale],
  ];

  return (
    <div className="mx-auto max-w-lg space-y-4">
      <h1 className="text-xl font-bold">{t("account.title")}</h1>
      <div className="card divide-y divide-slate-100">
        {rows.map(([label, value]) => (
          <div key={label} className="flex items-center justify-between gap-4 px-5 py-3 text-sm">
            <span className="text-slate-400">{label}</span>
            <span className="min-w-0 truncate font-medium text-slate-800" title={value}>
              {value}
            </span>
          </div>
        ))}
        <div className="px-5 py-3">
          <button
            type="button"
            className="btn-ghost w-full"
            onClick={() => {
              logout();
              navigate("/");
            }}
          >
            {t("account.logout")}
          </button>
        </div>
      </div>
      <p className="text-xs text-slate-400">{t("account.comingSoon")}</p>
    </div>
  );
}

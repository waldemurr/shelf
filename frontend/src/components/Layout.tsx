import type { ReactNode } from "react";
import { Link, NavLink, useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { useAuth } from "../auth";
import { useTheme } from "../theme";
import { LOCALE_KEY } from "../api";

export default function Layout({ children }: { children: ReactNode }) {
  const { t, i18n } = useTranslation();
  const { token, user, logout } = useAuth();
  const { theme, toggle: toggleTheme } = useTheme();
  const navigate = useNavigate();

  const linkCls = ({ isActive }: { isActive: boolean }) =>
    `rounded-lg px-3 py-1.5 text-sm font-medium transition ${
      isActive ? "bg-sky-50 text-sky-700" : "text-slate-600 hover:bg-slate-100"
    }`;

  function switchLocale(lng: string) {
    i18n.changeLanguage(lng);
    localStorage.setItem(LOCALE_KEY, lng);
  }

  return (
    <div className="flex min-h-screen flex-col">
      <header className="sticky top-0 z-10 border-b border-slate-200 bg-white/90 backdrop-blur">
        <div className="mx-auto flex max-w-5xl flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3">
          <Link to="/" className="text-lg font-bold tracking-tight">
            Shelf<span className="text-sky-600">sense</span>
          </Link>
          <nav className="flex items-center gap-1">
            <NavLink to="/" end className={linkCls}>
              {t("nav.feed")}
            </NavLink>
            <NavLink to="/discover" className={linkCls}>
              {t("nav.discover")}
            </NavLink>
            <NavLink to="/ask" className={linkCls}>
              {t("nav.ask")}
            </NavLink>
            <NavLink to="/account" className={linkCls}>
              {t("nav.account")}
            </NavLink>
            {user?.role === "admin" && (
              <NavLink to="/admin" className={linkCls}>
                {t("nav.admin")}
              </NavLink>
            )}
          </nav>
          <div className="ml-auto flex items-center gap-3 text-sm">
            <button
              type="button"
              onClick={toggleTheme}
              className="rounded-lg border border-slate-200 px-2 py-1 text-xs text-slate-600 transition hover:bg-slate-100"
              aria-label={theme === "dark" ? "Switch to light mode" : "Switch to dark mode"}
              title={theme === "dark" ? "Light mode" : "Dark mode"}
            >
              {theme === "dark" ? "☀" : "☾"}
            </button>
            <div className="flex overflow-hidden rounded-lg border border-slate-200">
              {["ru", "en"].map((lng) => (
                <button
                  key={lng}
                  type="button"
                  onClick={() => switchLocale(lng)}
                  className={`px-2 py-1 text-xs font-semibold uppercase transition ${
                    i18n.language.startsWith(lng)
                      ? "bg-sky-600 text-white dark:text-slate-950"
                      : "bg-white text-slate-600 hover:bg-slate-50"
                  }`}
                >
                  {lng}
                </button>
              ))}
            </div>
            {token ? (
              <div className="flex items-center gap-2">
                <span className="max-w-[180px] truncate text-slate-600" title={user?.email}>
                  {user?.email ?? "…"}
                </span>
                <button
                  type="button"
                  className="btn-ghost"
                  onClick={() => {
                    logout();
                    navigate("/");
                  }}
                >
                  {t("common.logout")}
                </button>
              </div>
            ) : (
              <Link to="/auth" className="btn-primary">
                {t("common.login")}
              </Link>
            )}
          </div>
        </div>
      </header>
      <main className="mx-auto w-full max-w-5xl flex-1 px-4 py-6">{children}</main>
      <footer className="border-t border-slate-200 py-4 text-center text-xs text-slate-400">
        Shelfsense — B2B food supplier discovery · RU / BY / KZ
      </footer>
    </div>
  );
}

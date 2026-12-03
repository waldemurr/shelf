import { createContext, useContext, useEffect, useState } from "react";
import type { ReactNode } from "react";
import { Navigate, useLocation } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { fetchMe, getToken, loginRequest, registerRequest, setToken } from "./api";
import type { Me } from "./types";

type AuthContextValue = {
  token: string | null;
  user: Me | null;
  mePending: boolean;
  login: (email: string, password: string) => Promise<void>;
  register: (email: string, password: string) => Promise<void>;
  logout: () => void;
};

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const qc = useQueryClient();
  const { i18n } = useTranslation();
  const [token, setTok] = useState<string | null>(getToken());

  const meQuery = useQuery({
    queryKey: ["me", token],
    queryFn: fetchMe,
    enabled: token !== null,
    retry: false,
    staleTime: 5 * 60_000,
  });

  // The 401 interceptor drops invalid tokens from storage; mirror that here.
  useEffect(() => {
    if (token && !getToken()) setTok(null);
  });

  const user = token ? (meQuery.data ?? null) : null;

  async function login(email: string, password: string) {
    const t = await loginRequest(email, password);
    setToken(t);
    setTok(t);
    await qc.invalidateQueries();
  }

  async function register(email: string, password: string) {
    const t = await registerRequest(email, password, i18n.language.slice(0, 2));
    setToken(t);
    setTok(t);
    await qc.invalidateQueries();
  }

  function logout() {
    setToken(null);
    setTok(null);
    qc.clear();
  }

  return (
    <AuthContext.Provider
      value={{
        token,
        user,
        mePending: token !== null && meQuery.isPending,
        login,
        register,
        logout,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside AuthProvider");
  return ctx;
}

/** Gate for surfaces that need a session (discover, assistant, account). */
export function RequireAuth({ children }: { children: ReactNode }) {
  const { t } = useTranslation();
  const { token, user, mePending } = useAuth();
  const location = useLocation();

  if (!token) return <Navigate to="/auth" state={{ from: location }} replace />;
  if (mePending) {
    return <div className="py-16 text-center text-sm text-slate-500">{t("common.loading")}</div>;
  }
  if (!user) return <Navigate to="/auth" replace />;
  return <>{children}</>;
}

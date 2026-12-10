import React from "react";
import ReactDOM from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import "./i18n";
import "./index.css";
import { AuthProvider, RequireAuth } from "./auth";
import Layout from "./components/Layout";
import Feed from "./pages/Feed";
import SupplierDetail from "./pages/SupplierDetail";
import Discover from "./pages/Discover";
import Ask from "./pages/Ask";
import Account from "./pages/Account";
import Auth from "./pages/Auth";
import VerifyEmail from "./pages/VerifyEmail";
import Admin from "./pages/Admin";
import ResetPassword from "./pages/ResetPassword";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
});

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <BrowserRouter>
          <Layout>
            <Routes>
              {/* Manager task: find & rank suppliers — public. */}
              <Route path="/" element={<Feed />} />
              {/* Manager task: evaluate one supplier — public. */}
              <Route path="/suppliers/:id" element={<SupplierDetail />} />
              {/* Manager task: discover new suppliers — needs an account. */}
              <Route
                path="/discover"
                element={
                  <RequireAuth>
                    <Discover />
                  </RequireAuth>
                }
              />
              {/* Manager task: ask in natural language — needs an account. */}
              <Route
                path="/ask"
                element={
                  <RequireAuth>
                    <Ask />
                  </RequireAuth>
                }
              />
              {/* Manager task: own profile — needs an account. */}
              <Route
                path="/account"
                element={
                  <RequireAuth>
                    <Account />
                  </RequireAuth>
                }
              />
              <Route path="/auth" element={<Auth />} />
              {/* R16: verification email link target (public, signs in on success). */}
              <Route path="/verify-email" element={<VerifyEmail />} />
              {/* R15: admin panel — the API enforces the role; this gate hides the route. */}
              {/* R15: admin-initiated password reset link target (public). */}
              <Route path="/reset-password" element={<ResetPassword />} />
              <Route
                path="/admin"
                element={
                  <RequireAuth>
                    <Admin />
                  </RequireAuth>
                }
              />
              <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
          </Layout>
        </BrowserRouter>
      </AuthProvider>
    </QueryClientProvider>
  </React.StrictMode>,
);

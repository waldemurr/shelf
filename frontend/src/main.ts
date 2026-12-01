import React from "react";
import ReactDOM from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Routes, Route } from "react-router-dom";
import "./i18n";
import "./index.css";
import Feed from "./pages/Feed";
import SupplierCard from "./pages/SupplierCard";
import Discover from "./pages/Discover";
import Account from "./pages/Account";
import Auth from "./pages/Auth";

const qc = new QueryClient();

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={qc}>
      <BrowserRouter>
        <Routes>
          <Route path="/" element={<Feed />} />
          <Route path="/suppliers/:id" element={<SupplierCard />} />
          <Route path="/discover" element={<Discover />} />
          <Route path="/account" element={<Account />} />
          <Route path="/auth" element={<Auth />} />
        </Routes>
      </BrowserRouter>
    </QueryClientProvider>
  </React.StrictMode>
);
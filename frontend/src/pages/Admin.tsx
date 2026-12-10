import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  apiErrorText,
  approveDiscoveryRequest,
  cancelAdminRun,
  fetchAdminDiscoveryRequests,
  fetchAdminLastBackup,
  fetchAdminRuns,
  fetchAdminSettings,
  fetchAdminSettingsHistory,
  fetchAdminUsers,
  patchAdminSetting,
  patchAdminUser,
  rerunAdminRun,
  rejectDiscoveryRequest,
  resetAdminUserPassword,
} from "../api";
import type { AdminRun, AdminSetting, AdminUser, DiscoveryRequestItem } from "../api";
import { Spinner } from "../components/Spinner";

type Tab = "users" | "runs" | "requests" | "backups" | "settings";

const TABS: { key: Tab; labelKey: string }[] = [
  { key: "users", labelKey: "admin.tabUsers" },
  { key: "runs", labelKey: "admin.tabRuns" },
  { key: "requests", labelKey: "admin.tabRequests" },
  { key: "backups", labelKey: "admin.tabBackups" },
  { key: "settings", labelKey: "admin.tabSettings" },
];

function fmtDate(v: string | null | undefined): string {
  return v ? v.slice(0, 16).replace("T", " ") : "—";
}

function Err({ msg }: { msg: string | null }) {
  if (!msg) return null;
  return (
    <div className="text-sm text-red-600" role="alert">
      {msg}
    </div>
  );
}

// ---- Users tab ----------------------------------------------------------------

function UsersTab() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [err, setErr] = useState<string | null>(null);
  const { data, isPending } = useQuery({ queryKey: ["adminUsers"], queryFn: fetchAdminUsers });

  const patch = useMutation({
    mutationFn: ({ id, body }: { id: string; body: { role?: string; is_active?: boolean } }) =>
      patchAdminUser(id, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["adminUsers"] }),
    onError: (e) => setErr(apiErrorText(e, t("common.error"))),
  });
  const reset = useMutation({
    mutationFn: (id: string) => resetAdminUserPassword(id),
    onSuccess: () => setErr(null),
    onError: (e) => setErr(apiErrorText(e, t("common.error"))),
  });

  if (isPending) return <Spinner />;
  return (
    <div className="space-y-3">
      <Err msg={err} />
      {reset.isPending && <Spinner className="h-3 w-3" />}
      <table className="w-full text-sm">
        <thead>
          <tr className="text-left text-xs uppercase tracking-wide text-slate-400">
            <th className="py-2">{t("admin.email")}</th>
            <th className="py-2">{t("admin.role")}</th>
            <th className="py-2">{t("admin.verified")}</th>
            <th className="py-2">{t("admin.created")}</th>
            <th className="py-2">{t("admin.lastLogin")}</th>
            <th className="py-2">{t("admin.actions")}</th>
          </tr>
        </thead>
        <tbody>
          {(data ?? []).map((u) => (
            <tr key={u.id} className="border-t border-slate-100 dark:border-slate-800">
              <td className="py-2">
                {u.email}{" "}
                {!u.is_active && (
                  <span className="badge bg-red-50 text-red-700">{t("admin.inactive")}</span>
                )}
              </td>
              <td className="py-2">
                <select
                  aria-label={t("admin.role")}
                  className="rounded border border-slate-200 bg-white px-1 py-0.5 text-xs dark:border-slate-700 dark:bg-slate-800"
                  value={u.role}
                  onChange={(e) => patch.mutate({ id: u.id, body: { role: e.target.value } })}
                >
                  {["buyer", "manager", "admin"].map((r) => (
                    <option key={r} value={r}>
                      {r}
                    </option>
                  ))}
                </select>
              </td>
              <td className="py-2">{u.email_verified ? "✓" : "—"}</td>
              <td className="py-2 text-slate-500">{fmtDate(u.created_at)}</td>
              <td className="py-2 text-slate-500">{fmtDate(u.last_login_at)}</td>
              <td className="flex gap-2 py-2">
                <button
                  type="button"
                  className="text-xs text-amber-700 hover:underline"
                  onClick={() => reset.mutate(u.id)}
                  title={t("admin.resetPassword")}
                >
                  {t("admin.resetPassword")}
                </button>
                <button
                  type="button"
                  className="text-xs text-slate-600 hover:underline"
                  onClick={() => patch.mutate({ id: u.id, body: { is_active: !u.is_active } })}
                >
                  {u.is_active ? t("admin.deactivate") : t("admin.activate")}
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="text-xs text-slate-400">{t("admin.noHardDelete")}</p>
    </div>
  );
}

// ---- Discovery runs tab ---------------------------------------------------------

const RUN_STATUSES = ["", "pending", "running", "done", "failed", "cancelled"];

function RunsTab() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [status, setStatus] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const { data, isPending, refetch, isFetching } = useQuery({
    queryKey: ["adminRuns", status],
    queryFn: () => fetchAdminRuns(status || undefined),
    refetchInterval: 5000, // live phase/heartbeat view (R18)
  });

  const rerun = useMutation({
    mutationFn: (id: string) => rerunAdminRun(id),
    onSuccess: () => {
      setErr(null);
      qc.invalidateQueries({ queryKey: ["adminRuns"] });
    },
    onError: (e) => setErr(apiErrorText(e, t("common.error"))),
  });
  const cancel = useMutation({
    mutationFn: (id: string) => cancelAdminRun(id),
    onSuccess: () => {
      setErr(null);
      qc.invalidateQueries({ queryKey: ["adminRuns"] });
    },
    onError: (e) => setErr(apiErrorText(e, t("common.error"))),
  });

  const statusBadge = (s: string) => {
    const cls: Record<string, string> = {
      done: "bg-emerald-50 text-emerald-700",
      running: "bg-sky-50 text-sky-700",
      pending: "bg-slate-100 text-slate-600",
      failed: "bg-red-50 text-red-700",
      cancelled: "bg-amber-50 text-amber-700",
    };
    return <span className={`badge ${cls[s] ?? "bg-slate-100 text-slate-600"}`}>{s}</span>;
  };

  return (
    <div className="space-y-3">
      <Err msg={err} />
      <div className="flex items-center gap-2">
        <select
          aria-label={t("admin.filterStatus")}
          className="input w-auto"
          value={status}
          onChange={(e) => setStatus(e.target.value)}
        >
          {RUN_STATUSES.map((s) => (
            <option key={s} value={s}>
              {s || t("admin.allStatuses")}
            </option>
          ))}
        </select>
        <button type="button" className="btn-ghost" onClick={() => refetch()} disabled={isFetching}>
          {isFetching ? <Spinner className="h-3 w-3" /> : "↻"}
        </button>
      </div>
      {isPending ? (
        <Spinner />
      ) : (
        <table className="w-full text-sm">
          <thead>
            <tr className="text-left text-xs uppercase tracking-wide text-slate-400">
              <th className="py-2">{t("admin.query")}</th>
              <th className="py-2">{t("admin.status")}</th>
              <th className="py-2">{t("admin.phase")}</th>
              <th className="py-2">{t("admin.sourcesNew")}</th>
              <th className="py-2">{t("admin.suppliers")}</th>
              <th className="py-2">{t("admin.tokens")}</th>
              <th className="py-2">{t("admin.started")}</th>
              <th className="py-2">{t("admin.actions")}</th>
            </tr>
          </thead>
          <tbody>
            {(data ?? []).map((r: AdminRun) => (
              <tr key={r.id} className="border-t border-slate-100 dark:border-slate-800">
                <td className="max-w-48 truncate py-2" title={r.query}>
                  {r.query} {r.region ? `(${r.region})` : ""}
                </td>
                <td className="py-2">
                  {statusBadge(r.status)}
                  {r.status === "failed" && r.error === "stale_worker" && (
                    <span className="ml-1 text-xs text-red-500">{t("admin.stale")}</span>
                  )}
                </td>
                <td className="py-2 text-xs text-slate-500">
                  {r.status === "running" ? r.phase || "…" : ""}
                </td>
                <td className="py-2">{r.sources_new}</td>
                <td className="py-2">{r.suppliers_found}</td>
                <td className="py-2">{r.tokens}</td>
                <td className="py-2 text-slate-500">{fmtDate(r.started_at)}</td>
                <td className="flex gap-2 py-2">
                  {["done", "failed", "cancelled"].includes(r.status) && (
                    <button
                      type="button"
                      className="text-xs text-sky-700 hover:underline"
                      onClick={() => rerun.mutate(r.id)}
                    >
                      {t("admin.rerun")}
                    </button>
                  )}
                  {["pending", "running"].includes(r.status) && (
                    <button
                      type="button"
                      className="text-xs text-red-600 hover:underline"
                      onClick={() => cancel.mutate(r.id)}
                    >
                      {t("admin.cancel")}
                    </button>
                  )}
                </td>
              </tr>
            ))}
            {data && data.length === 0 && (
              <tr>
                <td colSpan={8} className="py-6 text-center text-slate-400">
                  {t("admin.noRuns")}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      )}
    </div>
  );
}

// ---- Backups tab ----------------------------------------------------------------

function BackupsTab() {
  const { t } = useTranslation();
  const { data, isPending } = useQuery({
    queryKey: ["adminLastBackup"],
    queryFn: fetchAdminLastBackup,
    refetchInterval: 30000,
  });
  if (isPending) return <Spinner />;
  return (
    <div className="card p-4 text-sm">
      <div className="text-xs uppercase tracking-wide text-slate-400">{t("admin.lastBackup")}</div>
      {data ? (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <span className="font-medium">{data.filename}</span>
          <span className="text-slate-500">{fmtDate(data.created_at)}</span>
          <span className="text-slate-400">{Math.round(data.size_bytes / 1024)} KB</span>
          <span
            className={`badge ${data.status === "ok" ? "bg-emerald-50 text-emerald-700" : "bg-amber-50 text-amber-700"}`}
          >
            {data.status}
          </span>
        </div>
      ) : (
        <div className="mt-2 text-slate-400">{t("admin.noBackups")}</div>
      )}
    </div>
  );
}

// ---- Runtime settings tab -------------------------------------------------------

function SettingsTab() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [err, setErr] = useState<string | null>(null);
  const { data, isPending } = useQuery({
    queryKey: ["adminSettings"],
    queryFn: fetchAdminSettings,
  });
  const history = useQuery({
    queryKey: ["adminSettingsHistory"],
    queryFn: fetchAdminSettingsHistory,
  });
  const patch = useMutation({
    mutationFn: ({ key, value }: { key: string; value: string | number | boolean }) =>
      patchAdminSetting(key, value),
    onSuccess: () => {
      setErr(null);
      qc.invalidateQueries({ queryKey: ["adminSettings"] });
      qc.invalidateQueries({ queryKey: ["adminSettingsHistory"] });
    },
    onError: (e) => setErr(apiErrorText(e, t("common.error"))),
  });

  const settingRow = (s: AdminSetting) => {
    const isBool = typeof s.current === "boolean";
    const isFloat = typeof s.current === "number" && !Number.isInteger(s.current);
    return (
      <tr key={s.key} className="border-t border-slate-100 dark:border-slate-800">
        <td className="py-2 font-mono text-xs">{s.key}</td>
        <td className="py-2">
          {isBool ? (
            <button
              type="button"
              className={`badge ${s.current ? "bg-emerald-50 text-emerald-700" : "bg-slate-100 text-slate-600"}`}
              onClick={() => patch.mutate({ key: s.key, value: !s.current })}
            >
              {String(s.current)}
            </button>
          ) : (
            <input
              className="input w-40"
              aria-label={s.key}
              defaultValue={String(s.current)}
              onBlur={(e) => {
                const v = isFloat ? Number(e.target.value) : e.target.value;
                if (String(v) !== String(s.current)) patch.mutate({ key: s.key, value: v });
              }}
            />
          )}
        </td>
        <td className="py-2 text-xs text-slate-400">{s.stored ?? t("admin.default")}</td>
      </tr>
    );
  };

  if (isPending) return <Spinner />;
  return (
    <div className="space-y-4">
      <Err msg={err} />
      <table className="w-full text-sm">
        <thead>
          <tr className="text-left text-xs uppercase tracking-wide text-slate-400">
            <th className="py-2">{t("admin.settingKey")}</th>
            <th className="py-2">{t("admin.settingValue")}</th>
            <th className="py-2">{t("admin.storedValue")}</th>
          </tr>
        </thead>
        <tbody>{(data ?? []).map(settingRow)}</tbody>
      </table>
      <div>
        <div className="text-xs font-semibold uppercase tracking-wide text-slate-400">
          {t("admin.settingsHistory")}
        </div>
        <ul className="mt-1 space-y-1 text-xs text-slate-500">
          {(history.data ?? []).slice(0, 10).map((h, i) => (
            <li key={i}>
              <span className="font-mono">{h.key}</span>: {h.old_value ?? "—"} →{" "}
              <span className="font-medium text-slate-700 dark:text-slate-300">{h.new_value}</span>{" "}
              <span className="text-slate-400">
                {fmtDate(h.changed_at)} · {h.changed_by?.slice(0, 8) ?? "—"}
              </span>
            </li>
          ))}
          {history.data && history.data.length === 0 && <li>{t("admin.noHistory")}</li>}
        </ul>
      </div>
    </div>
  );
}

// ---- Discovery requests tab (R17) ----------------------------------------------

function RequestsTab() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [err, setErr] = useState<string | null>(null);
  const { data, isPending } = useQuery({
    queryKey: ["adminRequests"],
    queryFn: () => fetchAdminDiscoveryRequests(),
    refetchInterval: 15000,
  });

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["adminRequests"] });
    qc.invalidateQueries({ queryKey: ["adminRuns"] });
  };
  const approve = useMutation({
    mutationFn: (id: string) => approveDiscoveryRequest(id),
    onSuccess: () => {
      setErr(null);
      invalidate();
    },
    onError: (e) => setErr(apiErrorText(e, t("common.error"))),
  });
  const reject = useMutation({
    mutationFn: ({ id, reason }: { id: string; reason: string }) =>
      rejectDiscoveryRequest(id, reason),
    onSuccess: () => {
      setErr(null);
      invalidate();
    },
    onError: (e) => setErr(apiErrorText(e, t("common.error"))),
  });

  const statusBadge = (s: DiscoveryRequestItem["status"]) => {
    const cls: Record<string, string> = {
      pending: "bg-amber-50 text-amber-700",
      started: "bg-emerald-50 text-emerald-700",
      approved: "bg-emerald-50 text-emerald-700",
      rejected: "bg-red-50 text-red-700",
    };
    return <span className={`badge ${cls[s] ?? "bg-slate-100 text-slate-600"}`}>{s}</span>;
  };

  const rows = [...(data ?? [])].sort((a, b) =>
    a.status === "pending" && b.status !== "pending" ? -1
      : b.status === "pending" && a.status !== "pending" ? 1 : 0,
  );

  return (
    <div className="space-y-3">
      <Err msg={err} />
      {isPending ? (
        <Spinner />
      ) : (
        <table className="w-full text-sm">
          <thead>
            <tr className="text-left text-xs uppercase tracking-wide text-slate-400">
              <th className="py-2">{t("admin.query")}</th>
              <th className="py-2">{t("admin.requester")}</th>
              <th className="py-2">{t("admin.status")}</th>
              <th className="py-2">{t("admin.requestNote")}</th>
              <th className="py-2">{t("admin.created")}</th>
              <th className="py-2">{t("admin.actions")}</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.id} className="border-t border-slate-100 dark:border-slate-800">
                <td className="max-w-48 py-2" title={r.query}>
                  {r.query} {r.region ? `(${r.region})` : ""}
                </td>
                <td className="py-2 text-slate-500">{r.user_email ?? r.user_id?.slice(0, 8)}</td>
                <td className="py-2">{statusBadge(r.status)}</td>
                <td className="max-w-40 truncate py-2 text-xs text-slate-500" title={String(r.review_note ?? r.rationale ?? "")}>
                  {r.status === "rejected" ? r.review_note : r.rationale}
                </td>
                <td className="py-2 text-slate-500">{fmtDate(r.created_at)}</td>
                <td className="flex gap-2 py-2">
                  {r.status === "pending" && (
                    <>
                      <button
                        type="button"
                        className="text-xs text-emerald-700 hover:underline"
                        onClick={() => approve.mutate(r.id)}
                        disabled={approve.isPending}
                      >
                        {t("admin.approve")}
                      </button>
                      <button
                        type="button"
                        className="text-xs text-red-600 hover:underline"
                        onClick={() => {
                          const reason = window.prompt(t("admin.rejectReasonPrompt")) ?? "";
                          if (reason.trim()) reject.mutate({ id: r.id, reason: reason.trim() });
                        }}
                        disabled={reject.isPending}
                      >
                        {t("admin.reject")}
                      </button>
                    </>
                  )}
                  {r.run_id && (
                    <span className="text-xs text-slate-400" title={r.run_id}>
                      → run {r.run_id.slice(0, 8)}
                    </span>
                  )}
                </td>
              </tr>
            ))}
            {rows.length === 0 && (
              <tr>
                <td colSpan={6} className="py-6 text-center text-slate-400">
                  {t("admin.noRequests")}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      )}
    </div>
  );
}

// ---- page ------------------------------------------------------------------------

/** R15: single /admin route, tabs per the brief. Admin-only (role admin). */
export default function Admin() {
  const { t } = useTranslation();
  const [tab, setTab] = useState<Tab>("users");
  const tabCls = (active: boolean) =>
    `rounded-lg px-3 py-1.5 text-sm font-medium transition ${
      active
        ? "bg-sky-600 text-white dark:text-slate-950"
        : "text-slate-600 hover:bg-slate-100 dark:hover:bg-slate-800"
    }`;
  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-bold">{t("admin.title")}</h1>
        <p className="mt-1 text-sm text-slate-500">{t("admin.subtitle")}</p>
      </div>
      <div className="flex flex-wrap gap-1 rounded-xl bg-slate-100 p-1 dark:bg-slate-800">
        {TABS.map(({ key, labelKey }) => (
          <button key={key} type="button" className={tabCls(tab === key)} onClick={() => setTab(key)}>
            {t(labelKey)}
          </button>
        ))}
      </div>
      <div className="card p-4">
        {tab === "users" && <UsersTab />}
        {tab === "runs" && <RunsTab />}
        {tab === "requests" && <RequestsTab />}
        {tab === "backups" && <BackupsTab />}
        {tab === "settings" && <SettingsTab />}
      </div>
    </div>
  );
}

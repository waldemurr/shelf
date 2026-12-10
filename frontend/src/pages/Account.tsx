import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Spinner } from "../components/Spinner";
import { useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { apiErrorText, deleteLlmConfig, fetchLlmConfig, saveLlmConfig , fetchMyDiscoveryRequests } from "../api";
import { useAuth } from "../auth";

/** R4: profile + bring-your-own LLM key. The backend never returns the key —
 *  only its last 4 characters; an empty api_key field keeps the stored one. */
function LlmKeySection() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [baseUrl, setBaseUrl] = useState("");
  const [model, setModel] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [budget, setBudget] = useState("");
  const [error, setError] = useState("");

  const q = useQuery({ queryKey: ["llm-config"], queryFn: fetchLlmConfig });

  const invalidate = () => qc.invalidateQueries({ queryKey: ["llm-config"] });

  const save = useMutation({
    mutationFn: async () => {
      setError("");
      return saveLlmConfig({
        base_url: baseUrl || undefined,
        model: model || undefined,
        api_key: apiKey,
        monthly_token_budget: budget ? Number(budget) : null,
      });
    },
    onSuccess: () => {
      setApiKey("");
      void invalidate();
    },
    onError: (e) => setError(apiErrorText(e, t("account.byo.saveFailed"))),
  });

  const remove = useMutation({
    mutationFn: deleteLlmConfig,
    onSuccess: () => {
      setBaseUrl("");
      setModel("");
      setBudget("");
      void invalidate();
    },
    onError: (e) => setError(apiErrorText(e, t("account.byo.saveFailed"))),
  });

  if (q.isPending) return null;
  if (q.isError) {
    // 403/409: the feature is disabled server-side — say so, no form.
    return (
      <div className="card space-y-2 p-5">
        <h2 className="font-semibold">{t("account.byo.title")}</h2>
        <p className="text-sm text-slate-500">{apiErrorText(q.error, t("account.byo.disabled"))}</p>
      </div>
    );
  }

  const cfg = q.data.config;
  const used = q.data.month_tokens_used;
  const budgetVal = cfg?.monthly_token_budget ?? null;

  // prefill once the config arrives (controlled inputs stay user-editable)
  if (cfg && !baseUrl && !model) {
    setBaseUrl(cfg.base_url);
    setModel(cfg.model);
    if (cfg.monthly_token_budget != null) setBudget(String(cfg.monthly_token_budget));
  }

  const input = "border rounded px-2 py-1 text-sm bg-white";
  return (
    <div className="card space-y-3 p-5">
      <div className="flex items-center gap-1.5">
        <h2 className="font-semibold">{t("account.byo.title")}</h2>
        {/* Scope note as a hover/focus tooltip instead of a jargon badge. */}
        <span
          className="group relative inline-flex cursor-help text-slate-400 hover:text-amber-600"
          tabIndex={0}
          aria-label={t("account.byo.warning")}
        >
          <svg
            xmlns="http://www.w3.org/2000/svg"
            viewBox="0 0 20 20"
            fill="currentColor"
            className="h-4 w-4"
            aria-hidden="true"
            focusable="false"
          >
            <path
              fillRule="evenodd"
              d="M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0Zm-7-4a1 1 0 1 1-2 0 1 1 0 0 1 2 0ZM9 9a.75.75 0 0 0 0 1.5h.253a.25.25 0 0 1 .244.304l-.459 2.066A1.75 1.75 0 0 0 10.747 15H11a.75.75 0 0 0 0-1.5h-.253a.25.25 0 0 1-.244-.304l.459-2.066A1.75 1.75 0 0 0 9.253 9H9Z"
              clipRule="evenodd"
            />
          </svg>
          <span
            role="tooltip"
            className="pointer-events-none absolute left-0 top-full z-10 mt-2 w-72 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs leading-relaxed text-amber-900 opacity-0 shadow-md transition-opacity group-hover:opacity-100 group-focus-within:opacity-100"
          >
            {t("account.byo.warning")}
          </span>
        </span>
      </div>
      {cfg && (
        <div className="text-sm text-slate-600">
          <span className="text-slate-400">{t("account.byo.current")}: </span>
          {cfg.model} @ {cfg.base_url}
          {cfg.key_last4 && <> · {t("account.byo.keyLast4")} ••••{cfg.key_last4}</>}
          {" · "}
          {t("account.byo.monthUsed", { used })}
          {budgetVal != null && <> / {budgetVal}</>}
        </div>
      )}
      <div className="flex flex-wrap gap-2 text-sm">
        <label className="flex flex-col gap-1">
          <span className="text-xs text-slate-500">Base URL</span>
          <input
            className={`${input} w-72`}
            placeholder="https://openrouter.ai/api/v1"
            value={baseUrl}
            onChange={(e) => setBaseUrl(e.target.value)}
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-xs text-slate-500">Model</span>
          <input
            className={`${input} w-48`}
            placeholder="meta-llama/llama-3.1-70b-instruct"
            value={model}
            onChange={(e) => setModel(e.target.value)}
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-xs text-slate-500">{t("account.byo.apiKey")}</span>
          <input
            className={`${input} w-56`}
            type="password"
            placeholder={cfg?.key_last4 ? `••••${cfg.key_last4}` : "sk-…"}
            value={apiKey}
            onChange={(e) => setApiKey(e.target.value)}
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-xs text-slate-500">{t("account.byo.budget")}</span>
          <input
            className={`${input} w-28`}
            inputMode="numeric"
            placeholder="—"
            value={budget}
            onChange={(e) => setBudget(e.target.value.replace(/[^\d]/g, ""))}
          />
        </label>
      </div>
      {error && <p className="text-sm text-rose-600">{error}</p>}
      <div className="flex items-center gap-3">
        <button
          onClick={() => save.mutate()}
          disabled={save.isPending}
          className="rounded bg-sky-600 px-3 py-1 text-sm text-white hover:bg-sky-700 disabled:opacity-50"
        >
          {t("account.byo.save")}
        </button>
        {cfg && (
          <button
            onClick={() => remove.mutate()}
            disabled={remove.isPending}
            className="text-sm text-slate-500 hover:underline"
          >
            {t("account.byo.delete")}
          </button>
        )}
        {save.isSuccess && !error && (
          <span className="text-sm text-emerald-600">{t("account.byo.saved")}</span>
        )}
      </div>
    </div>
  );
}

/** Manager task #5: own profile. Saved/notes/history land here once the
 *  backend exposes those endpoints. */
/** R17: a buyer's queued discovery requests with their review status. */
function MyRequestsSection() {
  const { t } = useTranslation();
  const { data, isPending } = useQuery({
    queryKey: ["myDiscoveryRequests"],
    queryFn: fetchMyDiscoveryRequests,
    refetchInterval: 20000,
  });
  if (isPending) return <Spinner className="h-4 w-4" />;
  if (!data || data.length === 0) return null;
  const statusCls: Record<string, string> = {
    pending: "bg-amber-50 text-amber-700",
    started: "bg-emerald-50 text-emerald-700",
    approved: "bg-emerald-50 text-emerald-700",
    rejected: "bg-red-50 text-red-700",
  };
  return (
    <div className="card space-y-2 p-5">
      <div className="text-sm font-semibold">{t("account.myRequests")}</div>
      <ul className="space-y-2 text-sm">
        {data.map((r) => (
          <li key={r.id} className="flex flex-wrap items-center gap-2">
            <span className="font-medium">{r.query}</span>
            {r.region && <span className="text-slate-400">({r.region})</span>}
            <span className={`badge ${statusCls[r.status] ?? "bg-slate-100 text-slate-600"}`}>
              {t(`account.requestStatus.${r.status}`)}
            </span>
            {r.status === "rejected" && r.review_note && (
              <span className="text-xs text-red-500">{r.review_note}</span>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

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
      <LlmKeySection />
      <MyRequestsSection />
      <p className="text-xs text-slate-400">{t("account.comingSoon")}</p>
    </div>
  );
}

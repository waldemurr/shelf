import { useState } from "react";
import type { FormEvent } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { apiErrorText, fetchDiscoverRun, RUNS_KEY, startDiscover } from "../api";
import { REGIONS } from "../catalog";
import { Spinner } from "../components/Spinner";
import { StatusBadge } from "../components/badges";
import type { DiscoverRun, DiscoverStats } from "../types";

type RunEntry = { run_id: string; query: string; region: string | null; startedAt: string };

function loadRuns(): RunEntry[] {
  try {
    return JSON.parse(localStorage.getItem(RUNS_KEY) ?? "[]") as RunEntry[];
  } catch {
    return [];
  }
}

function RunRow({ entry }: { entry: RunEntry }) {
  const { t } = useTranslation();
  // Discovery is async on the worker: poll until the run is done/failed.
  const { data, isError } = useQuery({
    queryKey: ["discover", entry.run_id],
    queryFn: () => fetchDiscoverRun(entry.run_id),
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      return status === "pending" || status === "running" ? 2500 : false;
    },
    retry: false,
    staleTime: 0,
  });

  return (
    <div className="card flex flex-wrap items-center gap-x-4 gap-y-1 p-4 text-sm">
      <div className="min-w-[200px] flex-1">
        <div className="font-medium text-slate-800">{entry.query}</div>
        <div className="text-xs text-slate-400">
          {[entry.region, new Date(entry.startedAt).toLocaleString()].filter(Boolean).join(" · ")}
        </div>
      </div>
      {isError ? (
        <span className="text-xs text-slate-400">{t("discover.runUnavailable")}</span>
      ) : data ? (
        <>
          <StatusBadge status={data.status} />
          <div className="text-xs text-slate-500">
            {t("discover.sourcesFound", { n: data.sources_found })} ·{" "}
            {t("discover.sourcesBreakdown", {
              new: data.sources_new ?? 0,
              existing: data.sources_existing ?? 0,
            })}{" "}
            · {t("discover.suppliersFound", { n: data.suppliers_found })}
          </div>
          {data.status === "done" && data.sources_new === 0 && (
            <div className="w-full text-xs text-slate-500" role="status">
              {(data.sources_existing ?? 0) > 0
                ? t("discover.allKnown")
                : t("discover.nothingFound")}
            </div>
          )}
          {data.stats?.region_expanded_from_city && (
            <div className="w-full text-xs text-slate-400">
              {t("discover.regionExpanded", {
                city: data.stats.region_expanded_from_city.city,
                region: data.stats.region_expanded_from_city.region,
              })}
            </div>
          )}
          {data.status === "done" &&
            data.sources_new === 0 &&
            data.stats?.diagnosis && <WhyBlock diag={data.stats.diagnosis} />}
          {data.status === "done" && data.stats && <RunDetails stats={data.stats} />}
        </>
      ) : (
        <Spinner className="h-3.5 w-3.5" />
      )}
    </div>
  );
}

/** R11: collapsible "why nothing was found" — funnel counts only, no LLM text. */
function WhyBlock({
  diag,
}: {
  diag: NonNullable<DiscoverStats["diagnosis"]>;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <div className="w-full">
      <button
        type="button"
        className="text-xs text-slate-400 underline hover:text-slate-600"
        onClick={() => setOpen((v) => !v)}
      >
        {t("discover.why")}
      </button>
      {open && (
        <div className="mt-1 space-y-1">
          <ul className="space-y-0.5 text-[11px] text-slate-500">
            {(diag.rounds ?? []).map((r, i) => (
              <li key={i}>
                {t("discover.whyRound", {
                  round: String(r.round),
                  serp: r.serp_urls ?? 0,
                  junk: r.junk_prefiltered ?? 0,
                  fetchFailed: r.fetch_failed ?? 0,
                  classifier: r.classifier_rejected ?? 0,
                  unparseable: r.llm_unparseable ?? 0,
                  accepted: (r.accepted_new ?? 0) + (r.accepted_existing ?? 0),
                  relaxed: r.relaxed_accepted ?? 0,
                })}
              </li>
            ))}
          </ul>
          {diag.classifier_rejected_confidence_histogram && (
            <div className="text-[11px] text-slate-400">
              {t("discover.whyHistogram", {
                hist: Object.entries(diag.classifier_rejected_confidence_histogram)
                  .filter(([, n]) => n > 0)
                  .map(([bin, n]) => `${bin}: ${n}`)
                  .join(", ") || "—",
              })}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/** Collapsible engineering-focused per-run metrics (discovery_runs.stats). */
function RunDetails({ stats }: { stats: DiscoverStats }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <div className="w-full">
      <button
        type="button"
        className="text-xs text-slate-400 underline hover:text-slate-600"
        onClick={() => setOpen((v) => !v)}
      >
        {t("discover.details")}
      </button>
      {open && (
        <pre className="mt-1 overflow-x-auto rounded bg-slate-50 p-2 text-[11px] text-slate-600">
          {JSON.stringify(stats, null, 2)}
        </pre>
      )}
    </div>
  );
}

/** Manager task #3: discover new suppliers on demand and watch the run. */
export default function Discover() {
  const { t } = useTranslation();
  const [query, setQuery] = useState("");
  const [region, setRegion] = useState("");
  const [runs, setRuns] = useState<RunEntry[]>(loadRuns);
  const [formError, setFormError] = useState<string | null>(null);

  const mutation = useMutation({
    mutationFn: () => startDiscover(query.trim(), region.trim() || undefined),
    onSuccess: (run: DiscoverRun) => {
      const entry: RunEntry = {
        run_id: run.run_id,
        query: query.trim(),
        region: region.trim() || null,
        startedAt: new Date().toISOString(),
      };
      const next = [entry, ...runs].slice(0, 8);
      setRuns(next);
      localStorage.setItem(RUNS_KEY, JSON.stringify(next));
      setQuery("");
      setRegion("");
      setFormError(null);
    },
    onError: (e) => setFormError(apiErrorText(e, t("common.error"))),
  });

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!query.trim() || mutation.isPending) return;
    mutation.mutate();
  }

  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-xl font-bold">{t("discover.title")}</h1>
        <p className="mt-1 text-sm text-slate-500">{t("discover.subtitle")}</p>
      </div>

      <form onSubmit={submit} className="card grid gap-3 p-4 md:grid-cols-[2fr_1fr_auto]">
        <input
          className="input"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={t("discover.queryPlaceholder")}
          aria-label={t("discover.query")}
          required
        />
        <div>
          <input
            className="input"
            list="discover-regions"
            value={region}
            onChange={(e) => setRegion(e.target.value)}
            placeholder={t("discover.region")}
            aria-label={t("discover.region")}
          />
          <datalist id="discover-regions">
            {REGIONS.map((r) => (
              <option key={r} value={r} />
            ))}
          </datalist>
        </div>
        <button type="submit" className="btn-primary" disabled={!query.trim() || mutation.isPending}>
          {mutation.isPending ? (
            <>
              <Spinner className="h-3.5 w-3.5 border-white/40 border-t-white" />
              {t("discover.starting")}
            </>
          ) : (
            t("discover.start")
          )}
        </button>
        {formError && (
          <div className="text-sm text-red-600 md:col-span-3" role="alert">
            {formError}
          </div>
        )}
      </form>

      <div className="space-y-2">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-400">
          {t("discover.runs")}
        </h2>
        {runs.length === 0 ? (
          <div className="card p-8 text-center text-sm text-slate-500">{t("discover.empty")}</div>
        ) : (
          runs.map((entry) => <RunRow key={entry.run_id} entry={entry} />)
        )}
      </div>
    </div>
  );
}

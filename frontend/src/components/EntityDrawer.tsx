import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { fetchDiscoverRun, fetchSupplier } from "../api";
import { Spinner } from "./Spinner";
import { CompletenessBadge } from "./badges";
import MarkdownText from "./MarkdownText";
import { formatPlace, formatPrice } from "../format";
import type { SupplierContact } from "../types";

/**
 * R14: Claude-style right-hand drawer. Opens over the chat (chat stays
 * mounted), URL-aware via ?panel=<kind>:<id>, mobile = full-screen sheet.
 * Uses ONLY existing endpoints: /suppliers/{id}, /discover/{id},
 * /suppliers/{id}/offers comes with the supplier fetch.
 */

const KIND_ICONS: Record<string, string> = {
  supplier: "🏭",
  discovery_run: "🔎",
  offer: "🏷️",
};

function Backdrop({ onClose }: { onClose: () => void }) {
  return (
    <div
      className="fixed inset-0 z-40 bg-slate-900/30"
      onClick={onClose}
      aria-hidden
    />
  );
}

function CloseBtn({ onClose }: { onClose: () => void }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      onClick={onClose}
      aria-label={t("common.close")}
      className="rounded-lg px-2 py-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
    >
      ✕
    </button>
  );
}

/** Compact supplier card: the decision-relevant slice, full page one click away. */
function SupplierPanel({ id, onClose }: { id: string; onClose: () => void }) {
  const { t, i18n } = useTranslation();
  const { data, isPending } = useQuery({
    queryKey: ["supplier", id],
    queryFn: () => fetchSupplier(id),
    enabled: true,
  });

  return (
    <>
      <div className="flex items-center justify-between border-b border-slate-100 px-4 py-3 dark:border-slate-800">
        <div className="text-xs font-semibold uppercase tracking-wide text-slate-400">
          {KIND_ICONS.supplier} {t("panel.supplier")}
        </div>
        <CloseBtn onClose={onClose} />
      </div>
      <div className="flex-1 overflow-y-auto p-4">
        {isPending && (
          <div className="flex justify-center py-10">
            <Spinner />
          </div>
        )}
        {data && (
          <div className="space-y-4">
            <div>
              <div className="flex items-start justify-between gap-2">
                <h2 className="text-base font-bold">{data.name}</h2>
                <CompletenessBadge value={data.data_completeness} title={t("supplier.completeness")} />
              </div>
              {formatPlace(data) && (
                <div className="mt-0.5 text-xs text-slate-500">{formatPlace(data)}</div>
              )}
            </div>
            <div className="grid grid-cols-2 gap-2 text-sm">
              <div>
                <div className="text-xs uppercase text-slate-400">{t("supplier.price")}</div>
                <div className="font-semibold text-sky-700">
                  {formatPrice(data, i18n.language) ?? "—"}
                </div>
              </div>
              <div>
                <div className="text-xs uppercase text-slate-400">{t("supplier.moq")}</div>
                <div>{data.moq_text ?? "—"}</div>
              </div>
            </div>
            {data.description && (
              <MarkdownText text={data.description} className="text-sm text-slate-600" />
            )}
            {(data.contacts?.length ?? 0) > 0 && (
              <div>
                <div className="text-xs font-medium uppercase tracking-wide text-slate-400">
                  {t("supplier.contacts")}
                </div>
                <ul className="mt-1 space-y-1">
                  {(data.contacts as SupplierContact[]).slice(0, 6).map((c, i) => (
                    <li key={i} className="flex flex-wrap items-center gap-2 text-sm">
                      <span className="badge bg-slate-100 text-slate-600">{c.type}</span>
                      <span className="font-medium">{c.value}</span>
                      {c.role && <span className="text-xs text-slate-500">{c.role}</span>}
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {(data.locations?.length ?? 0) > 0 && (
              <div>
                <div className="text-xs font-medium uppercase tracking-wide text-slate-400">
                  {t("panel.locations")}
                </div>
                <div className="mt-1 flex flex-wrap gap-1">
                  {data.locations!.slice(0, 6).map((l) => (
                    <span key={l.id} className="badge bg-slate-100 text-slate-600">
                      {l.is_primary ? "★ " : ""}
                      {l.city || l.region || l.kind}
                    </span>
                  ))}
                </div>
              </div>
            )}
            <Link
              to={`/suppliers/${id}`}
              className="btn-ghost w-full"
              onClick={onClose}
            >
              {t("panel.openFull")}
            </Link>
          </div>
        )}
      </div>
    </>
  );
}

/** Discovery-run status: the same counters the Discover page shows. */
function RunPanel({ id, onClose }: { id: string; onClose: () => void }) {
  const { t } = useTranslation();
  const { data, isPending } = useQuery({
    queryKey: ["discoverRun", id],
    queryFn: () => fetchDiscoverRun(id),
    refetchInterval: (q) =>
      q.state.data && ["pending", "running"].includes(q.state.data.status) ? 4000 : false,
  });

  const rows: [string, unknown][] = data
    ? [
        [t("panel.runStatus"), data.status],
        [t("panel.runSourcesNew"), data.sources_new],
        [t("panel.runSourcesExisting"), data.sources_existing],
        [t("panel.runSuppliers"), data.suppliers_found],
        [t("panel.runRounds"), data.stats?.rounds ?? "—"],
        [t("panel.runUrls"), data.stats?.urls_fetched ?? "—"],
        [t("panel.runDuration"), data.stats?.duration_ms ? `${Math.round(data.stats.duration_ms / 1000)}s` : "—"],
      ]
    : [];

  return (
    <>
      <div className="flex items-center justify-between border-b border-slate-100 px-4 py-3 dark:border-slate-800">
        <div className="text-xs font-semibold uppercase tracking-wide text-slate-400">
          {KIND_ICONS.discovery_run} {t("panel.discoveryRun")}
        </div>
        <CloseBtn onClose={onClose} />
      </div>
      <div className="flex-1 overflow-y-auto p-4">
        {isPending && (
          <div className="flex justify-center py-10">
            <Spinner />
          </div>
        )}
        {data && (
          <div className="space-y-3">
            {data.query && <div className="text-sm font-medium">{data.query}</div>}
            <dl className="space-y-1 text-sm">
              {rows.map(([k, v]) => (
                <div key={k} className="flex justify-between gap-2">
                  <dt className="text-slate-400">{k}</dt>
                  <dd className="font-medium text-slate-700">{String(v ?? "—")}</dd>
                </div>
              ))}
            </dl>
            <Link to="/discover" className="btn-ghost w-full" onClick={onClose}>
              {t("panel.openDiscover")}
            </Link>
          </div>
        )}
      </div>
    </>
  );
}

/** ?panel=<kind>:<id> — unknown kinds render a friendly empty state. */
export default function EntityDrawer({
  panel,
  onClose,
}: {
  panel: string | null;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  if (!panel) return null;
  const idx = panel.indexOf(":");
  const kind = idx > 0 ? panel.slice(0, idx) : "";
  const id = idx > 0 ? panel.slice(idx + 1) : "";
  if (!id) return null;

  return (
    <>
      <Backdrop onClose={onClose} />
      <aside
        className="fixed inset-y-0 right-0 z-50 flex w-full flex-col border-l border-slate-200 bg-white shadow-xl sm:w-[420px] dark:border-slate-700 dark:bg-slate-900"
        role="dialog"
        aria-label={t("panel.title")}
      >
        {kind === "supplier" && <SupplierPanel id={id} onClose={onClose} />}
        {kind === "discover" && <RunPanel id={id} onClose={onClose} />}
        {!["supplier", "discover"].includes(kind) && (
          <div className="p-6 text-center text-sm text-slate-400">{t("panel.unknown")}</div>
        )}
      </aside>
    </>
  );
}

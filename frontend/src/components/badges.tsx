import { useTranslation } from "react-i18next";
import type { DiscoverStatus } from "../types";

/** 0..1 completeness from the backend, rendered as a colored percentage. */
export function CompletenessBadge({ value, title }: { value: number; title?: string }) {
  const pct = Math.round(value * 100);
  const tone =
    value >= 0.8
      ? "bg-emerald-50 text-emerald-700"
      : value >= 0.5
        ? "bg-amber-50 text-amber-700"
        : "bg-slate-100 text-slate-600";
  return (
    <span className={`badge ${tone}`} title={title}>
      {pct}%
    </span>
  );
}

const STATUS_TONE: Record<DiscoverStatus, string> = {
  pending: "bg-slate-100 text-slate-600",
  running: "bg-sky-50 text-sky-700 animate-pulse",
  done: "bg-emerald-50 text-emerald-700",
  failed: "bg-red-50 text-red-700",
  cancelled: "bg-amber-50 text-amber-700", // R18
};

export function StatusBadge({ status }: { status: DiscoverStatus }) {
  const { t } = useTranslation();
  return (
    <span className={`badge ${STATUS_TONE[status]}`}>{t(`discover.statuses.${status}`)}</span>
  );
}

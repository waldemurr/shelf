import { Link } from "react-router-dom";
import { useTranslation } from "react-i18next";
import type { SupplierCard } from "../types";
import { CompletenessBadge } from "./badges";
import { formatPlace, formatPrice } from "../format";

/** Compact ranked-list card (feed / search results). */
export default function SupplierCardItem({ supplier }: { supplier: SupplierCard }) {
  const { t, i18n } = useTranslation();
  const price = formatPrice(supplier, i18n.language);
  const place = formatPlace(supplier);

  return (
    <div className="card p-4 transition hover:shadow-md">
      <div className="flex items-start justify-between gap-3">
        <Link
          to={`/suppliers/${supplier.id}`}
          className="text-base font-semibold text-sky-700 hover:underline"
        >
          {supplier.name}
        </Link>
        <CompletenessBadge value={supplier.data_completeness} title={t("supplier.completeness")} />
      </div>
      {place && <div className="mt-1 text-sm text-slate-500">{place}</div>}
      {(supplier.locations_count ?? 0) > 1 && (
        <div className="mt-1">
          <span className="badge bg-indigo-50 text-indigo-700">
            🏢 {t("supplier.locationsBadge", { n: supplier.locations_count })}
          </span>
        </div>
      )}
      {supplier.description && (
        <p className="mt-2 line-clamp-2 text-sm text-slate-700">{supplier.description}</p>
      )}
      {supplier.categories && supplier.categories.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-1">
          {supplier.categories.slice(0, 5).map((c) => (
            <span key={c.name_en} className="badge bg-emerald-50 text-emerald-700">
              {i18n.language === "ru" ? c.name_ru : c.name_en}
            </span>
          ))}
          {supplier.categories.length > 5 && (
            <span className="badge bg-slate-100 text-slate-500">
              +{supplier.categories.length - 5}
            </span>
          )}
        </div>
      )}
      <div className="mt-3 flex flex-wrap gap-2">
        {price && (
          <span className="badge bg-sky-50 text-sky-700">
            {t("supplier.price")}: {price}
          </span>
        )}
        {supplier.moq_text && (
          <span className="badge bg-slate-100 text-slate-600">
            {t("supplier.moq")}: {supplier.moq_text}
          </span>
        )}
      </div>
    </div>
  );
}

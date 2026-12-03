import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { searchSuppliers } from "../api";
import { CATEGORIES, REGIONS } from "../catalog";
import { useDebounced } from "../hooks";
import SupplierCardItem from "../components/SupplierCardItem";
import { Spinner } from "../components/Spinner";
import { useAuth } from "../auth";

const PAGE_SIZE = 20;

/** Manager task #1: find and rank suppliers by category, region, free text. */
export default function Feed() {
  const { t, i18n } = useTranslation();
  const { token } = useAuth();
  const isRu = i18n.language.startsWith("ru");

  const [qInput, setQInput] = useState("");
  const q = useDebounced(qInput, 400);
  const [category, setCategory] = useState("");
  const [region, setRegion] = useState("");
  const [page, setPage] = useState(1);

  useEffect(() => {
    setPage(1);
  }, [q, category, region]);

  const { data, isPending, isError, isSuccess, refetch } = useQuery({
    queryKey: ["suppliers", { q, category, region, page }],
    queryFn: () => searchSuppliers({ q, category, region, page, pageSize: PAGE_SIZE }),
    placeholderData: keepPreviousData,
  });

  const total = data?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-bold">{t("feed.title")}</h1>
        <p className="mt-1 text-sm text-slate-500">{t("feed.subtitle")}</p>
      </div>

      <div className="card grid gap-3 p-4 md:grid-cols-[2fr_1fr_1fr]">
        <input
          className="input"
          value={qInput}
          onChange={(e) => setQInput(e.target.value)}
          placeholder={t("feed.searchPlaceholder")}
          aria-label={t("feed.title")}
        />
        <select
          className="input"
          value={category}
          onChange={(e) => setCategory(e.target.value)}
          aria-label={t("feed.allCategories")}
        >
          <option value="">{t("feed.allCategories")}</option>
          {CATEGORIES.map((c) => (
            <option key={c.value} value={c.value}>
              {isRu ? c.ru : c.en}
            </option>
          ))}
        </select>
        <div>
          <input
            className="input"
            list="regions"
            value={region}
            onChange={(e) => setRegion(e.target.value)}
            placeholder={t("feed.regionPlaceholder")}
          />
          <datalist id="regions">
            {REGIONS.map((r) => (
              <option key={r} value={r} />
            ))}
          </datalist>
        </div>
      </div>

      {!token && (
        <div className="rounded-lg border border-sky-200 bg-sky-50 px-4 py-2 text-sm text-sky-800">
          {t("feed.anonymousHint")}{" "}
          <Link to="/auth" className="font-medium underline">
            {t("common.login")}
          </Link>
        </div>
      )}

      {isPending ? (
        <div className="flex justify-center py-12">
          <Spinner />
        </div>
      ) : isError ? (
        <div className="py-12 text-center text-sm text-red-600">
          {t("common.error")}{" "}
          <button type="button" className="underline" onClick={() => refetch()}>
            {t("common.retry")}
          </button>
        </div>
      ) : (
        isSuccess && (
          <>
            <div className="text-sm text-slate-500">{t("feed.resultsFound", { total })}</div>
            {data.items.length === 0 ? (
              <div className="card p-12 text-center text-sm text-slate-500">
                {t("feed.noResults")}
              </div>
            ) : (
              <div className="grid gap-3">
                {data.items.map((s) => (
                  <SupplierCardItem key={s.id} supplier={s} />
                ))}
              </div>
            )}
            {totalPages > 1 && (
              <div className="flex items-center justify-between pt-2">
                <button
                  type="button"
                  className="btn-ghost"
                  disabled={page <= 1}
                  onClick={() => setPage((p) => p - 1)}
                >
                  {t("common.prev")}
                </button>
                <span className="text-sm text-slate-500">
                  {t("common.pageOf", { page, total: totalPages })}
                </span>
                <button
                  type="button"
                  className="btn-ghost"
                  disabled={page >= totalPages}
                  onClick={() => setPage((p) => p + 1)}
                >
                  {t("common.next")}
                </button>
              </div>
            )}
          </>
        )
      )}
    </div>
  );
}

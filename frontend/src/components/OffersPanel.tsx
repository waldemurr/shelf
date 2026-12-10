import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { createOffer, fetchOfferHistory, fetchOffers, revertOffer, updateOffer } from "../api";
import type { Offer, OfferInput, PriceTier } from "../types";
import MarkdownText from "./MarkdownText";

const FRESHNESS_CLASS: Record<Offer["freshness"], string> = {
  green: "bg-emerald-50 text-emerald-700",
  yellow: "bg-amber-50 text-amber-700",
  red: "bg-rose-50 text-rose-700",
};

function FreshnessBadge({ freshness }: { freshness: Offer["freshness"] }) {
  const { t } = useTranslation();
  return (
    <span className={`badge ${FRESHNESS_CLASS[freshness]}`}>
      ● {t(`offers.freshness.${freshness}`)}
    </span>
  );
}

function fmtTier(tier: PriceTier, lang: string): string {
  const range = tier.max != null ? `${tier.min ?? 0}–${tier.max}` : `от ${tier.min ?? 0}`;
  return `${range} → ${tier.price} ${tier.currency ?? ""} / ${tier.unit ?? ""}`.trim();
}

/** Editable form for one offer (manager-only). */
function OfferForm({
  supplierId,
  offer,
  onDone,
}: {
  supplierId: string;
  offer?: Offer;
  onDone: () => void;
}) {
  const { t, i18n } = useTranslation();
  const qc = useQueryClient();
  const [priceText, setPriceText] = useState(
    offer?.price_tiers?.map((x) => `${x.min ?? 0}-${x.max ?? ""}:${x.price}`).join(", ") ?? "1-10:50, 11-:45",
  );
  const [capacity, setCapacity] = useState(offer?.capacity_value?.toString() ?? "");
  const [period, setPeriod] = useState(offer?.capacity_period ?? "месяц");
  const [moq, setMoq] = useState(offer?.moq_min?.toString() ?? "");
  const [until, setUntil] = useState(offer?.valid_until?.slice(0, 10) ?? "");
  const [notes, setNotes] = useState(offer?.notes ?? "");

  const save = useMutation({
    mutationFn: async () => {
      const tiers: PriceTier[] = priceText
        .split(",")
        .map((chunk) => chunk.trim())
        .filter(Boolean)
        .map((chunk) => {
          const [range, price] = chunk.split(":");
          const [min, max] = range.split("-");
          return {
            min: min ? Number(min) : null,
            max: max ? Number(max) : null,
            price: Number(price),
            currency: "RUB",
            unit: "кг",
          };
        });
      const body: OfferInput = {
        price_tiers: tiers,
        capacity_value: capacity ? Number(capacity) : null,
        capacity_period: period,
        moq_min: moq ? Number(moq) : null,
        moq_unit: moq ? "кг" : null,
        valid_until: until || null,
        notes: notes || null,
        source: "manual_call",
      };
      return offer
        ? updateOffer(supplierId, offer.id, body)
        : createOffer(supplierId, body);
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["offers", supplierId] });
      onDone();
    },
  });

  const input = "border rounded px-2 py-1 text-sm bg-white";
  return (
    <div className="space-y-2 rounded-lg border border-slate-200 p-3">
      <div className="flex flex-wrap gap-2 text-sm">
        <label className="flex flex-col gap-1">
          <span className="text-xs text-slate-500">{t("offers.tiers")}</span>
          <input className={`${input} w-64`} value={priceText} onChange={(e) => setPriceText(e.target.value)} />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-xs text-slate-500">{t("offers.capacity")}</span>
          <span className="flex gap-1">
            <input className={`${input} w-24`} value={capacity} onChange={(e) => setCapacity(e.target.value)} />
            <select className={input} value={period} onChange={(e) => setPeriod(e.target.value)}>
              <option value="день">{t("offers.perDay")}</option>
              <option value="месяц">{t("offers.perMonth")}</option>
              <option value="год">{t("offers.perYear")}</option>
            </select>
          </span>
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-xs text-slate-500">{t("offers.moq")}</span>
          <input className={`${input} w-20`} value={moq} onChange={(e) => setMoq(e.target.value)} />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-xs text-slate-500">{t("offers.validUntil")}</span>
          <input type="date" className={input} value={until} onChange={(e) => setUntil(e.target.value)} />
        </label>
      </div>
      <label className="flex flex-col gap-1 text-sm">
        <span className="text-xs text-slate-500">{t("offers.notes")}</span>
        <input className={input} value={notes} onChange={(e) => setNotes(e.target.value)} />
      </label>
      <div className="flex items-center gap-2">
        <button
          onClick={() => save.mutate()}
          disabled={save.isPending}
          className="rounded bg-sky-600 px-3 py-1 text-sm text-white hover:bg-sky-700 disabled:opacity-50"
        >
          {t("offers.save")}
        </button>
        <button onClick={onDone} className="text-sm text-slate-500 hover:underline">
          {t("offers.cancel")}
        </button>
        {save.isError && <span className="text-sm text-rose-600">{t("offers.saveFailed")}</span>}
      </div>
    </div>
  );
}

/** Change log with attribution (manager-only). */
function OfferHistory({ supplierId, offerId }: { supplierId: string; offerId: string }) {
  const { t } = useTranslation();
  const { data, isPending } = useQuery({
    queryKey: ["offer-history", supplierId, offerId],
    queryFn: () => fetchOfferHistory(supplierId, offerId),
  });
  if (isPending) return <div className="mt-2 text-xs text-slate-400">…</div>;
  return (
    <ul className="mt-2 space-y-1">
      {(data ?? []).map((h) => (
        <li key={h.id} className="text-xs text-slate-500">
          <span className="font-medium text-slate-700">{h.action}</span>
          {" · "}
          {h.changed_at ? new Date(h.changed_at).toLocaleString() : "—"}
          {" · "}
          {t("offers.changedBy")}: {h.changed_by?.slice(0, 8) ?? "—"}
        </li>
      ))}
    </ul>
  );
}

/** R3 offers section: public list with freshness lights; managers get a
    create/edit form, revert and the change log. */
export default function OffersPanel({ supplierId, isManager }: { supplierId: string; isManager: boolean }) {
  const { t, i18n } = useTranslation();
  const qc = useQueryClient();
  const [editing, setEditing] = useState<Offer | "new" | null>(null);
  const [historyFor, setHistoryFor] = useState<string | null>(null);

  const { data: offers, isPending } = useQuery({
    queryKey: ["offers", supplierId],
    queryFn: () => fetchOffers(supplierId),
  });

  const revert = useMutation({
    mutationFn: (offerId: string) => revertOffer(supplierId, offerId),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["offers", supplierId] }),
  });

  return (
    <div className="space-y-3">
      {isPending && <div className="text-sm text-slate-400">…</div>}
      {(offers ?? []).length === 0 && !isPending && (
        <div className="text-sm text-slate-500">{t("offers.none")}</div>
      )}
      {(offers ?? []).map((o) => (
        <div key={o.id} className="rounded-lg border border-slate-100 p-3">
          <div className="flex flex-wrap items-center gap-2">
            <FreshnessBadge freshness={o.freshness} />
            {(o.price_tiers ?? []).map((tier, i) => (
              <span key={i} className="badge bg-sky-50 text-sky-700">
                {fmtTier(tier, i18n.language)}
              </span>
            ))}
            {o.capacity_value != null && (
              <span className="badge bg-slate-100 text-slate-600">
                {t("offers.capacityShort")}: {o.capacity_value} / {o.capacity_period ?? "—"}
              </span>
            )}
            {o.moq_min != null && (
              <span className="badge bg-slate-100 text-slate-600">
                {t("offers.moq")}: {o.moq_min} {o.moq_unit ?? ""}
              </span>
            )}
            {o.valid_until && (
              <span className="text-xs text-slate-400">
                {t("offers.validUntil")}: {o.valid_until.slice(0, 10)}
              </span>
            )}
          </div>
          {/* R12: offer notes can originate from the LLM — sanitized markdown */}
          {o.notes && <MarkdownText text={o.notes} className="mt-1 text-sm text-slate-500" />}
          {isManager && (
            <div className="mt-2 flex gap-3 text-xs">
              <button onClick={() => setEditing(o)} className="text-sky-700 hover:underline">
                {t("offers.edit")}
              </button>
              <button
                onClick={() => revert.mutate(o.id)}
                disabled={revert.isPending}
                className="text-amber-700 hover:underline"
              >
                {t("offers.revert")}
              </button>
              <button
                onClick={() => setHistoryFor(historyFor === o.id ? null : o.id)}
                className="text-slate-500 hover:underline"
              >
                {t("offers.history")}
              </button>
            </div>
          )}
          {isManager && historyFor === o.id && (
            <OfferHistory supplierId={supplierId} offerId={o.id} />
          )}
          {isManager && editing === o.id && (
            <div className="mt-2">
              <OfferForm supplierId={supplierId} offer={o} onDone={() => setEditing(null)} />
            </div>
          )}
        </div>
      ))}

      {isManager && editing === "new" && (
        <OfferForm supplierId={supplierId} onDone={() => setEditing(null)} />
      )}
      {isManager && (
        <button
          onClick={() => setEditing(editing === "new" ? null : "new")}
          className="rounded border border-sky-200 px-3 py-1 text-sm text-sky-700 hover:bg-sky-50"
        >
          + {t("offers.add")}
        </button>
      )}
    </div>
  );
}

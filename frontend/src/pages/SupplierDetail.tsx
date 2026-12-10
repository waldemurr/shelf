import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { fetchSupplier } from "../api";
import { useAuth } from "../auth";
import CardEditor from "../components/CardEditor";
import MarkdownText from "../components/MarkdownText";
import { Spinner } from "../components/Spinner";
import { CompletenessBadge } from "../components/badges";
import OffersPanel from "../components/OffersPanel";
import { asText, formatPlace, formatPrice } from "../format";
import type { SupplierContact } from "../types";

/** R7: contacts are a team with roles — group them for the supplier card. */
function groupContacts(contacts: SupplierContact[]): { role: string | null; items: SupplierContact[] }[] {
  const withRole = new Map<string, SupplierContact[]>();
  const plain: SupplierContact[] = [];
  for (const c of contacts) {
    if (c.role) {
      const key = c.role.toLowerCase();
      if (!withRole.has(key)) withRole.set(key, []);
      withRole.get(key)!.push(c);
    } else {
      plain.push(c);
    }
  }
  const sections: { role: string | null; items: SupplierContact[] }[] = [...withRole.entries()]
    // sales/manager lines first, the rest alphabetically
    .sort(([a], [b]) => {
      const rank = (r: string) =>
        /продаж|менеджер|sales/.test(r) ? 0 : /логист| logistics/.test(r) ? 1 : 2;
      return rank(a) - rank(b) || a.localeCompare(b);
    })
    .map(([key, items]) => ({ role: items[0].role ?? key, items }));
  if (plain.length > 0) sections.push({ role: null, items: plain });
  return sections;
}

/** R7+R1: grouped contact list, reused for supplier-level and per-location blocks. */
function ContactSections({ contacts }: { contacts: SupplierContact[] }) {
  const { t } = useTranslation();
  if (contacts.length === 0) {
    return <div className="mt-1 text-sm text-slate-400">{t("supplier.noLocationContacts")}</div>;
  }
  return (
    <div className="mt-1 space-y-3">
      {groupContacts(contacts).map((section) => (
        <div key={section.role ?? "__plain"}>
          <div className="text-xs font-medium uppercase tracking-wide text-slate-500">
            {section.role ? t("supplier.contactRole", { role: section.role }) : t("supplier.contactGeneral")}
          </div>
          <ul className="mt-1 space-y-2">
            {section.items.map((c, i) => (
              <li key={i} className="flex flex-wrap items-center gap-2 text-sm">
                {c.is_primary && (
                  <span className="badge bg-sky-50 text-sky-700">★ {t("supplier.primaryContact")}</span>
                )}
                <span className="badge bg-slate-100 text-slate-600">{c.type}</span>
                <span className="font-medium text-slate-800">{c.value}</span>
                {c.person_name && <span className="text-slate-700">{c.person_name}</span>}
                {c.department && <span className="text-slate-400">· {c.department}</span>}
                {c.is_verified && (
                  <span className="badge bg-emerald-50 text-emerald-700">✓ {t("supplier.verified")}</span>
                )}
              </li>
            ))}
          </ul>
        </div>
      ))}
    </div>
  );
}

/** Manager task #2: evaluate one supplier — contacts, price, MOQ, terms. */
export default function SupplierDetail() {
  const { id } = useParams();
  const { t, i18n } = useTranslation();
  const { user } = useAuth();
  const [locTab, setLocTab] = useState<string | null>(null); // selected location id
  // R9: manager-only inline card editor
  const [editing, setEditing] = useState(false);
  const isManager = user?.role === "manager";

  const { data, isPending, isError, isSuccess } = useQuery({
    queryKey: ["supplier", id],
    queryFn: () => fetchSupplier(id!),
    enabled: !!id,
  });

  if (isPending) {
    return (
      <div className="flex justify-center py-16">
        <Spinner />
      </div>
    );
  }

  if (isError || !isSuccess) {
    return (
      <div className="space-y-4">
        <Link to="/" className="text-sm text-slate-500 hover:underline">
          {t("supplier.back")}
        </Link>
        <div className="card p-12 text-center text-sm text-slate-500">{t("supplier.notFound")}</div>
      </div>
    );
  }

  const s = data;
  const price = formatPrice(s, i18n.language);
  const place = formatPlace(s);
  const certEntries =
    s.certificates && Object.keys(s.certificates).length > 0 ? Object.entries(s.certificates) : [];
  // R1: one supplier card, N location tabs; each tab has its own contacts
  const locations = s.locations ?? [];
  const activeLoc = locations.find((l) => l.id === locTab) ?? null;
  const hqContacts = s.contacts.filter((c) => !c.location_id);
  const locContacts = activeLoc ? s.contacts.filter((c) => c.location_id === activeLoc.id) : [];

  return (
    <div className="space-y-4">
      <Link to="/" className="text-sm text-slate-500 hover:underline">
        {t("supplier.back")}
      </Link>

      <div className="card p-5">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h1 className="text-xl font-bold">{s.name}</h1>
            {place && <div className="mt-1 text-sm text-slate-500">{place}</div>}
          </div>
          <div className="flex items-center gap-2">
            <CompletenessBadge value={s.data_completeness} title={t("supplier.completeness")} />
            {/* R9: the LLM is not always right — managers correct the card */}
            {isManager && (
              <button
                type="button"
                className="rounded-lg border border-slate-200 px-3 py-1.5 text-sm text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
                onClick={() => setEditing((v) => !v)}
              >
                {editing ? t("offers.cancel") : t("supplier.edit")}
              </button>
            )}
          </div>
        </div>
        {s.description && (
          // R12: LLM-originated description renders as sanitized markdown
          <MarkdownText text={s.description} className="mt-3 text-sm text-slate-700" />
        )}
      </div>

      {editing && isManager && <CardEditor s={s} />}

      <div className="grid gap-4 md:grid-cols-3">
        <div className="card space-y-4 p-5">
          <div>
            <div className="text-xs uppercase tracking-wide text-slate-400">
              {t("supplier.price")}
            </div>
            <div className="mt-1 text-lg font-semibold text-sky-700">{price ?? "—"}</div>
          </div>
          <div>
            <div className="text-xs uppercase tracking-wide text-slate-400">
              {t("supplier.moq")}
            </div>
            <div className="mt-1 text-sm text-slate-700">{s.moq_text ?? "—"}</div>
          </div>
          <div>
            <div className="text-xs uppercase tracking-wide text-slate-400">
              {t("supplier.website")}
            </div>
            {s.website ? (
              <a
                href={s.website.startsWith("http") ? s.website : `https://${s.website}`}
                target="_blank"
                rel="noreferrer"
                className="mt-1 block truncate text-sm text-sky-700 hover:underline"
              >
                {s.website}
              </a>
            ) : (
              <div className="mt-1 text-sm text-slate-400">—</div>
            )}
          </div>
          {s.source_url && (
            <div>
              <div className="text-xs uppercase tracking-wide text-slate-400">
                {t("supplier.source")}
              </div>
              <a
                href={s.source_url}
                target="_blank"
                rel="noreferrer"
                className="mt-1 block truncate text-sm text-sky-700 hover:underline"
              >
                {s.source_url}
              </a>
            </div>
          )}
        </div>

        <div className="card space-y-5 p-5 md:col-span-2">
          <div>
            <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-400">
              {t("supplier.contacts")}
            </h2>
            {s.contacts.length === 0 && locations.length === 0 ? (
              <div className="mt-2 text-sm text-slate-500">{t("supplier.noContacts")}</div>
            ) : (
              <div className="mt-2 space-y-4">
                {locations.length > 0 && (
                  <div>
                    <div className="text-xs font-medium uppercase tracking-wide text-slate-500">
                      {t("supplier.hqContacts")}
                    </div>
                    <ContactSections contacts={hqContacts} />
                  </div>
                )}

                {locations.length > 1 && (
                  <div className="flex flex-wrap gap-1 border-t border-slate-100 pt-3">
                    {locations.map((l) => (
                      <button
                        key={l.id}
                        onClick={() => setLocTab(l.id)}
                        className={
                          "badge cursor-pointer " +
                          (activeLoc?.id === l.id
                            ? "bg-sky-600 text-white"
                            : "bg-slate-100 text-slate-600 hover:bg-slate-200")
                        }
                      >
                        {l.is_primary ? "★ " : ""}
                        {l.city || l.region || t("supplier.locationTab", { kind: l.kind })}
                      </button>
                    ))}
                  </div>
                )}

                {activeLoc && (
                  <div className="rounded-lg border border-slate-100 bg-slate-50/50 p-3">
                    <div className="text-sm font-semibold text-slate-700">
                      {t("supplier.locationTitle", {
                        city: activeLoc.city || activeLoc.region || "—",
                      })}{" "}
                      <span className="text-xs font-normal text-slate-400">
                        {t("supplier.locationKind", { kind: activeLoc.kind })}
                      </span>
                    </div>
                    {activeLoc.address && (
                      <div className="mt-0.5 text-sm text-slate-500">{activeLoc.address}</div>
                    )}
                    <ContactSections contacts={locContacts} />
                  </div>
                )}
              </div>
            )}
          </div>

          {certEntries.length > 0 && (
            <div>
              <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-400">
                {t("supplier.certificates")}
              </h2>
              <ul className="mt-2 space-y-1 text-sm text-slate-700">
                {certEntries.map(([k, v]) => (
                  <li key={k}>
                    <span className="font-medium">{k}:</span> {asText(v)}
                  </li>
                ))}
              </ul>
            </div>
          )}

          <div>
            <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-400">
              {t("supplier.deliveryTerms")}
            </h2>
            <p className="mt-2 whitespace-pre-line text-sm text-slate-700">
              {s.delivery_terms ?? "—"}
            </p>
          </div>

          <div>
            <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-400">
              {t("offers.title")}
            </h2>
            <div className="mt-2">
              <OffersPanel supplierId={s.id} isManager={user?.role === "manager"} />
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

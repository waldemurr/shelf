import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  addSupplierContact,
  addSupplierLocation,
  apiErrorText,
  deleteSupplierContact,
  deleteSupplierLocation,
  fetchSupplierHistory,
  patchSupplier,
  patchSupplierContact,
  patchSupplierLocation,
  revertSupplier,
} from "../api";
import type { CardHistoryEntry, CardPatch } from "../api";
import type { SupplierDetail } from "../types";
import { CATEGORIES, REGIONS } from "../catalog";
import { Spinner } from "../components/Spinner";

type Props = { s: SupplierDetail };

const input =
  "input text-sm"; // project's .input class + tighter text

/** R9: manager-only supplier card editor — scalar fields, categories,
 * operating regions, contact/location table editors, history with revert. */
export default function CardEditor({ s }: Props) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [formError, setFormError] = useState<string | null>(null);
  const [conflict, setConflict] = useState<string | null>(null);

  const [name, setName] = useState(s.name);
  const [website, setWebsite] = useState(s.website ?? "");
  const [region, setRegion] = useState(s.region ?? "");
  const [city, setCity] = useState(s.city ?? "");
  const [description, setDescription] = useState(s.description ?? "");
  const [operatingRegions, setOperatingRegions] = useState(
    (s.operating_regions ?? []).join(", "),
  );
  const currentCats = new Set((s.categories ?? []).map((c) => c.name_en));
  const [cats, setCats] = useState<Set<string>>(currentCats);

  const save = useMutation({
    mutationFn: (merge: boolean) => {
      const body: CardPatch = {
        name,
        website: website || null,
        region: region || null,
        city: city || null,
        description: description || null,
        operating_regions: operatingRegions
          .split(",")
          .map((x) => x.trim())
          .filter(Boolean),
        category_ids: [...cats],
        merge,
      };
      return patchSupplier(s.id, body);
    },
    onSuccess: () => {
      setFormError(null);
      setConflict(null);
      qc.invalidateQueries({ queryKey: ["supplier", s.id] });
      qc.invalidateQueries({ queryKey: ["supplierHistory", s.id] });
    },
    onError: (e) => {
      const detail = (
        e as { response?: { data?: { detail?: { message?: string; conflicting_supplier_id?: string; conflict?: string } } } }
      )?.response?.data?.detail;
      if (detail && typeof detail === "object" && detail.conflicting_supplier_id) {
        setConflict(detail.conflicting_supplier_id);
        setFormError(t("supplier.editConflictWebsite"));
      } else if (detail && typeof detail === "object" && detail.conflict === "normalized_name") {
        setFormError(t("supplier.editConflictName"));
      } else {
        setFormError(apiErrorText(e, t("common.error")));
      }
    },
  });

  return (
    <div className="card space-y-4 p-5">
      <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-400">
        {t("supplier.editTitle")}
      </h2>

      {formError && (
        <div className="rounded-lg bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950" role="alert">
          {formError}
          {conflict && (
            <button
              type="button"
              className="ml-2 rounded border border-red-300 px-2 py-0.5 text-xs font-medium hover:bg-red-100"
              onClick={() => save.mutate(true)}
              disabled={save.isPending}
            >
              {t("supplier.mergeConfirm")}
            </button>
          )}
        </div>
      )}

      <div className="grid gap-3 md:grid-cols-2">
        <label className="block text-xs text-slate-500">
          {t("supplier.editName")}
          <input className={input} value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        <label className="block text-xs text-slate-500">
          {t("supplier.editWebsite")}
          <input className={input} value={website} onChange={(e) => setWebsite(e.target.value)} />
        </label>
        <label className="block text-xs text-slate-500">
          {t("supplier.editRegion")}
          <input
            className={input}
            value={region}
            onChange={(e) => setRegion(e.target.value)}
            list="editor-regions"
          />
          <datalist id="editor-regions">
            {REGIONS.map((r) => (
              <option key={r} value={r} />
            ))}
          </datalist>
        </label>
        <label className="block text-xs text-slate-500">
          {t("supplier.editCity")}
          <input className={input} value={city} onChange={(e) => setCity(e.target.value)} />
        </label>
        <label className="block text-xs text-slate-500 md:col-span-2">
          {t("supplier.editDescription")}
          <textarea
            className={`${input} min-h-20`}
            value={description}
            onChange={(e) => setDescription(e.target.value)}
          />
        </label>
        <label className="block text-xs text-slate-500">
          {t("supplier.editOperatingRegions")}
          <input
            className={input}
            value={operatingRegions}
            onChange={(e) => setOperatingRegions(e.target.value)}
            placeholder="Минская область, Гомельская область"
          />
        </label>
      </div>

      <div>
        <div className="text-xs uppercase tracking-wide text-slate-400">
          {t("supplier.editCategories")}
        </div>
        <div className="mt-2 flex flex-wrap gap-1.5">
          {CATEGORIES.map((c) => {
            const active = cats.has(c.value);
            return (
              <button
                key={c.value}
                type="button"
                onClick={() =>
                  setCats((prev) => {
                    const next = new Set(prev);
                    if (next.has(c.value)) next.delete(c.value);
                    else next.add(c.value);
                    return next;
                  })
                }
                className={`rounded-full border px-3 py-1 text-xs ${
                  active
                    ? "border-sky-300 bg-sky-50 text-sky-800 dark:border-sky-800 dark:bg-sky-950 dark:text-sky-300"
                    : "border-slate-200 text-slate-500 hover:border-slate-300"
                }`}
              >
                {c.ru}
              </button>
            );
          })}
        </div>
      </div>

      <div className="flex items-center gap-3">
        <button
          type="button"
          className="btn-primary"
          onClick={() => save.mutate(false)}
          disabled={save.isPending || !name.trim()}
        >
          {save.isPending ? <Spinner className="h-3.5 w-3.5 border-white/40 border-t-white" /> : t("offers.save")}
        </button>
        <span className="text-xs text-slate-400">{t("supplier.editAutoNote")}</span>
      </div>

      <ContactEditor s={s} />
      <LocationEditor s={s} />
      <HistorySection s={s} />
    </div>
  );
}

/** Contacts table editor: add row, delete, primary toggle, inline person/role. */
function ContactEditor({ s }: Props) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const refresh = () => qc.invalidateQueries({ queryKey: ["supplier", s.id] });
  const [type, setType] = useState("phone");
  const [value, setValue] = useState("");
  const [person, setPerson] = useState("");
  const [role, setRole] = useState("");
  const [err, setErr] = useState<string | null>(null);

  const add = useMutation({
    mutationFn: () =>
      addSupplierContact(s.id, {
        type,
        value,
        person_name: person || null,
        role: role || null,
        is_primary: s.contacts.length === 0,
      }),
    onSuccess: () => {
      setValue("");
      setPerson("");
      setRole("");
      setErr(null);
      refresh();
    },
    onError: (e) => setErr(apiErrorText(e, t("common.error"))),
  });

  const del = useMutation({
    mutationFn: (cid: string) => deleteSupplierContact(s.id, cid),
    onSuccess: refresh,
  });
  const makePrimary = useMutation({
    mutationFn: (cid: string) => patchSupplierContact(s.id, cid, { is_primary: true }),
    onSuccess: refresh,
  });

  return (
    <div>
      <div className="text-xs uppercase tracking-wide text-slate-400">{t("supplier.contacts")}</div>
      <table className="mt-2 w-full text-sm">
        <tbody>
          {s.contacts.map((c) => (
            <tr key={c.id ?? c.value} className="border-b border-slate-100 dark:border-slate-800">
              <td className="py-1 pr-2 text-slate-500">{c.type}</td>
              <td className="py-1 pr-2 font-medium">{c.value}</td>
              <td className="py-1 pr-2">{c.person_name}</td>
              <td className="py-1 pr-2 text-slate-500">{c.role}</td>
              <td className="py-1 pr-2">
                {c.is_primary ? (
                  <span className="text-sky-600">★</span>
                ) : (
                  <button
                    type="button"
                    className="text-xs text-slate-400 hover:text-sky-700"
                    onClick={() => c.id && makePrimary.mutate(c.id)}
                    title={t("supplier.primaryContact")}
                  >
                    ☆
                  </button>
                )}
              </td>
              <td className="py-1 text-right">
                <button
                  type="button"
                  aria-label={t("ask.delete")}
                  className="text-xs text-slate-400 hover:text-red-600"
                  onClick={() => c.id && del.mutate(c.id)}
                >
                  ✕
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <select className="input w-auto text-sm" value={type} onChange={(e) => setType(e.target.value)} aria-label={t("supplier.contactType")}>
          {["phone", "email", "telegram", "whatsapp"].map((x) => (
            <option key={x} value={x}>
              {x}
            </option>
          ))}
        </select>
        <input className="input w-44 text-sm" placeholder={t("supplier.contactValue")} value={value} onChange={(e) => setValue(e.target.value)} />
        <input className="input w-36 text-sm" placeholder={t("supplier.contactPerson")} value={person} onChange={(e) => setPerson(e.target.value)} />
        <input className="input w-36 text-sm" placeholder={t("supplier.contactRolePh")} value={role} onChange={(e) => setRole(e.target.value)} />
        <button
          type="button"
          className="btn-primary"
          onClick={() => add.mutate()}
          disabled={!value.trim() || add.isPending}
        >
          ＋
        </button>
      </div>
      {err && <div className="mt-1 text-xs text-red-600">{err}</div>}
    </div>
  );
}

/** Locations table editor: add row (kind/region/city/address), delete, primary. */
function LocationEditor({ s }: Props) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const refresh = () => qc.invalidateQueries({ queryKey: ["supplier", s.id] });
  const locations = s.locations ?? [];
  const [kind, setKind] = useState("branch");
  const [region, setRegion] = useState("");
  const [city, setCity] = useState("");
  const [address, setAddress] = useState("");
  const [err, setErr] = useState<string | null>(null);

  const add = useMutation({
    mutationFn: () =>
      addSupplierLocation(s.id, {
        kind,
        region: region || null,
        city: city || null,
        address: address || null,
        is_primary: locations.length === 0,
      }),
    onSuccess: () => {
      setRegion("");
      setCity("");
      setAddress("");
      setErr(null);
      refresh();
    },
    onError: (e) => setErr(apiErrorText(e, t("common.error"))),
  });
  const del = useMutation({
    mutationFn: (lid: string) => deleteSupplierLocation(s.id, lid),
    onSuccess: refresh,
  });
  const makePrimary = useMutation({
    mutationFn: (lid: string) => patchSupplierLocation(s.id, lid, { is_primary: true }),
    onSuccess: refresh,
  });

  return (
    <div>
      <div className="text-xs uppercase tracking-wide text-slate-400">
        {t("supplier.editLocations")}
      </div>
      <table className="mt-2 w-full text-sm">
        <tbody>
          {locations.map((l) => (
            <tr key={l.id} className="border-b border-slate-100 dark:border-slate-800">
              <td className="py-1 pr-2 text-slate-500">{l.kind}</td>
              <td className="py-1 pr-2">{l.region ?? "—"}</td>
              <td className="py-1 pr-2 font-medium">{l.city ?? "—"}</td>
              <td className="py-1 pr-2 text-slate-500">{l.address ?? "—"}</td>
              <td className="py-1 pr-2">
                {l.is_primary ? (
                  <span className="text-sky-600">★</span>
                ) : (
                  <button
                    type="button"
                    className="text-xs text-slate-400 hover:text-sky-700"
                    onClick={() => makePrimary.mutate(l.id)}
                    title={t("supplier.primaryContact")}
                  >
                    ☆
                  </button>
                )}
              </td>
              <td className="py-1 text-right">
                <button
                  type="button"
                  aria-label={t("ask.delete")}
                  className="text-xs text-slate-400 hover:text-red-600"
                  onClick={() => del.mutate(l.id)}
                >
                  ✕
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <select className="input w-auto text-sm" value={kind} onChange={(e) => setKind(e.target.value)} aria-label={t("supplier.editLocations")}>
          {["branch", "store", "warehouse", "hq"].map((k) => (
            <option key={k} value={k}>
              {k}
            </option>
          ))}
        </select>
        <input className="input w-40 text-sm" placeholder={t("supplier.editRegion")} value={region} onChange={(e) => setRegion(e.target.value)} />
        <input className="input w-36 text-sm" placeholder={t("supplier.editCity")} value={city} onChange={(e) => setCity(e.target.value)} />
        <input className="input w-56 text-sm" placeholder={t("supplier.editAddress")} value={address} onChange={(e) => setAddress(e.target.value)} />
        <button
          type="button"
          className="btn-primary"
          onClick={() => add.mutate()}
          disabled={add.isPending}
        >
          ＋
        </button>
      </div>
      {err && <div className="mt-1 text-xs text-red-600">{err}</div>}
    </div>
  );
}

/** History tab: newest first, one Revert button per entry (manager-only). */
export function HistorySection({ s }: Props) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const { data, isPending } = useQuery({
    queryKey: ["supplierHistory", s.id],
    queryFn: () => fetchSupplierHistory(s.id),
    enabled: open,
  });

  const revert = useMutation({
    mutationFn: (historyId: string) => revertSupplier(s.id, historyId),
    onSuccess: () => {
      setErr(null);
      qc.invalidateQueries({ queryKey: ["supplier", s.id] });
      qc.invalidateQueries({ queryKey: ["supplierHistory", s.id] });
    },
    onError: (e) => setErr(apiErrorText(e, t("common.error"))),
  });

  return (
    <div>
      <button
        type="button"
        className="text-xs text-slate-400 underline hover:text-slate-600"
        onClick={() => setOpen((v) => !v)}
      >
        {t("supplier.history")}
      </button>
      {open && (
        <div className="mt-2">
          {isPending && <Spinner className="h-3.5 w-3.5" />}
          {err && <div className="text-xs text-red-600">{err}</div>}
          <ul className="space-y-1">
            {(data ?? []).map((h: CardHistoryEntry) => (
              <li
                key={h.id}
                className="flex items-center justify-between gap-2 border-b border-slate-100 py-1 text-sm dark:border-slate-800"
              >
                <span>
                  <span className="badge bg-slate-100 text-slate-600">{h.action}</span>{" "}
                  {/* R13: provenance — deep-enrich rows come from the agent */}
                  {h.source && h.source !== "card_edit" && (
                    <span className="badge bg-indigo-50 text-indigo-700">{h.source}</span>
                  )}{" "}
                  <span className="text-slate-400">{h.changed_at?.slice(0, 16).replace("T", " ")}</span>{" "}
                  <span className="text-xs text-slate-400">
                    {t("offers.changedBy")} {h.changed_by?.slice(0, 8) ?? "—"}
                  </span>
                </span>
                <button
                  type="button"
                  className="rounded border border-slate-200 px-2 py-0.5 text-xs text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:hover:bg-slate-800"
                  onClick={() => revert.mutate(h.id)}
                  disabled={revert.isPending}
                >
                  {t("offers.revert")}
                </button>
              </li>
            ))}
            {data && data.length === 0 && (
              <li className="text-sm text-slate-400">{t("supplier.noHistory")}</li>
            )}
          </ul>
        </div>
      )}
    </div>
  );
}

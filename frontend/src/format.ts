import type { SupplierCard } from "./types";

/** "120 000 RUB / кг" — null when the price is unknown. */
export function formatPrice(s: SupplierCard, locale: string): string | null {
  if (s.price_value == null) return null;
  const parts = [s.price_value.toLocaleString(locale)];
  if (s.price_currency) parts.push(s.price_currency);
  if (s.price_unit) parts.push(`/ ${s.price_unit}`);
  return parts.join(" ");
}

/** Region + city, skipping blanks. */
export function formatPlace(s: Pick<SupplierCard, "region" | "city">): string {
  return [s.region, s.city].filter(Boolean).join(", ");
}

/** JSONB certificate values may be nested; render primitives verbatim. */
export function asText(v: unknown): string {
  return typeof v === "string" ? v : JSON.stringify(v);
}

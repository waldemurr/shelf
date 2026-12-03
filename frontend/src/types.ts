/** Shapes returned by the backend API (backend/app/api/routers/*). */

export type SupplierCard = {
  id: string;
  name: string;
  region: string | null;
  city: string | null;
  website: string | null;
  description: string | null;
  price_value: number | null;
  price_currency: string | null;
  price_unit: string | null;
  moq_text: string | null;
  data_completeness: number;
  source_url: string | null;
};

export type SupplierContact = {
  type: string; // phone | email | telegram | whatsapp
  value: string;
  is_verified: boolean;
};

export type SupplierDetail = SupplierCard & {
  contacts: SupplierContact[];
  certificates: Record<string, unknown> | null;
  delivery_terms: string | null;
};

export type Paged<T> = {
  total: number;
  page: number;
  items: T[];
};

export type Me = {
  id: string;
  email: string;
  locale: string;
};

export type DiscoverStatus = "pending" | "running" | "done" | "failed";

export type DiscoverRun = {
  run_id: string;
  status: DiscoverStatus;
  sources_found: number;
  suppliers_found: number;
};

/** Shapes returned by the backend API (backend/app/api/routers/*). */

export type CategoryRef = {
  name_en: string;
  name_ru: string;
};

export type SupplierLocation = {
  id: string;
  kind: "hq" | "branch" | "store" | "warehouse";
  country: string | null;
  region: string | null;
  city: string | null;
  address: string | null;
  phone: string | null;
  email: string | null;
  operating_regions: string[] | null;
  is_primary: boolean;
};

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
  categories?: CategoryRef[];
  locations_count?: number;
};

export type SupplierContact = {
  type: string; // phone | email | telegram | whatsapp
  value: string;
  person_name?: string | null;
  role?: string | null; // продажи | логистика | бухгалтерия | ...
  department?: string | null;
  is_primary?: boolean;
  location_id?: string | null; // null = supplier-level (HQ)
  source_url?: string | null;
  is_verified: boolean;
};

export type SupplierDetail = SupplierCard & {
  contacts: SupplierContact[];
  locations?: SupplierLocation[];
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
  sources_new: number;
  sources_existing: number;
  suppliers_found: number;
  query?: string;
  region?: string | null;
  stats?: DiscoverStats;
};

export type DiscoverStats = {
  rounds?: number;
  queries_tried?: string[];
  urls_fetched?: number;
  camoufox_fallbacks?: number;
  junk_prefiltered?: number;
  duration_ms?: number;
  seed_sites_proposed?: number;
  seed_sites_verified?: number;
  suppliers_partial?: number;
  suppliers_full?: number;
  second_hop_triggered?: number;
  second_hop_success?: number;
  rejection_reasons?: Record<string, number>;
  llm?: { calls: number; tokens_in: number; tokens_out: number };
};

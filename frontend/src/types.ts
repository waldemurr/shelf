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
  operating_regions?: string[] | null;
};

export type SupplierContact = {
  id?: string; // R9: present since the manager contact editor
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
  role?: string; // buyer | manager | admin
};

// R4: the user's own LLM credentials. The API never returns the key — last4 only.
export type LlmConfig = {
  id: string;
  provider: string;
  base_url: string;
  model: string;
  is_default?: boolean;
  monthly_token_budget?: number | null;
  key_last4?: string | null;
  created_at?: string | null;
  last_used_at?: string | null;
};

export type LlmConfigEnvelope = {
  config: LlmConfig | null;
  key_last4?: string | null;
  month_tokens_used: number;
};

export type LlmConfigInput = {
  provider?: string;
  base_url?: string;
  model?: string;
  api_key?: string; // empty = keep the stored key
  monthly_token_budget?: number | null;
};

export type PriceTier = {
  min?: number | null;
  max?: number | null;
  price: number;
  currency?: string | null;
  unit?: string | null;
};

export type Offer = {
  id: string;
  supplier_id: string;
  location_id: string | null;
  category_id: string | null;
  price_tiers: PriceTier[] | null;
  moq_min: number | null;
  moq_max: number | null;
  moq_unit: string | null;
  capacity_value: number | null;
  capacity_period: string | null;
  valid_from: string | null;
  valid_until: string | null;
  source: string;
  recorded_at: string | null;
  recorded_by: string | null;
  confidence: number | null;
  notes: string | null;
  freshness: "green" | "yellow" | "red";
  history: string;
  last_history_id?: string;
};

export type OfferHistoryEntry = {
  id: string;
  action: "create" | "update" | "revert";
  changed_by: string | null;
  changed_at: string | null;
  reverted_from: string | null;
  snapshot_before: Record<string, unknown> | null;
  snapshot_after: Record<string, unknown> | null;
};

export type OfferInput = {
  location_id?: string | null;
  category_id?: string | null;
  price_tiers?: PriceTier[] | null;
  moq_min?: number | null;
  moq_max?: number | null;
  moq_unit?: string | null;
  capacity_value?: number | null;
  capacity_period?: string | null;
  valid_from?: string | null;
  valid_until?: string | null;
  source?: string;
  confidence?: number | null;
  notes?: string | null;
};

export type DiscoverStatus = "pending" | "running" | "done" | "failed" | "cancelled";  // R18: cancelled via run cancel token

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
  // R11 diagnosis: per-round funnel + strict-pass confidence histogram
  diagnosis?: {
    rounds?: {
      round: number | string;
      serp_urls?: number;
      junk_prefiltered?: number;
      fetch_failed?: number;
      classifier_rejected?: number;
      llm_unparseable?: number;
      accepted_new?: number;
      accepted_existing?: number;
      relaxed_retry?: boolean;
      relaxed_accepted?: number;
      relaxed_still_rejected?: number;
    }[];
    classifier_rejected_confidence_histogram?: Record<string, number>;
  };
  classifier_relaxed_retry?: boolean;
  region_expanded_from_city?: { city: string; region: string } | null;
};

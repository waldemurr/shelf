import axios from "axios";
import type {
  DiscoverRun,
  LlmConfigEnvelope,
  LlmConfigInput,
  Me,
  Offer,
  OfferHistoryEntry,
  OfferInput,
  Paged,
  SupplierCard,
  SupplierDetail,
} from "./types";

export const TOKEN_KEY = "shelfsense.token";
export const RUNS_KEY = "shelfsense.runs";
export const LOCALE_KEY = "locale";

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string | null): void {
  if (token) localStorage.setItem(TOKEN_KEY, token);
  else localStorage.removeItem(TOKEN_KEY);
}

export const api = axios.create({ baseURL: "/api" });

api.interceptors.request.use((config) => {
  const token = getToken();
  if (token) config.headers.Authorization = `Bearer ${token}`;
  return config;
});

// A dropped/invalid token falls back to anonymous mode. /auth/login itself
// returns 401 on bad credentials and must keep them (the Auth page surfaces it).
api.interceptors.response.use(
  (res) => res,
  (error) => {
    if (
      error?.response?.status === 401 &&
      !String(error?.config?.url ?? "").startsWith("/auth/")
    ) {
      setToken(null);
    }
    return Promise.reject(error);
  },
);

/** Human-readable message from an axios error; falls back to a UI string. */
export function apiErrorText(e: unknown, fallback = "error"): string {
  const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === "string" && detail) return detail;
  return fallback;
}

// --- auth ---

/** OAuth2 password flow: the backend expects username/password form fields. */
export async function loginRequest(email: string, password: string): Promise<string> {
  const form = new URLSearchParams({ username: email, password });
  const { data } = await api.post<{ access_token: string }>("/auth/login", form, {
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
  });
  return data.access_token;
}

export async function registerRequest(
  email: string,
  password: string,
  locale: string,
): Promise<string | { verification_required: true; email: string }> {
  // R16: 201 = immediate access token (verification off); 202 = check email.
  const { data, status } = await api.post<
    | { access_token: string }
    | { verification_required: true; email: string }
  >("/auth/register", {
    email,
    password,
    locale,
  });
  if (status === 202 || "verification_required" in data) return data as { verification_required: true; email: string };
  return (data as { access_token: string }).access_token;
}

/** R16: consume the single-use token from the verification email link. */
export async function verifyEmailRequest(
  token: string,
): Promise<{ access_token: string; email: string; role: string }> {
  const { data } = await api.post("/auth/verify-email", { token });
  return data;
}

/** R16: re-send the verification email (rate-limited server-side, 3/hour). */
export async function resendVerificationRequest(email: string): Promise<void> {
  await api.post("/auth/resend-verification", { email });
}

export async function fetchMe(): Promise<Me> {
  const { data } = await api.get<Me>("/account/me");
  return data;
}

// --- account: BYO LLM key (R4) ---

export async function fetchLlmConfig(): Promise<LlmConfigEnvelope> {
  const { data } = await api.get<LlmConfigEnvelope>("/account/llm-config");
  return data;
}

export async function saveLlmConfig(input: LlmConfigInput): Promise<LlmConfigEnvelope> {
  const { data } = await api.put<LlmConfigEnvelope>("/account/llm-config", input);
  return data;
}

export async function deleteLlmConfig(): Promise<{ ok: boolean }> {
  const { data } = await api.delete<{ ok: boolean }>("/account/llm-config");
  return data;
}

// --- suppliers ---

export type SearchParams = {
  q?: string;
  category?: string;
  region?: string;
  page?: number;
  pageSize?: number;
};

export async function searchSuppliers(params: SearchParams): Promise<Paged<SupplierCard>> {
  const { data } = await api.get<Paged<SupplierCard>>("/suppliers", {
    params: {
      q: params.q || undefined,
      category: params.category || undefined,
      region: params.region || undefined,
      page: params.page,
      page_size: params.pageSize,
    },
  });
  return data;
}

export async function fetchSupplier(id: string): Promise<SupplierDetail> {
  const { data } = await api.get<SupplierDetail>(`/suppliers/${id}`);
  return data;
}

// --- discover ---

export async function startDiscover(query: string, region?: string): Promise<DiscoverRun> {
  const { data } = await api.post<{ run_id: string; status: DiscoverRun["status"] }>("/discover", {
    query,
    region: region || null,
  });
  return {
    run_id: data.run_id,
    status: data.status,
    sources_found: 0,
    sources_new: 0,
    sources_existing: 0,
    suppliers_found: 0,
  };
}

export async function fetchDiscoverRun(runId: string): Promise<DiscoverRun> {
  const { data } = await api.get<DiscoverRun>(`/discover/${runId}`);
  return data;
}

// --- agent ---

export type AgentAction =
  | "search"
  | "propose_discovery"
  | "start_discovery"
  | "get_discovery_status"
  | "enrich_supplier"
  | "answer";

/** R14: entity the answer mentions — a chip in the chat opens the side panel. */
export type ResultRef = {
  kind: "supplier" | "discovery_run" | "offer";
  id: string;
  label: string;
};

/** Unified agent contract — identical in native tool and json_fallback modes. */
export type AgentResponse = {
  action: AgentAction;
  filters: { q?: string; category?: string | null; region?: string | null };
  result: Record<string, unknown>;
  /** R14: entity chips (ids match `result`); click opens the side panel. */
  result_refs?: ResultRef[];
  rationale: string;
  tool_mode: "native" | "json_fallback";
  tools_unavailable_reason: string | null;
  /** R8: set when the exchange was persisted to a conversation. */
  session_id?: string;
  byo_warning?: string;
};

export async function askAgent(
  query: string,
  confirmDiscovery = false,
  sessionId?: string | null,
): Promise<AgentResponse> {
  const { data } = await api.post<AgentResponse>("/agent/ask", {
    query,
    confirm_discovery: confirmDiscovery,
    session_id: sessionId || null,
  });
  return data;
}

// --- agent history: folders + sessions (R8) ---

export type AgentFolder = {
  id: string;
  name: string;
  position: number;
  created_at: string | null;
};

export type AgentSession = {
  id: string;
  folder_id: string | null;
  title: string;
  position: number;
  created_at: string | null;
  last_message_at: string | null;
};

export type AgentMessage = {
  id: string;
  role: "user" | "assistant";
  content: Record<string, unknown>;
  action: AgentAction | null;
  result_ref: Record<string, unknown> | null;
  tool_mode: string | null;
  created_at: string | null;
};

export async function fetchFolders(): Promise<AgentFolder[]> {
  const { data } = await api.get<AgentFolder[]>("/agent/folders");
  return data;
}

export async function createFolder(name: string): Promise<AgentFolder> {
  const { data } = await api.post<AgentFolder>("/agent/folders", { name });
  return data;
}

export async function renameFolder(id: string, name: string): Promise<AgentFolder> {
  const { data } = await api.patch<AgentFolder>(`/agent/folders/${id}`, { name });
  return data;
}

export async function deleteFolder(id: string): Promise<void> {
  await api.delete(`/agent/folders/${id}`);
}

export async function reorderFolders(anchorId: string, orderedIds: string[]): Promise<void> {
  await api.post(`/agent/folders/${anchorId}/reorder`, { ordered_ids: orderedIds });
}

export async function fetchSessions(): Promise<AgentSession[]> {
  const { data } = await api.get<AgentSession[]>("/agent/sessions");
  return data;
}

export async function createSession(folderId: string | null, title = ""): Promise<AgentSession> {
  const { data } = await api.post<AgentSession>("/agent/sessions", {
    folder_id: folderId,
    title,
  });
  return data;
}

export async function renameSession(id: string, title: string): Promise<AgentSession> {
  const { data } = await api.patch<AgentSession>(`/agent/sessions/${id}`, { title });
  return data;
}

export async function deleteSession(id: string): Promise<void> {
  await api.delete(`/agent/sessions/${id}`);
}

export async function reorderSessions(anchorId: string, orderedIds: string[]): Promise<void> {
  await api.post(`/agent/sessions/${anchorId}/reorder`, { ordered_ids: orderedIds });
}

export async function moveSession(id: string, folderId: string | null): Promise<AgentSession> {
  const { data } = await api.post<AgentSession>(`/agent/sessions/${id}/move`, {
    folder_id: folderId,
  });
  return data;
}

export async function fetchMessages(sessionId: string): Promise<AgentMessage[]> {
  const { data } = await api.get<AgentMessage[]>(`/agent/sessions/${sessionId}/messages`);
  return data;
}

// --- offers (R3) ---

export async function fetchOffers(supplierId: string): Promise<Offer[]> {
  const { data } = await api.get<Paged<Offer>>(`/suppliers/${supplierId}/offers`);
  return data.items;
}

export async function createOffer(supplierId: string, body: OfferInput): Promise<Offer> {
  const { data } = await api.post<Offer>(`/suppliers/${supplierId}/offers`, body);
  return data;
}

export async function updateOffer(supplierId: string, offerId: string, body: OfferInput): Promise<Offer> {
  const { data } = await api.patch<Offer>(`/suppliers/${supplierId}/offers/${offerId}`, body);
  return data;
}

export async function revertOffer(supplierId: string, offerId: string): Promise<Offer> {
  const { data } = await api.post<Offer>(`/suppliers/${supplierId}/offers/${offerId}/revert`);
  return data;
}

export async function fetchOfferHistory(supplierId: string, offerId: string): Promise<OfferHistoryEntry[]> {
  const { data } = await api.get<Paged<OfferHistoryEntry>>(
    `/suppliers/${supplierId}/offers/${offerId}/history`,
  );
  return data.items;
}

// --- supplier card admin (R9) ---

export type CardPatch = {
  name?: string;
  description?: string | null;
  website?: string | null;
  region?: string | null;
  city?: string | null;
  operating_regions?: string[];
  category_ids?: string[];
  merge?: boolean;
};

export type CardHistoryEntry = {
  id: string;
  seq: number;
  supplier_id: string;
  action: "create" | "update" | "revert" | "merge";
  // R13 provenance: card_edit | deep_enrich | ...; manager | agent | system
  source?: string;
  initiator?: string;
  changed_by: string | null;
  changed_at: string | null;
  snapshot_before: Record<string, unknown> | null;
  snapshot_after: Record<string, unknown> | null;
};

export type ContactInput = {
  type: string;
  value: string;
  location_id?: string | null;
  person_name?: string | null;
  role?: string | null;
  department?: string | null;
  is_primary?: boolean;
  source_url?: string | null;
};

export type LocationInput = {
  kind: string;
  country?: string | null;
  region?: string | null;
  city?: string | null;
  address?: string | null;
  phone?: string | null;
  email?: string | null;
  operating_regions?: string[];
  is_primary?: boolean;
};

export async function patchSupplier(
  id: string,
  body: CardPatch,
): Promise<Record<string, unknown>> {
  const { data } = await api.patch(`/suppliers/${id}`, body);
  return data as Record<string, unknown>;
}

export async function revertSupplier(id: string, historyId: string): Promise<void> {
  await api.post(`/suppliers/${id}/revert`, { history_id: historyId });
}

export async function fetchSupplierHistory(id: string): Promise<CardHistoryEntry[]> {
  const { data } = await api.get<CardHistoryEntry[]>(`/suppliers/${id}/history`);
  return data;
}

export async function addSupplierContact(
  supplierId: string,
  body: ContactInput,
): Promise<void> {
  await api.post(`/suppliers/${supplierId}/contacts`, body);
}

export async function patchSupplierContact(
  supplierId: string,
  contactId: string,
  body: Partial<ContactInput>,
): Promise<void> {
  await api.patch(`/suppliers/${supplierId}/contacts/${contactId}`, body);
}

export async function deleteSupplierContact(supplierId: string, contactId: string): Promise<void> {
  await api.delete(`/suppliers/${supplierId}/contacts/${contactId}`);
}

export async function addSupplierLocation(supplierId: string, body: LocationInput): Promise<void> {
  await api.post(`/suppliers/${supplierId}/locations`, body);
}

export async function patchSupplierLocation(
  supplierId: string,
  locationId: string,
  body: Partial<LocationInput>,
): Promise<void> {
  await api.patch(`/suppliers/${supplierId}/locations/${locationId}`, body);
}

export async function deleteSupplierLocation(
  supplierId: string,
  locationId: string,
): Promise<void> {
  await api.delete(`/suppliers/${supplierId}/locations/${locationId}`);
}


// --- R15: admin panel ---

export type AdminUser = {
  id: string;
  email: string;
  role: string;
  email_verified: boolean;
  is_active: boolean;
  created_at: string | null;
  last_login_at: string | null;
};

export async function fetchAdminUsers(): Promise<AdminUser[]> {
  const { data } = await api.get<{ items: AdminUser[] }>("/admin/users");
  return data.items;
}

export async function patchAdminUser(
  id: string,
  patch: { role?: string; is_active?: boolean },
): Promise<AdminUser> {
  const { data } = await api.patch<AdminUser>(`/admin/users/${id}`, patch);
  return data;
}

export async function resetAdminUserPassword(id: string): Promise<void> {
  await api.post(`/admin/users/${id}/reset-password`, {});
}

export type AdminRun = {
  id: string;
  query: string;
  region: string | null;
  status: string;
  sources_new: number;
  suppliers_found: number;
  duration_ms?: number | null;
  phase?: string | null;
  last_heartbeat_at?: string | null;
  tokens: number;
  started_at: string | null;
  finished_at: string | null;
  /** stats.error (e.g. "stale_worker" from the R18 reaper) */
  error?: string | null;
};

export async function fetchAdminRuns(status?: string): Promise<AdminRun[]> {
  const { data } = await api.get<{ items: AdminRun[] }>("/admin/discovery-runs", {
    params: status ? { status } : undefined,
  });
  return data.items;
}

export async function rerunAdminRun(id: string): Promise<{ run_id: string }> {
  const { data } = await api.post(`/admin/discovery-runs/${id}/rerun`, {});
  return data;
}

export async function cancelAdminRun(id: string): Promise<void> {
  await api.post(`/admin/discovery-runs/${id}/cancel`, {});
}

export type AdminBackup = {
  filename: string;
  created_at: string;
  size_bytes: number;
  status: string;
};

export async function fetchAdminLastBackup(): Promise<AdminBackup | null> {
  const { data } = await api.get<{ backup: AdminBackup | null }>("/admin/backups/last");
  return data.backup;
}

export type AdminSetting = {
  key: string;
  current: unknown;
  stored: string | null;
};

export async function fetchAdminSettings(): Promise<AdminSetting[]> {
  const { data } = await api.get<{ settings: AdminSetting[] }>("/admin/settings");
  return data.settings;
}

export async function patchAdminSetting(key: string, value: string | number | boolean): Promise<void> {
  await api.patch("/admin/settings", { key, value });
}

export type AdminSettingHistoryEntry = {
  key: string;
  old_value: string | null;
  new_value: string | null;
  changed_by: string | null;
  changed_at: string | null;
};

export async function fetchAdminSettingsHistory(): Promise<AdminSettingHistoryEntry[]> {
  const { data } = await api.get<{ items: AdminSettingHistoryEntry[] }>("/admin/settings/history");
  return data.items;
}


// --- R17: discovery requests (buyer queue) ---

export type DiscoveryRequestItem = {
  id: string;
  query: string;
  region?: string | null;
  status: "pending" | "approved" | "rejected" | "started";
  review_note?: string | null;
  run_id?: string | null;
  created_at?: string | null;
  user_id?: string;
  user_email?: string | null;
  rationale?: string | null;
};

export async function createDiscoveryRequest(
  query: string,
  region?: string | null,
  rationale?: string,
): Promise<{ request_id: string }> {
  const { data } = await api.post("/discover/requests", {
    query,
    region: region || null,
    rationale: rationale || null,
  });
  return data;
}

export async function fetchMyDiscoveryRequests(): Promise<DiscoveryRequestItem[]> {
  const { data } = await api.get<{ items: DiscoveryRequestItem[] }>("/discover/requests/mine");
  return data.items;
}

export async function fetchAdminDiscoveryRequests(status?: string): Promise<DiscoveryRequestItem[]> {
  const { data } = await api.get<{ items: DiscoveryRequestItem[] }>("/admin/discovery-requests", {
    params: status ? { status } : undefined,
  });
  return data.items;
}

export async function approveDiscoveryRequest(id: string): Promise<{ run_id: string }> {
  const { data } = await api.post(`/admin/discovery-requests/${id}/approve`, {});
  return data;
}

export async function rejectDiscoveryRequest(id: string, reason: string): Promise<void> {
  await api.post(`/admin/discovery-requests/${id}/reject`, { reason });
}

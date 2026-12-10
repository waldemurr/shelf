import { useCallback, useEffect, useState } from "react";
import type { FormEvent } from "react";
import { useMutation } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import {
  apiErrorText,
  askAgent,
  createFolder,
  deleteFolder,
  deleteSession,
  fetchFolders,
  fetchMessages,
  fetchSessions,
  moveSession,
  renameFolder,
  renameSession,
  reorderSessions,
} from "../api";
import type { AgentFolder, AgentResponse, AgentSession, ResultRef } from "../api";
import { Spinner } from "../components/Spinner";
import MarkdownText from "../components/MarkdownText";
import EntityDrawer from "../components/EntityDrawer";

type Exchange = { q: string; a: string | null; error?: string; refs?: ResultRef[] };

/** Text shown to the user from the unified agent response (no raw tool JSON).
 * Shared by the live chat and the persisted-history renderer (R8). */
export function responseText(res: AgentResponse): string {
  if (res.action === "propose_discovery") {
    const r = res.result as {
      query?: string;
      region?: string | null;
      queued_for_approval?: boolean;
    };
    // R17: buyers' proposals are queued for a manager — no confirm loop
    if (r.queued_for_approval) {
      return `${res.rationale}\n\nЗапрос на поиск новых поставщиков${r.region ? ` (${r.region})` : ""} отправлен менеджеру на согласование. Статус можно посмотреть в «Кабинете».`;
    }
    return `${res.rationale}\n\nЗапустить поиск новых поставщиков${r.region ? ` (${r.region})` : ""}? Подтвердите, и я начну.`;
  }
  const result = res.result as { answer?: string; count?: number; suppliers?: unknown[] };
  if (res.action === "start_discovery") {
    const r = res.result as { run_id?: string; started?: boolean; retry_after_seconds?: number };
    if (!r.started && r.retry_after_seconds) {
      return `Поиск уже запускался недавно — повторите через ~${Math.ceil(r.retry_after_seconds / 60)} мин.`;
    }
    if (r.run_id) {
      return `Поиск запущен (run_id ${r.run_id}). Проверить статус можно на странице «Найти новых».`;
    }
  }
  if (res.action === "get_discovery_status") {
    const r = res.result as { status?: string; sources_new?: number; sources_existing?: number };
    return `Статус поиска: ${r.status ?? "?"}, новых источников: ${r.sources_new ?? 0}, уже в базе: ${r.sources_existing ?? 0}.`;
  }
  if (res.action === "search" && Array.isArray(result.suppliers)) {
    return result.count
      ? `Найдено поставщиков в базе: ${result.count}. ${res.rationale}`
      : `В базе меньше ${result.count || 0} подходящих поставщиков. ${res.rationale}`;
  }
  return result.answer || res.rationale || "—";
}

/** Manager task #4: ask in natural language, get a direct answer.
 * R8: conversations persist (folders + sessions in a left sidebar with DnD). */
export default function Ask() {
  const { t } = useTranslation();
  const [searchParams, setSearchParams] = useSearchParams();
  const [input, setInput] = useState("");
  const [history, setHistory] = useState<Exchange[]>([]);
  // Set when the agent proposed a discovery run: the next send confirms it.
  const [pendingProposal, setPendingProposal] = useState(false);
  // R8: null = fresh unsaved chat (the backend creates a session on first ask).
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [sessions, setSessions] = useState<AgentSession[]>([]);
  const [folders, setFolders] = useState<AgentFolder[]>([]);
  const [dragId, setDragId] = useState<string | null>(null);

  const refreshSidebar = useCallback(async () => {
    try {
      const [f, s] = await Promise.all([fetchFolders(), fetchSessions()]);
      setFolders(f);
      setSessions(s);
    } catch {
      /* sidebar is non-critical; the chat must keep working if it 500s */
    }
  }, []);

  useEffect(() => {
    refreshSidebar();
  }, [refreshSidebar]);

  /** Open a persisted session: messages become the chat history. */
  async function openSession(id: string) {
    if (mutation.isPending) return;
    try {
      const msgs = await fetchMessages(id);
      const hist: Exchange[] = [];
      let lastAction: string | null = null;
      for (const m of msgs) {
        if (m.role === "user") {
          hist.push({ q: String((m.content as { text?: string }).text ?? ""), a: null });
        } else {
          const contract = { ...(m.content as object), action: m.action } as AgentResponse;
          const x = hist[hist.length - 1];
          if (x && x.a === null) {
            x.a = responseText(contract);
            x.refs = contract.result_refs;
          }
          lastAction = m.action;
        }
      }
      setHistory(hist);
      setPendingProposal(lastAction === "propose_discovery");
      setActiveSessionId(id);
    } catch (e) {
      setHistory([]);
      setPendingProposal(false);
      setActiveSessionId(null);
      console.warn("openSession failed", apiErrorText(e));
    }
  }

  function startNewChat(folderId: string | null) {
    if (mutation.isPending) return;
    setActiveSessionId(null);
    setHistory([]);
    setPendingProposal(false);
    // remember the folder for the auto-created session is done on the server
    // side only via explicit create; a fresh chat lands in root by default.
    void folderId;
  }

  const mutation = useMutation({
    mutationFn: ({ q, confirm, sid }: { q: string; confirm: boolean; sid: string | null }) =>
      askAgent(q, confirm, sid),
    onSuccess: (res, vars) => {
      setPendingProposal(res.action === "propose_discovery");
      setHistory((h) =>
        h.map((x, i) =>
          i === h.length - 1 ? { ...x, a: responseText(res), refs: res.result_refs } : x,
        ),
      );
      if (!vars.sid && res.session_id) setActiveSessionId(res.session_id);
      refreshSidebar();
    },
    onError: (e) => {
      // Backend `detail` first (rate limits, validation), else a generic message.
      setHistory((h) =>
        h.map((x, i) =>
          i === h.length - 1 ? { ...x, error: apiErrorText(e, t("common.error")) } : x,
        ),
      );
    },
  });

  function submit(e: FormEvent) {
    e.preventDefault();
    const q = input.trim();
    if (!q || mutation.isPending) return;
    setHistory((h) => [...h, { q, a: null }]);
    setInput("");
    mutation.mutate({ q, confirm: pendingProposal, sid: activeSessionId });
  }

  /** Resend a failed question (retry button) — keep the pending-confirm flag. */
  function retry(x: Exchange) {
    if (mutation.isPending) return;
    setHistory((h) => h.map((it) => (it === x ? { ...it, error: undefined, a: null } : it)));
    mutation.mutate({ q: x.q, confirm: pendingProposal, sid: activeSessionId });
  }

  // ---- R8 sidebar actions ----

  async function handleRenameSession(id: string) {
    const current = sessions.find((s) => s.id === id);
    const title = window.prompt(t("ask.renamePrompt"), current?.title || "");
    if (title && title.trim()) {
      await renameSession(id, title.trim());
      refreshSidebar();
    }
  }

  async function handleDeleteSession(id: string) {
    if (!window.confirm(t("ask.deleteConfirm"))) return;
    await deleteSession(id);
    if (activeSessionId === id) startNewChat(null);
    refreshSidebar();
  }

  async function handleDropOnSession(target: AgentSession) {
    if (!dragId || dragId === target.id) return;
    const dragged = sessions.find((s) => s.id === dragId);
    // scope = sessions sharing the target's folder (null = root)
    const scope = sessions.filter((s) => s.folder_id === target.folder_id);
    const ordered = scope.map((s) => s.id);
    const from = ordered.indexOf(dragId);
    if (from >= 0) ordered.splice(from, 1);
    if (dragged && dragged.folder_id !== target.folder_id) {
      await moveSession(dragId, target.folder_id);
    }
    ordered.splice(ordered.indexOf(target.id), 0, dragId);
    await reorderSessions(target.id, ordered);
    setDragId(null);
    refreshSidebar();
  }

  async function handleDropOnFolder(folderId: string | null) {
    if (!dragId) return;
    const dragged = sessions.find((s) => s.id === dragId);
    if (dragged && dragged.folder_id !== folderId) {
      await moveSession(dragId, folderId);
    }
    setDragId(null);
    refreshSidebar();
  }

  async function handleAddFolder() {
    const name = window.prompt(t("ask.folderPrompt"), "");
    if (name && name.trim()) {
      await createFolder(name.trim());
      refreshSidebar();
    }
  }

  async function handleRenameFolder(f: AgentFolder) {
    const name = window.prompt(t("ask.renamePrompt"), f.name);
    if (name && name.trim()) {
      await renameFolder(f.id, name.trim());
      refreshSidebar();
    }
  }

  async function handleDeleteFolder(f: AgentFolder) {
    if (!window.confirm(t("ask.folderDeleteConfirm"))) return;
    // sessions are reparented to root on the server (documented behavior)
    await deleteFolder(f.id);
    refreshSidebar();
  }

  const rootSessions = sessions.filter((s) => s.folder_id === null);

  // ---- R14 side panel: ?panel=<kind>:<id>, shareable, survives reload ----
  const panel = searchParams.get("panel");
  function openPanel(ref: ResultRef) {
    const kind = ref.kind === "discovery_run" ? "discover" : ref.kind;
    const next = new URLSearchParams(searchParams);
    next.set("panel", `${kind}:${ref.id}`);
    setSearchParams(next);
  }
  function closePanel() {
    const next = new URLSearchParams(searchParams);
    next.delete("panel");
    setSearchParams(next, { replace: true });
  }

  const SessionRow = (s: AgentSession) => (
    <div
      key={s.id}
      draggable
      onDragStart={() => setDragId(s.id)}
      onDragEnd={() => setDragId(null)}
      onDragOver={(e) => e.preventDefault()}
      onDrop={() => handleDropOnSession(s)}
      className={`group flex items-center gap-1 rounded-lg px-2 py-1.5 text-sm cursor-grab ${
        s.id === activeSessionId
          ? "bg-sky-100 text-sky-900 dark:bg-sky-900/40 dark:text-sky-100"
          : "hover:bg-slate-100 dark:hover:bg-slate-800"
      }`}
    >
      <button
        type="button"
        className="flex-1 truncate text-left"
        onClick={() => openSession(s.id)}
        title={s.title}
      >
        {s.title || t("ask.untitled")}
      </button>
      <button
        type="button"
        aria-label={t("ask.rename")}
        className="hidden shrink-0 text-xs text-slate-400 hover:text-slate-700 group-hover:block"
        onClick={() => handleRenameSession(s.id)}
      >
        ✎
      </button>
      <button
        type="button"
        aria-label={t("ask.delete")}
        className="hidden shrink-0 text-xs text-slate-400 hover:text-red-600 group-hover:block"
        onClick={() => handleDeleteSession(s.id)}
      >
        ✕
      </button>
    </div>
  );

  return (
    <div className="flex gap-4">
      {/* ---- R8 sidebar: folders + sessions ---- */}
      <aside className="hidden w-60 shrink-0 flex-col gap-2 md:flex" aria-label={t("ask.sidebar")}>
        <button
          type="button"
          onClick={() => startNewChat(null)}
          className="btn-primary w-full"
          disabled={mutation.isPending}
        >
          {t("ask.newChat")}
        </button>
        <div className="card max-h-[65vh] space-y-1 overflow-y-auto p-2">
          {folders.map((f) => (
            <div
              key={f.id}
              onDragOver={(e) => e.preventDefault()}
              onDrop={() => handleDropOnFolder(f.id)}
              className="rounded-lg"
            >
              <div className="group flex items-center gap-1 px-2 py-1 text-xs font-semibold uppercase tracking-wide text-slate-500">
                <span className="flex-1 truncate">📁 {f.name}</span>
                <button
                  type="button"
                  aria-label={t("ask.rename")}
                  className="hidden text-slate-400 hover:text-slate-700 group-hover:block"
                  onClick={() => handleRenameFolder(f)}
                >
                  ✎
                </button>
                <button
                  type="button"
                  aria-label={t("ask.delete")}
                  className="hidden text-slate-400 hover:text-red-600 group-hover:block"
                  onClick={() => handleDeleteFolder(f)}
                >
                  ✕
                </button>
              </div>
              <div className="space-y-0.5">
                {sessions
                  .filter((s) => s.folder_id === f.id)
                  .map((s) => SessionRow(s))}
              </div>
            </div>
          ))}
          <div
            onDragOver={(e) => e.preventDefault()}
            onDrop={() => handleDropOnFolder(null)}
            className="space-y-0.5"
          >
            {folders.length > 0 && (
              <div className="px-2 py-1 text-xs font-semibold uppercase tracking-wide text-slate-400">
                {t("ask.rootSessions")}
              </div>
            )}
            {rootSessions.map((s) => SessionRow(s))}
            {sessions.length === 0 && (
              <div className="px-2 py-3 text-center text-xs text-slate-400">
                {t("ask.noSessions")}
              </div>
            )}
          </div>
        </div>
        <button
          type="button"
          onClick={handleAddFolder}
          className="text-xs text-slate-400 underline hover:text-slate-600"
        >
          {t("ask.addFolder")}
        </button>
      </aside>

      {/* ---- chat ---- */}
      <div className="mx-auto w-full max-w-2xl space-y-4">
        <div>
          <h1 className="text-xl font-bold">{t("ask.title")}</h1>
          <p className="mt-1 text-sm text-slate-500">{t("ask.subtitle")}</p>
        </div>

        <div className="space-y-3">
          {history.length === 0 && (
            <div className="card p-8 text-center text-sm text-slate-400">{t("ask.empty")}</div>
          )}
          {history.map((x, i) => (
            <div key={i} className="space-y-2">
              <div className="flex justify-end">
                <div className="max-w-[85%] rounded-2xl rounded-br-md bg-sky-600 px-4 py-2 text-sm text-white dark:text-slate-950">
                  {x.q}
                </div>
              </div>
              <div className="flex justify-start">
                <div className="card max-w-[85%] px-4 py-2 text-sm text-slate-700">
                  {x.error ? (
                    <span className="flex flex-wrap items-center gap-2 text-red-600">
                      {x.error}
                      {/* never leave the user with an error and no way forward */}
                      <button
                        type="button"
                        onClick={() => retry(x)}
                        className="rounded border border-red-300 px-2 py-0.5 text-xs font-medium text-red-700 hover:bg-red-50 dark:border-red-800 dark:text-red-400 dark:hover:bg-red-950"
                      >
                        {t("common.retry")}
                      </button>
                    </span>
                  ) : x.a === null ? (
                    <span className="inline-flex items-center gap-2 text-slate-400">
                      <Spinner className="h-3 w-3" /> {t("ask.thinking")}
                    </span>
                  ) : (
                    // R12: agent rationale/messages are LLM free text — markdown
                    <MarkdownText text={x.a} className="text-slate-700" />
                  )}
                  {/* R14: entity chips -> side panel */}
                  {!x.error && x.refs && x.refs.length > 0 && (
                    <div className="mt-2 flex flex-wrap gap-1.5 border-t border-slate-100 pt-2 dark:border-slate-800">
                      {x.refs.slice(0, 8).map((ref) => (
                        <button
                          key={`${ref.kind}:${ref.id}`}
                          type="button"
                          onClick={() => openPanel(ref)}
                          className="badge max-w-full cursor-pointer bg-sky-50 text-sky-700 hover:bg-sky-100 dark:bg-sky-900/40 dark:text-sky-300"
                          title={t("panel.openChip")}
                        >
                          {ref.kind === "discovery_run" ? "🔎" : "🏭"}
                          <span className="truncate">{ref.label || ref.id.slice(0, 8)}</span>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            </div>
          ))}
        </div>

        <EntityDrawer panel={panel} onClose={closePanel} />

        <form onSubmit={submit} className="card flex gap-2 p-3">
          <input
            className="input"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder={t("ask.placeholder")}
            aria-label={t("ask.title")}
          />
          <button type="submit" className="btn-primary shrink-0" disabled={!input.trim() || mutation.isPending}>
            {mutation.isPending ? <Spinner className="h-3.5 w-3.5 border-white/40 border-t-white" /> : t("ask.send")}
          </button>
        </form>
      </div>
    </div>
  );
}

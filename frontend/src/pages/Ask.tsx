import { useState } from "react";
import type { FormEvent } from "react";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { apiErrorText, askAgent } from "../api";
import type { AgentResponse } from "../api";
import { Spinner } from "../components/Spinner";

type Exchange = { q: string; a: string | null; error?: string };

/** Text shown to the user from the unified agent response (no raw tool JSON). */
function responseText(res: AgentResponse): string {
  if (res.action === "propose_discovery") {
    const r = res.result as { query?: string; region?: string | null };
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

/** Manager task #4: ask in natural language, get a direct answer. */
export default function Ask() {
  const { t } = useTranslation();
  const [input, setInput] = useState("");
  const [history, setHistory] = useState<Exchange[]>([]);
  // Set when the agent proposed a discovery run: the next send confirms it.
  const [pendingProposal, setPendingProposal] = useState(false);

  const mutation = useMutation({
    mutationFn: ({ q, confirm }: { q: string; confirm: boolean }) => askAgent(q, confirm),
    onSuccess: (res) => {
      setPendingProposal(res.action === "propose_discovery");
      setHistory((h) =>
        h.map((x, i) => (i === h.length - 1 ? { ...x, a: responseText(res) } : x)),
      );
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
    mutation.mutate({ q, confirm: pendingProposal });
  }

  /** Resend a failed question (retry button) — keep the pending-confirm flag. */
  function retry(x: Exchange) {
    if (mutation.isPending) return;
    setHistory((h) => h.map((it) => (it === x ? { ...it, error: undefined, a: null } : it)));
    mutation.mutate({ q: x.q, confirm: pendingProposal });
  }

  return (
    <div className="mx-auto max-w-2xl space-y-4">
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
                  <span className="whitespace-pre-line">{x.a}</span>
                )}
              </div>
            </div>
          </div>
        ))}
      </div>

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
  );
}

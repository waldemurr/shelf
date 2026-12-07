import { useState } from "react";
import type { FormEvent } from "react";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { apiErrorText, askAgent } from "../api";
import { Spinner } from "../components/Spinner";

type Exchange = { q: string; a: string | null; error?: string };

/** Manager task #4: ask in natural language, get a direct answer. */
export default function Ask() {
  const { t } = useTranslation();
  const [input, setInput] = useState("");
  const [history, setHistory] = useState<Exchange[]>([]);

  const mutation = useMutation({
    mutationFn: (q: string) => askAgent(q),
    onSuccess: (answer) => {
      setHistory((h) => h.map((x, i) => (i === h.length - 1 ? { ...x, a: answer } : x)));
    },
    onError: (e) => {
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
    mutation.mutate(q);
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
                  <span className="text-red-600">{x.error}</span>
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

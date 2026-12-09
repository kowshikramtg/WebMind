import { useEffect, useRef, useState, type FormEvent } from "react";
import { WebMindError } from "./client.js";
import { useWebMind } from "./context.js";
import { relativeTime } from "./core/history.js";
import { safeHttpUrl } from "./core/richtext.js";
import { Icon } from "./ui.js";
import type { SearchResult } from "./types.js";

/** The signed-in user's saved conversations: open, delete. Loads when first shown. */
export function HistoryPanel({ onOpen }: { onOpen: () => void }) {
  const { history, refreshHistory, openConversation, deleteConversation, conversationId } = useWebMind();
  useEffect(() => {
    if (history.items === null && !history.loading && history.available) void refreshHistory();
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  const [confirming, setConfirming] = useState<string | null>(null);
  const items = history.items;
  return (
    <div className="wm-panel-body wm-history" aria-busy={history.loading}>
      <h2 className="wm-panel-title">Your conversations</h2>
      {history.error && (
        <div className="wm-note" role="alert">
          {history.error}{" "}
          <button type="button" className="wm-retry" onClick={() => void refreshHistory()}>
            Try again
          </button>
        </div>
      )}
      {!history.available && <p className="wm-hint">Sign in to keep your conversations.</p>}
      {history.available && items === null && !history.error && <p className="wm-hint">Loading…</p>}
      {items !== null && items.length === 0 && (
        <p className="wm-hint">No saved conversations yet. Ask a question and it will appear here.</p>
      )}
      {items !== null && items.length > 0 && (
        <ul className="wm-list" aria-label="Saved conversations">
          {items.map((c) => (
            <li key={c.id} className={"wm-list-item" + (c.id === conversationId ? " wm-current" : "")}>
              <button
                type="button"
                className="wm-list-main"
                aria-current={c.id === conversationId ? "true" : undefined}
                onClick={() => {
                  void openConversation(c.id);
                  onOpen();
                }}
              >
                <span className="wm-list-title">{c.title || "Conversation"}</span>
                <span className="wm-list-meta">
                  {relativeTime(c.updated_at)}
                  {c.messages ? ` · ${Math.ceil(c.messages / 2)} ${c.messages <= 2 ? "question" : "questions"}` : ""}
                </span>
              </button>
              {confirming === c.id ? (
                <span className="wm-confirm" role="group" aria-label="Delete this conversation?">
                  <button type="button" className="wm-btn-sm wm-danger" onClick={() => { setConfirming(null); void deleteConversation(c.id); }}>
                    Delete
                  </button>
                  <button type="button" className="wm-btn-sm" onClick={() => setConfirming(null)}>
                    Keep
                  </button>
                </span>
              ) : (
                <button type="button" className="wm-icon-btn" aria-label={`Delete conversation: ${c.title || "Conversation"}`} onClick={() => setConfirming(c.id)}>
                  <Icon name="trash" size={15} />
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

const clip = (s: string, n: number) => (s.length > n ? s.slice(0, n).replace(/\s+\S*$/, "") + "…" : s);

type SearchState =
  | { s: "idle" }
  | { s: "loading"; q: string }
  | { s: "done"; q: string; results: SearchResult[] }
  | { s: "error"; q: string; message: string };

/** Search over what the caller may read, with the passage and a link to the source for each hit. */
export function SearchPanel({ onAsk, autoFocus }: { onAsk?: (question: string) => void; autoFocus?: boolean }) {
  const { client } = useWebMind();
  const [q, setQ] = useState("");
  const [state, setState] = useState<SearchState>({ s: "idle" });
  const ctl = useRef<AbortController | null>(null);
  useEffect(() => () => ctl.current?.abort(), []);

  const run = async (query: string) => {
    ctl.current?.abort();
    const mine = new AbortController();
    ctl.current = mine;
    setState({ s: "loading", q: query });
    try {
      const results = await client.search(query, 8, mine.signal);
      if (!mine.signal.aborted) setState({ s: "done", q: query, results });
    } catch (err) {
      if (mine.signal.aborted) return; // a newer search replaced this one
      const denied = err instanceof WebMindError && err.status === 403;
      setState({
        s: "error",
        q: query,
        message: denied ? "You do not have access to search this content." : "Search is unavailable right now.",
      });
    }
  };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const query = q.trim();
    if (query) void run(query);
  };

  return (
    <div className="wm-panel-body wm-search" aria-busy={state.s === "loading"}>
      <form role="search" className="wm-search-form" onSubmit={submit}>
        <input
          type="search"
          className="wm-search-input"
          aria-label="Search"
          placeholder="Search the content you can access"
          value={q}
          maxLength={500}
          autoFocus={autoFocus}
          onChange={(e) => setQ(e.target.value)}
        />
        <button type="submit" className="wm-send" aria-label="Run search" disabled={!q.trim() || state.s === "loading"}>
          <Icon name="search" size={16} />
        </button>
      </form>
      <div aria-live="polite">
        {state.s === "idle" && <p className="wm-hint">Find the pages and passages behind an answer. Results only include content you are allowed to see.</p>}
        {state.s === "loading" && <p className="wm-hint">Searching…</p>}
        {state.s === "error" && (
          <div className="wm-note" role="alert">
            {state.message}{" "}
            <button type="button" className="wm-retry" onClick={() => void run(state.q)}>
              Try again
            </button>
          </div>
        )}
        {state.s === "done" && state.results.length === 0 && (
          <p className="wm-hint">No results for “{state.q}”. Try different words, or ask the assistant.</p>
        )}
        {state.s === "done" && state.results.length > 0 && (
          <>
            <p className="wm-hint">{state.results.length === 1 ? "1 result" : `${state.results.length} results`} for “{state.q}”</p>
            <ul className="wm-list wm-results" aria-label="Search results">
              {state.results.map((r) => {
                const href = safeHttpUrl(r.anchor_url || r.url);
                const when = (r.freshness?.last_synced_at || "").slice(0, 10);
                const title = r.title || href || "Source";
                return (
                  <li key={r.chunk_id} className="wm-result">
                    <div className="wm-result-title">{title}</div>
                    {r.heading && r.heading !== r.title && <div className="wm-source-section">{r.heading}</div>}
                    <blockquote className="wm-quote">{clip(r.text, 320)}</blockquote>
                    <div className="wm-source-meta">
                      {when && <span>Indexed {when}</span>}
                      {href && (
                        <a href={href} target="_blank" rel="noopener noreferrer">
                          Open source ↗
                        </a>
                      )}
                      {onAsk && (
                        <button type="button" className="wm-retry" onClick={() => onAsk(`Tell me about ${r.heading && r.heading !== r.title ? `${r.heading} in ` : ""}${title}`)}>
                          Ask about this
                        </button>
                      )}
                    </div>
                  </li>
                );
              })}
            </ul>
          </>
        )}
      </div>
    </div>
  );
}

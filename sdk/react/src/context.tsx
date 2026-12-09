import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { WebMindClient, WebMindError } from "./client.js";
import { restoreTurns } from "./core/history.js";
import { consumeTurn, INTERRUPTED_MESSAGE } from "./core/stream.js";
import type { ChatResponse, ConversationSummary, TokenProvider } from "./types.js";

export interface WebMindProviderProps {
  /** WebMind server URL, or a same-origin path your backend proxies to it. */
  endpoint: string;
  /** Returns a short-lived user token from your backend (omit for anonymous/public use). */
  getAccessToken?: TokenProvider;
  /** Use server-sent events for token-by-token answers (default true). */
  streaming?: boolean;
  /** Pre-populated conversation (demos, tests, server rendering). */
  initialTurns?: ChatTurn[];
  /** Pre-populated history list (demos, tests, server rendering). */
  initialHistory?: ConversationSummary[];
  children?: ReactNode;
}

export interface ChatTurn {
  id: string;
  question: string;
  response?: ChatResponse;
  partial?: string;
  error?: string;
  pending: boolean;
  /** The person pressed Stop: `partial` is what had been written, nothing failed. */
  stopped?: boolean;
  /** The connection broke mid-answer (or the saved answer was cut short): the text is incomplete and uncited. */
  interrupted?: boolean;
  /** Restored from history, but a source the user can no longer read was used, so the answer is not shown. */
  withheld?: boolean;
}

export interface HistoryState {
  /** null until first loaded. */
  items: ConversationSummary[] | null;
  loading: boolean;
  error: string | null;
  /** false for anonymous visitors (the server keeps no history for them). */
  available: boolean;
}

interface WebMindContextValue {
  client: WebMindClient;
  turns: ChatTurn[];
  pending: boolean;
  conversationId: string | null;
  ask: (question: string) => Promise<ChatResponse | undefined>;
  /** Cancel the answer being generated. Text already shown stays; the turn is marked stopped. */
  stop: () => void;
  reset: () => void;
  history: HistoryState;
  refreshHistory: () => Promise<void>;
  openConversation: (id: string) => Promise<void>;
  deleteConversation: (id: string) => Promise<void>;
}

const Ctx = createContext<WebMindContextValue | null>(null);

let counter = 0;
const nextId = () => `t${Date.now().toString(36)}${(counter++).toString(36)}`;
const message = (err: unknown) => (err instanceof Error && err.message ? err.message : "Something went wrong.");

export function WebMindProvider({ endpoint, getAccessToken, streaming = true, initialTurns, initialHistory, children }: WebMindProviderProps) {
  const client = useMemo(() => new WebMindClient({ endpoint, getAccessToken }), [endpoint, getAccessToken]);
  const [turns, setTurns] = useState<ChatTurn[]>(initialTurns ?? []);
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [history, setHistory] = useState<HistoryState>({
    items: initialHistory ?? null,
    loading: false,
    error: null,
    available: true,
  });
  const conversation = useRef<string | null>(null);
  const inflight = useRef<AbortController | null>(null);
  const epoch = useRef(0); // bumped when the visible conversation changes, so a late stream cannot write into another one
  const historyLoaded = useRef(initialHistory !== undefined);

  const setConversation = (id: string | null) => {
    conversation.current = id;
    setConversationId(id);
  };
  const update = (id: string, patch: Partial<ChatTurn>) =>
    setTurns((ts) => ts.map((t) => (t.id === id ? { ...t, ...patch } : t)));

  const refreshHistory = useCallback(async () => {
    setHistory((h) => ({ ...h, loading: true, error: null }));
    try {
      const items = await client.conversations();
      historyLoaded.current = true;
      setHistory({ items, loading: false, error: null, available: true });
    } catch (err) {
      const anonymous = err instanceof WebMindError && err.status === 403;
      setHistory((h) => ({
        items: anonymous ? null : h.items,
        loading: false,
        available: !anonymous,
        error: anonymous ? null : "Your conversations could not be loaded.",
      }));
    }
  }, [client]);

  const abort = () => {
    inflight.current?.abort();
    inflight.current = null;
  };
  useEffect(() => abort, []); // leaving the page or unmounting cancels the request

  const ask = useCallback(
    async (question: string) => {
      if (inflight.current) return undefined; // one answer at a time
      const id = nextId();
      const mine = epoch.current;
      const ctl = new AbortController();
      inflight.current = ctl;
      const live = () => epoch.current === mine;
      setTurns((ts) => [...ts, { id, question, pending: true }]);
      try {
        if (streaming) {
          const outcome = await consumeTurn<ChatResponse>(
            client.stream(question, conversation.current, ctl.signal),
            {
              onPartial: (partial) => live() && update(id, { partial }),
              onConversation: (cid) => live() && setConversation(cid),
            },
            ctl.signal,
          );
          if (!live()) return undefined;
          if (outcome.kind === "done") {
            setConversation(outcome.conversationId);
            update(id, { response: outcome.response, pending: false, partial: undefined });
            if (historyLoaded.current) void refreshHistory();
            return outcome.response;
          }
          if (outcome.kind === "stopped") {
            update(id, { pending: false, stopped: true, partial: outcome.partial || undefined });
            if (historyLoaded.current) void refreshHistory();
            return undefined;
          }
          update(id, {
            pending: false,
            error: outcome.message,
            interrupted: outcome.interrupted,
            partial: outcome.partial || undefined,
          });
          return undefined;
        }
        const response = await client.chat(question, conversation.current, ctl.signal);
        if (!live()) return undefined;
        setConversation(response.conversation_id);
        update(id, { response, pending: false });
        if (historyLoaded.current) void refreshHistory();
        return response;
      } catch (err) {
        if (!live()) return undefined;
        if (ctl.signal.aborted) update(id, { pending: false, stopped: true });
        else update(id, { error: message(err), pending: false });
        return undefined;
      } finally {
        if (inflight.current === ctl) inflight.current = null;
      }
    },
    [client, streaming, refreshHistory],
  );

  const stop = useCallback(() => abort(), []);

  const reset = useCallback(() => {
    abort();
    epoch.current++;
    setConversation(null);
    setTurns([]);
  }, []);

  const openConversation = useCallback(
    async (cid: string) => {
      abort();
      const mine = ++epoch.current;
      try {
        const conv = await client.conversation(cid);
        if (epoch.current !== mine) return;
        setTurns(
          restoreTurns(conv).map((r) => ({
            id: r.id,
            question: r.question,
            pending: false,
            withheld: r.withheld,
            interrupted: r.interrupted,
            response:
              r.answer === null
                ? undefined
                : {
                    answer: r.answer,
                    intent: r.intent,
                    conversation_id: r.conversationId,
                    citations: r.citations,
                    navigation: r.navigation,
                    tools: [],
                    grounded: r.citations.length > 0,
                    llm_used: false,
                    warnings: [],
                  },
          })),
        );
        setConversation(conv.id);
      } catch (err) {
        if (epoch.current !== mine) return;
        const gone = err instanceof WebMindError && err.status === 404;
        setHistory((h) => ({
          ...h,
          error: gone ? "That conversation no longer exists." : "The conversation could not be opened.",
        }));
        if (gone) void refreshHistory();
      }
    },
    [client, refreshHistory],
  );

  const deleteConversation = useCallback(
    async (cid: string) => {
      try {
        await client.deleteConversation(cid);
      } catch (err) {
        if (!(err instanceof WebMindError && err.status === 404)) {
          setHistory((h) => ({ ...h, error: "The conversation could not be deleted." }));
          return;
        }
      }
      setHistory((h) => ({ ...h, error: null, items: (h.items ?? []).filter((c) => c.id !== cid) }));
      if (conversation.current === cid) reset();
    },
    [client, reset],
  );

  const value = useMemo(
    () => ({
      client,
      turns,
      pending: turns.some((t) => t.pending),
      conversationId,
      ask,
      stop,
      reset,
      history,
      refreshHistory,
      openConversation,
      deleteConversation,
    }),
    [client, turns, conversationId, ask, stop, reset, history, refreshHistory, openConversation, deleteConversation],
  );
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

/** Access the WebMind client and conversation state (build your own UI with this). */
export function useWebMind(): WebMindContextValue {
  const v = useContext(Ctx);
  if (!v) throw new Error("useWebMind must be used inside <WebMindProvider>");
  return v;
}

export { INTERRUPTED_MESSAGE };

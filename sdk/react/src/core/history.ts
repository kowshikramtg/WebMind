/** Pure helpers for conversation history (shared by React and the widget; no imports). */

export interface StoredCitation {
  index: number;
  resource_id: string;
  title?: string | null;
  section?: string | null;
  url?: string | null;
  snippet: string;
  version?: number | null;
  freshness: { mode: "indexed" | "live"; last_synced_at?: string | null; source_changed_at?: string | null; sync_method?: string | null };
}

export interface StoredMessage {
  id: string;
  role: string;
  content: string;
  intent?: string | null;
  created_at?: string | null;
  citations: StoredCitation[];
  navigation: Array<{ title?: string | null; section?: string | null; url?: string | null; snippet: string; resource_id: string }>;
  interrupted: boolean;
  withheld: boolean;
}

export interface StoredConversation {
  id: string;
  updated_at?: string | null;
  messages: StoredMessage[];
}

export interface RestoredTurn {
  id: string;
  question: string;
  answer: string | null;
  intent: string;
  conversationId: string;
  citations: StoredCitation[];
  navigation: StoredMessage["navigation"];
  interrupted: boolean;
  withheld: boolean;
}

/** Pair each question with its answer. A question without an answer (should not happen) is kept with `answer: null`. */
export function restoreTurns(conv: StoredConversation): RestoredTurn[] {
  const turns: RestoredTurn[] = [];
  const msgs = conv.messages;
  for (let i = 0; i < msgs.length; i++) {
    const m = msgs[i];
    if (m.role !== "user") continue;
    const a = msgs[i + 1] && msgs[i + 1].role === "assistant" ? msgs[i + 1] : null;
    turns.push({
      id: m.id,
      question: m.content,
      answer: a ? a.content : null,
      intent: (a && a.intent) || "document_qa",
      conversationId: conv.id,
      citations: a ? a.citations : [],
      navigation: a ? a.navigation : [],
      interrupted: !!(a && a.interrupted),
      withheld: !!(a && a.withheld),
    });
    if (a) i++;
  }
  return turns;
}

/** "just now", "5 min ago", "3 h ago", "yesterday", or a date: for the history list. `now` is injectable for tests. */
export function relativeTime(iso: string | null | undefined, now: number = Date.now()): string {
  if (!iso) return "";
  const t = Date.parse(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso + "Z");
  if (Number.isNaN(t)) return "";
  const s = Math.max(0, Math.round((now - t) / 1000));
  if (s < 45) return "just now";
  if (s < 3600) return Math.round(s / 60) + " min ago";
  if (s < 86400) return Math.round(s / 3600) + " h ago";
  if (s < 172800) return "yesterday";
  return new Date(t).toISOString().slice(0, 10);
}

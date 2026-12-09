/**
 * Streaming helpers shared by the React package and the dependency-free widget (no imports, so the widget build
 * can inline the compiled file).
 *
 * A turn ends in exactly one of three ways, and the UI treats each differently:
 *   done    the server sent its final event: answer, citations and everything else are complete and authorized.
 *   stopped the person pressed Stop (or left): keep what was already shown, nothing was lost or failed.
 *   failed  the connection broke, the server reported an error, or the stream ended without a final event.
 *           Partial text is kept so it can be read, but it is never presented as a finished, cited answer.
 */

export interface StreamEventLike {
  type: string;
  text?: string;
  detail?: string;
  conversation_id?: string;
  response?: unknown;
}

export type TurnOutcome<R = unknown> =
  | { kind: "done"; response: R; conversationId: string | null }
  | { kind: "stopped"; partial: string; conversationId: string | null }
  | { kind: "failed"; message: string; partial: string; conversationId: string | null; interrupted: boolean };

export const INTERRUPTED_MESSAGE = "The response was interrupted before it finished.";

/** Parse a server-sent-events body into JSON events. Tolerates chunk boundaries anywhere, and CRLF. */
export async function* readEvents(body: { getReader(): { read(): Promise<{ value?: Uint8Array; done: boolean }> } }): AsyncGenerator<StreamEventLike> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  const parse = (block: string): StreamEventLike | null => {
    const data = block
      .split(/\r?\n/)
      .filter((l) => l.startsWith("data:"))
      .map((l) => l.slice(5).replace(/^ /, ""))
      .join("\n");
    return data ? (JSON.parse(data) as StreamEventLike) : null; // comment-only blocks (": keep-alive") yield nothing
  };
  for (;;) {
    const { value, done } = await reader.read();
    if (value) buffer += decoder.decode(value, { stream: true });
    if (done) buffer += decoder.decode();
    buffer = buffer.replace(/\r\n/g, "\n");
    let idx: number;
    while ((idx = buffer.indexOf("\n\n")) !== -1) {
      const ev = parse(buffer.slice(0, idx));
      buffer = buffer.slice(idx + 2);
      if (ev) yield ev;
    }
    if (done) break;
  }
  const rest = buffer.trim() ? parse(buffer) : null; // a final event without its closing blank line
  if (rest) yield rest;
}

const isAbort = (err: unknown): boolean =>
  typeof err === "object" && err !== null && (err as { name?: string }).name === "AbortError";

export interface TurnHandlers {
  onPartial?: (text: string) => void;
  onConversation?: (id: string) => void;
}

/** Drive one streamed turn to its outcome. Never throws. */
export async function consumeTurn<R = unknown>(
  events: AsyncIterable<StreamEventLike>,
  handlers: TurnHandlers = {},
  signal?: { aborted: boolean },
): Promise<TurnOutcome<R>> {
  let partial = "";
  let conversationId: string | null = null;
  try {
    for await (const ev of events) {
      if (signal?.aborted) return { kind: "stopped", partial, conversationId };
      if (ev.type === "plan" && ev.conversation_id) {
        conversationId = ev.conversation_id;
        handlers.onConversation?.(conversationId);
      } else if (ev.type === "token" && typeof ev.text === "string") {
        partial += ev.text;
        handlers.onPartial?.(partial);
      } else if (ev.type === "final") {
        const response = ev.response as R & { conversation_id?: string };
        const id = (response && response.conversation_id) || conversationId;
        return { kind: "done", response, conversationId: id ?? null };
      } else if (ev.type === "error") {
        return { kind: "failed", message: ev.detail || "Something went wrong.", partial, conversationId, interrupted: false };
      }
    }
  } catch (err) {
    if (signal?.aborted || isAbort(err)) return { kind: "stopped", partial, conversationId };
    const message = err instanceof Error && err.message ? err.message : INTERRUPTED_MESSAGE;
    const http = typeof err === "object" && err !== null && "status" in err; // an HTTP error before any text
    return { kind: "failed", message: http ? message : INTERRUPTED_MESSAGE, partial, conversationId, interrupted: !http };
  }
  if (signal?.aborted) return { kind: "stopped", partial, conversationId };
  return { kind: "failed", message: INTERRUPTED_MESSAGE, partial, conversationId, interrupted: true };
}

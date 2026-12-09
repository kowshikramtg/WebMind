// Shared streaming logic: SSE parsing and the done / stopped / failed outcome of a turn.
import assert from "node:assert/strict";
import { test } from "node:test";
import { consumeTurn, readEvents, INTERRUPTED_MESSAGE } from "../dist/core/stream.js";

const enc = new TextEncoder();
const bodyOf = (chunks, fail) =>
  new ReadableStream({
    start(c) {
      for (const x of chunks) c.enqueue(enc.encode(x));
      if (fail) c.error(fail);
      else c.close();
    },
  });
const collect = async (it) => {
  const out = [];
  for await (const e of it) out.push(e);
  return out;
};
async function* events(list, then) {
  for (const e of list) yield e;
  if (then) throw then;
}
const plan = { type: "plan", conversation_id: "c1" };
const tok = (text) => ({ type: "token", text });
const final = { type: "final", response: { answer: "A [1]", conversation_id: "c1", citations: [{ index: 1 }] } };

test("readEvents handles chunk splits, CRLF, comments and a last event without a blank line", async () => {
  const evs = await collect(
    readEvents(bodyOf([": keep-alive\n\nevent: tok", 'en\r\ndata: {"type":"token","text":"a"}\r\n\r\n', 'data: {"type":"final","response":{}}']))
  );
  assert.deepEqual(evs.map((e) => e.type), ["token", "final"]);
});

test("readEvents surfaces a network failure instead of ending quietly", async () => {
  await assert.rejects(collect(readEvents(bodyOf(['data: {"type":"token","text":"a"}\n\n'], new TypeError("network error")))), /network error/);
});

test("a finished turn is done and carries the server's conversation id", async () => {
  const seen = [];
  const o = await consumeTurn(events([plan, tok("A "), tok("[1]"), final]), { onPartial: (p) => seen.push(p) });
  assert.equal(o.kind, "done");
  assert.equal(o.conversationId, "c1");
  assert.deepEqual(seen, ["A ", "A [1]"]);
  assert.equal(o.response.citations.length, 1);
});

test("a stream that ends without a final event is failed+interrupted, partial text kept, never done", async () => {
  const o = await consumeTurn(events([plan, tok("Staff accrue "), tok("26 days")]));
  assert.deepEqual([o.kind, o.interrupted, o.message, o.partial, o.conversationId], ["failed", true, INTERRUPTED_MESSAGE, "Staff accrue 26 days", "c1"]);
});

test("a connection that drops mid-answer is failed+interrupted with what arrived", async () => {
  const o = await consumeTurn(events([plan, tok("Part")], new TypeError("network error")));
  assert.deepEqual([o.kind, o.interrupted, o.partial], ["failed", true, "Part"]);
});

test("a server error event is failed, not interrupted, and keeps partial text", async () => {
  const o = await consumeTurn(events([plan, tok("x"), { type: "error", detail: "internal error" }]));
  assert.deepEqual([o.kind, o.interrupted, o.message, o.partial], ["failed", false, "internal error", "x"]);
});

test("an HTTP error before any text keeps its own message", async () => {
  const err = Object.assign(new Error("Too many requests"), { status: 429 });
  const o = await consumeTurn(events([], err));
  assert.deepEqual([o.kind, o.interrupted, o.message], ["failed", false, "Too many requests"]);
});

test("Stop is stopped, not an error, and keeps the text and conversation id", async () => {
  const ctl = new AbortController();
  async function* gen() {
    yield plan;
    yield tok("Half");
    ctl.abort();
    throw Object.assign(new Error("aborted"), { name: "AbortError" });
  }
  const o = await consumeTurn(gen(), {}, ctl.signal);
  assert.deepEqual([o.kind, o.partial, o.conversationId], ["stopped", "Half", "c1"]);
});

test("an abort that arrives between events is stopped even if a final event follows", async () => {
  const ctl = new AbortController();
  async function* gen() {
    yield plan;
    ctl.abort();
    yield final; // arrives after Stop: it must not be presented as the answer
  }
  assert.equal((await consumeTurn(gen(), {}, ctl.signal)).kind, "stopped");
});

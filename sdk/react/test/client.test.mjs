// Run with: npm run build && npm test
import assert from "node:assert/strict";
import { test } from "node:test";
import { WebMindClient, WebMindError, safeHref } from "../dist/client.js";

function sseResponse(chunks) {
  const enc = new TextEncoder();
  const body = new ReadableStream({
    start(controller) {
      for (const c of chunks) controller.enqueue(enc.encode(c));
      controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
}

test("stream parses SSE events split across network chunks", async () => {
  const calls = [];
  const fakeFetch = async (url, init) => {
    calls.push({ url, init });
    return sseResponse([
      'event: plan\ndata: {"type":"plan","intent":"document_qa","tools":[],"conversation_id":"c1"}\n\nevent: tok',
      'en\ndata: {"type":"token","text":"Hel"}\n\n',
      'data: {"type":"token","text":"lo"}\n\ndata: {"type":"final","response":{"answer":"Hello","conversation_id":"c1"}}\n\n',
    ]);
  };
  const client = new WebMindClient({ endpoint: "https://wm.example/", getAccessToken: async () => "tok123", fetch: fakeFetch });
  const events = [];
  for await (const ev of client.stream("hi")) events.push(ev);
  assert.deepEqual(events.map((e) => e.type), ["plan", "token", "token", "final"]);
  assert.equal(events.filter((e) => e.type === "token").map((e) => e.text).join(""), "Hello");
  assert.equal(calls[0].url, "https://wm.example/v1/chat/stream");
  assert.equal(calls[0].init.headers.Authorization, "Bearer tok123");
});

test("anonymous requests send no Authorization header and errors are typed", async () => {
  const fakeFetch = async (_url, init) => {
    assert.equal(init.headers.Authorization, undefined);
    return new Response(JSON.stringify({ detail: "forbidden" }), { status: 403 });
  };
  const client = new WebMindClient({ endpoint: "/webmind-api", fetch: fakeFetch });
  await assert.rejects(client.chat("x"), (err) => err instanceof WebMindError && err.status === 403 && err.message === "forbidden");
});

test("safeHref only allows http(s)", () => {
  assert.equal(safeHref("https://a.example/x#y"), "https://a.example/x#y");
  assert.equal(safeHref("javascript:alert(1)"), undefined);
  assert.equal(safeHref("data:text/html,hi"), undefined);
  assert.equal(safeHref(null), undefined);
});

test("stream sends the abort signal, and aborting stops the generator with an AbortError", async () => {
  let seen;
  const fakeFetch = async (_url, init) => {
    seen = init.signal;
    const enc = new TextEncoder();
    const body = new ReadableStream({
      start(c) {
        c.enqueue(enc.encode('data: {"type":"token","text":"a"}\n\n'));
        init.signal.addEventListener("abort", () => c.error(Object.assign(new Error("aborted"), { name: "AbortError" })));
      },
    });
    return new Response(body, { status: 200 });
  };
  const client = new WebMindClient({ endpoint: "/x", fetch: fakeFetch });
  const ctl = new AbortController();
  const got = [];
  await assert.rejects(
    (async () => {
      for await (const ev of client.stream("hi", null, ctl.signal)) {
        got.push(ev.type);
        ctl.abort();
      }
    })(),
    (e) => e.name === "AbortError",
  );
  assert.equal(seen, ctl.signal);
  assert.deepEqual(got, ["token"]);
});

test("a rejected stream request carries the server's detail and status", async () => {
  const client = new WebMindClient({ endpoint: "/x", fetch: async () => new Response(JSON.stringify({ detail: "message too long" }), { status: 400 }) });
  await assert.rejects(client.stream("x").next(), (e) => e instanceof WebMindError && e.status === 400 && e.message === "message too long");
});

test("history and search calls use the documented routes; 204 delete resolves", async () => {
  const calls = [];
  const fakeFetch = async (url, init = {}) => {
    calls.push([init.method ?? "GET", url, init.headers?.Authorization]);
    if (init.method === "DELETE") return new Response(null, { status: 204 });
    if (url.includes("/v1/search")) return new Response(JSON.stringify({ results: [{ chunk_id: "k", resource_id: "r", text: "t", score: 1, freshness: { mode: "indexed" } }] }));
    if (url.includes("/v1/conversations?")) return new Response(JSON.stringify({ items: [{ id: "c1", title: "Q", messages: 2 }] }));
    return new Response(JSON.stringify({ id: "c 1", messages: [] }));
  };
  const client = new WebMindClient({ endpoint: "https://wm.example", getAccessToken: () => "tok", fetch: fakeFetch });
  assert.equal((await client.conversations())[0].id, "c1");
  assert.equal((await client.conversation("c 1")).id, "c 1");
  assert.equal(await client.deleteConversation("c 1"), undefined);
  assert.equal((await client.search("leave", 5))[0].chunk_id, "k");
  assert.deepEqual(calls.map((c) => c.slice(0, 2)), [
    ["GET", "https://wm.example/v1/conversations?limit=50&offset=0"],
    ["GET", "https://wm.example/v1/conversations/c%201"],
    ["DELETE", "https://wm.example/v1/conversations/c%201"],
    ["POST", "https://wm.example/v1/search"],
  ]);
  assert.ok(calls.every((c) => c[2] === "Bearer tok"));
});

test("an anonymous history request fails with the server's 403 so the UI can hide history", async () => {
  const client = new WebMindClient({ endpoint: "/x", fetch: async () => new Response(JSON.stringify({ detail: "conversation history requires a signed-in user" }), { status: 403 }) });
  await assert.rejects(client.conversations(), (e) => e instanceof WebMindError && e.status === 403);
});

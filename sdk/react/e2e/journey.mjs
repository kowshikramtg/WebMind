// Real-browser journey for the WebMind widget (headless Chrome/Edge over the DevTools Protocol, Node >= 22, nothing
// downloaded). It drives the shipped widget bundle on host pages served by a live WebMind server and checks what is
// RENDERED: streaming, citations, search, history, Stop, an anonymous visitor and a user who lost access.
//
//   node e2e/journey.mjs --base http://127.0.0.1:8123 [--out ./shots] [--timeout 60]
//
// The server must serve these host pages (tests/browser/test_browser_journey.py does):
//   /p/alice        signed in as alice (role employee)     /p/bob     signed in as bob (employee)
//   /p/anon         anonymous visitor                      /p/alice-demoted   alice after losing the employee role
// and the question below must be answerable from a restricted (employee-only) page with a slow, streaming model.
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const args = {};
for (let i = 2; i < process.argv.length; i++) {
  if (process.argv[i].startsWith("--")) {
    const next = process.argv[i + 1];
    args[process.argv[i].slice(2)] = next && !next.startsWith("--") ? next : true;
  }
}
if (!args.base) {
  console.error("usage: node e2e/journey.mjs --base http://host:port [--out dir] [--timeout seconds]");
  process.exit(2);
}
const BASE = String(args.base).replace(/\/$/, "");
const OUT = args.out ? String(args.out) : null;
const TIMEOUT = Number(args.timeout ?? 60) * 1000;
const QUESTION = "What is the leave policy for staff?";
if (OUT) mkdirSync(OUT, { recursive: true });

const CHROME = [
  process.env.CHROME_PATH,
  "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
  "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
  "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
  "/usr/bin/google-chrome",
  "/usr/bin/google-chrome-stable",
  "/usr/bin/chromium",
  "/usr/bin/chromium-browser",
].find((p) => p && existsSync(p));
if (!CHROME) {
  console.error("no Chrome/Edge found; set CHROME_PATH");
  process.exit(3); // distinct from a test failure: the environment has no browser
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const results = [];
const check = (name, pass, detail = "") => {
  results.push({ name, pass });
  console.log(`${pass ? "ok  " : "FAIL"} ${name}${pass || !detail ? "" : "  -> " + detail}`);
};

const port = 9300 + Math.floor(Math.random() * 500);
const profile = mkdtempSync(join(tmpdir(), "wm-journey-"));
const proc = spawn(
  CHROME,
  [
    `--remote-debugging-port=${port}`,
    `--user-data-dir=${profile}`,
    "--headless=new",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--no-sandbox", // CI containers run as root
    "--window-size=1100,860",
    "about:blank",
  ],
  { stdio: "ignore" },
);

async function attach() {
  for (let i = 0; i < 80; i++) {
    try {
      const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
      const page = list.find((t) => t.type === "page");
      if (page) return page;
    } catch {
      /* browser still starting */
    }
    await sleep(250);
  }
  throw new Error("could not attach to the browser");
}

async function main() {
  const page = await attach();
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((res, rej) => {
    ws.onopen = res;
    ws.onerror = rej;
  });
  let id = 0;
  const pending = new Map();
  const pageErrors = [];
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) {
      const { res, rej } = pending.get(m.id);
      pending.delete(m.id);
      m.error ? rej(new Error(m.error.message)) : res(m.result);
    } else if (m.method === "Runtime.exceptionThrown") {
      pageErrors.push((m.params.exceptionDetails.exception?.description ?? m.params.exceptionDetails.text).split("\n")[0]);
    }
  };
  const send = (method, params = {}) =>
    new Promise((res, rej) => {
      const n = ++id;
      pending.set(n, { res, rej });
      ws.send(JSON.stringify({ id: n, method, params }));
    });
  const js = async (expr) => {
    const r = await send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description ?? r.exceptionDetails.text);
    return r.result.value;
  };
  await send("Page.enable");
  await send("Runtime.enable");

  // The widget lives in a shadow root on the host page.
  const R = "([...document.body.children].find(e=>e.shadowRoot)?.shadowRoot)";
  const $ = (sel) => `${R}?.querySelector(${JSON.stringify(sel)})`;
  const all = (sel) => `[...(${R}?.querySelectorAll(${JSON.stringify(sel)}) ?? [])]`;
  const waitFor = async (expr, what, ms = TIMEOUT) => {
    const end = Date.now() + ms;
    let last;
    while (Date.now() < end) {
      try {
        last = await js(expr);
        if (last) return last;
      } catch {
        /* page navigating */
      }
      await sleep(100);
    }
    throw new Error(`timed out waiting for ${what}`);
  };
  const shot = async (name) => {
    if (!OUT) return;
    const r = await send("Page.captureScreenshot", { format: "png" });
    writeFileSync(join(OUT, name + ".png"), Buffer.from(r.data, "base64"));
  };
  const open = async (path) => {
    await send("Page.navigate", { url: BASE + path });
    await waitFor(`${$(".wm-chat")} !== null && ${$(".wm-chat")} !== undefined`, "the widget to render");
  };
  const click = (sel) => js(`(${$(sel)}).click(), true`);
  const typeInto = async (sel, text) => {
    await js(`(${$(sel)}).focus(), true`);
    await send("Input.insertText", { text });
  };
  const key = async (k) => {
    const code = { Enter: 13, Escape: 27 }[k];
    for (const type of ["keyDown", "keyUp"]) {
      const ev = { type, key: k, code: k, windowsVirtualKeyCode: code, nativeVirtualKeyCode: code };
      if (k === "Enter" && type === "keyDown") Object.assign(ev, { type: "keyDown", text: "\r" }); // a real Enter also produces a character: it is what submits a form
      await send("Input.dispatchKeyEvent", ev);
    }
  };
  const ask = async (text) => {
    await typeInto("textarea.wm-input", text);
    await key("Enter");
  };
  const text = (sel) => js(`(${$(sel)})?.textContent ?? ""`);
  const identity = () => text(".wm-sub-text");

  // ---------------------------------------------------------------- alice: the whole journey
  await open("/p/alice");
  await waitFor(`${$(".wm-sub-text")}?.textContent.startsWith("Signed in as alice")`, "identity line");
  check("signed-in identity is shown", true);
  check("history is offered to a signed-in user", await js(`!(${$('[aria-label="Conversation history"]')}).hidden`));
  check("search is offered", await js(`!!${$('[aria-label="Search"]')}`));
  check("empty state is shown before the first question", (await text(".wm-empty h2")) === "How can I help?");

  await ask(QUESTION);
  // streaming: the assistant bubble must visibly grow before the final answer is rendered
  const lengths = new Set();
  let sawStopButton = false;
  const end = Date.now() + TIMEOUT;
  let finished = false;
  while (Date.now() < end && !finished) {
    const snap = await js(`({len: (${$(".wm-turn .wm-assistant .wm-bubble")})?.textContent.length ?? 0, caret: !!${$(".wm-caret")}, stop: !!${$('[aria-label="Stop generating"]')}, done: !!${$(".wm-sources-toggle")}})`);
    if (snap.caret && snap.len) lengths.add(snap.len);
    sawStopButton ||= snap.stop;
    finished = snap.done;
    await sleep(50);
  }
  check("answer streamed incrementally (text grew in several steps)", lengths.size >= 2, `distinct lengths seen: ${lengths.size}`);
  check("send became Stop while generating", sawStopButton);
  check("final answer is rendered with an inline citation chip", await js(`!!${$(".wm-cite")}`));
  const answer = await text(".wm-turn .wm-assistant .wm-bubble");
  check("answer contains the restricted content the user may read", answer.includes("26 days"), answer.slice(0, 120));
  await waitFor(`!${$('[aria-label="Stop generating"]')} && !!${$('[aria-label="Send"]')}`, "Send to return");
  await shot("alice-answer");

  await click(".wm-sources-toggle");
  await waitFor(`${all(".wm-source")}.length >= 1`, "sources list");
  await click(".wm-source-head");
  const quote = await text(".wm-quote");
  check("citation shows the retrieved passage", /26 days|annual leave/i.test(quote), quote);
  check("citation links to the source over http(s)", await js(`/^https?:/.test((${$(".wm-source-meta a")})?.href ?? "")`));
  await shot("alice-citation");

  // search
  await click('[aria-label="Search"]');
  await typeInto(".wm-search-input", "leave policy");
  await key("Enter");
  await waitFor(`${all(".wm-result")}.length >= 1`, "search results");
  const hit = await text(".wm-result-title");
  check("search returns the authorized page with its title", /handbook/i.test(hit), hit);
  check("search result links to its source", await js(`/^https?:/.test((${$(".wm-result a")})?.href ?? "")`));
  await shot("alice-search");
  await click('[aria-label="Search"]'); // back to the chat

  // Stop mid-answer
  await click('[aria-label="New conversation"]');
  await ask(QUESTION);
  await waitFor(`!!${$(".wm-caret")} && (${$(".wm-turn .wm-assistant .wm-bubble")})?.textContent.length > 5`, "streamed text to appear");
  const before = await text(".wm-turn .wm-assistant .wm-bubble");
  await key("Escape"); // keyboard: Esc stops the answer (and must not close the panel)
  await waitFor(`/Stopped\\./.test((${$(".wm-note")})?.textContent ?? "")`, "the stopped note");
  check("Esc stops generation and says so", true);
  check("the panel stayed open after Esc", await js(`!(${$(".wm-panel")}).hidden`));
  check("text written before Stop is kept", (await text(".wm-partial")).length >= Math.min(before.length, 5));
  check("a stopped answer shows no sources", await js(`!${$(".wm-sources-toggle")}`));
  check("Send is available again after Stop", await js(`!!${$('[aria-label="Send"]')}`));
  await shot("alice-stopped");

  // history: the stopped conversation is saved as interrupted; the first one keeps its citations
  let items = 0;
  for (let i = 0; i < 40 && items < 2; i++) {
    await click('[aria-label="Conversation history"]');
    await sleep(300);
    items = await js(`${all(".wm-list-item")}.length`);
    if (items < 2) await click('[aria-label="Conversation history"]'); // close, then reopen to reload
  }
  check("history lists both conversations", items >= 2, `items: ${items}`);
  await shot("alice-history");
  const titles = await js(`${all(".wm-list-title")}.map(e=>e.textContent)`);
  check("history titles are the questions asked", titles.every((t) => t === QUESTION), JSON.stringify(titles));
  await js(`(${all(".wm-list-main")}[0]).click(), true`); // newest = the stopped one
  await waitFor(`!!${$(".wm-turn")}`, "restored conversation");
  check("a stopped answer is restored as cut short, with no sources", await waitFor(`/cut short and has no sources/.test((${$(".wm-note")})?.textContent ?? "")`, "interrupted note") && (await js(`!${$(".wm-sources-toggle")}`)));
  await click('[aria-label="Conversation history"]');
  await waitFor(`${all(".wm-list-main")}.length >= 2`, "the history list to load");
  await js(`(${all(".wm-list-main")}[1]).click(), true`); // the completed one
  await waitFor(`!!${$(".wm-sources-toggle")}`, "restored citations");
  check("a completed answer is restored with its citations", await js(`!!${$(".wm-cite")}`));
  await shot("alice-restored");

  // delete one conversation through the UI
  await click('[aria-label="Conversation history"]');
  await waitFor(`${all(".wm-list-item .wm-icon-btn")}.length >= 2`, "the history list to load");
  await js(`(${all(".wm-list-item .wm-icon-btn")}[1]).click(), true`);
  await js(`(${all(".wm-confirm .wm-btn-sm")}[0]).click(), true`); // "Delete"
  await waitFor(`${all(".wm-list-item")}.length === 1`, "the conversation to disappear");
  check("deleting a conversation removes it from the list", true);

  // ---------------------------------------------------------------- alice after losing access
  await open("/p/alice-demoted");
  await waitFor(`${$(".wm-sub-text")}?.textContent.startsWith("Signed in as alice")`, "demoted identity");
  await click('[aria-label="Conversation history"]');
  await waitFor(`${all(".wm-list-item")}.length >= 1`, "history for the demoted user");
  await js(`(${all(".wm-list-main")}[0]).click(), true`);
  await waitFor(`!!${$(".wm-turn")}`, "restored turn");
  const demoted = await text(".wm-turn .wm-assistant .wm-bubble");
  check("an answer built from a source the user lost is withheld", /no longer access/.test(demoted), demoted);
  check("no restricted text or citations are shown", !demoted.includes("26 days") && (await js(`!${$(".wm-sources-toggle")} && !${$(".wm-cite")}`)));
  await shot("alice-demoted");

  // ---------------------------------------------------------------- bob: another user
  await open("/p/bob");
  await waitFor(`${$(".wm-sub-text")}?.textContent.startsWith("Signed in as bob")`, "bob identity");
  await click('[aria-label="Conversation history"]');
  await waitFor(`/No saved conversations yet/.test((${$(".wm-panel-body")})?.textContent ?? "")`, "bob's empty history");
  check("another user sees none of alice's conversations", true);

  // ---------------------------------------------------------------- anonymous visitor
  await open("/p/anon");
  await waitFor(`${$(".wm-sub-text")}?.textContent === "Public visitor"`, "anonymous identity");
  check("history is not offered to an anonymous visitor", await js(`(${$('[aria-label="Conversation history"]')}).hidden`));
  await ask(QUESTION);
  await waitFor(`!!${$(".wm-turn .wm-assistant .wm-bubble")} && !${$(".wm-caret")} && !${$(".wm-typing")}`, "the anonymous answer");
  await sleep(500);
  const anon = await text(".wm-turn .wm-assistant");
  check("an anonymous visitor gets no restricted content", !anon.includes("26 days") && !/handbook/i.test(anon), anon.slice(0, 160));
  check("and no citations for it", await js(`!${$(".wm-sources-toggle")} && !${$(".wm-cite")}`));
  await click('[aria-label="Search"]');
  await typeInto(".wm-search-input", "leave policy");
  await key("Enter");
  await waitFor(`!${$('[aria-busy="true"]')}`, "anonymous search to finish");
  await sleep(300);
  const anonSearch = await text(".wm-search");
  check("anonymous search does not reveal restricted pages", !/handbook/i.test(anonSearch) && !anonSearch.includes("26 days"), anonSearch.slice(0, 200));
  await shot("anonymous");

  check("no uncaught page errors", pageErrors.length === 0, pageErrors.join(" | "));
  ws.close();
}

let crashed = false;
try {
  await main();
} catch (err) {
  crashed = true;
  console.log("FAIL journey aborted: " + (err && err.message ? err.message : err));
} finally {
  proc.kill();
  await sleep(300);
  try {
    rmSync(profile, { recursive: true, force: true });
  } catch {
    /* the browser may still hold files briefly */
  }
}
const failed = results.filter((r) => !r.pass).length;
console.log(`\n${results.length - failed}/${results.length} checks passed`);
process.exit(crashed || failed ? 1 : 0);

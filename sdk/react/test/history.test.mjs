import assert from "node:assert/strict";
import { test } from "node:test";
import { relativeTime, restoreTurns } from "../dist/core/history.js";

const msg = (role, content, extra = {}) => ({ id: role + content, role, content, citations: [], navigation: [], interrupted: false, withheld: false, ...extra });

test("restoreTurns pairs questions with their answers and keeps citations and flags", () => {
  const cite = { index: 1, resource_id: "r1", snippet: "s", freshness: { mode: "indexed" } };
  const turns = restoreTurns({
    id: "c1",
    messages: [msg("user", "Q1"), msg("assistant", "A1 [1]", { citations: [cite], intent: "document_qa" }), msg("user", "Q2"), msg("assistant", "cut", { interrupted: true }), msg("user", "Q3"), msg("assistant", "hidden", { withheld: true })],
  });
  assert.deepEqual(turns.map((t) => [t.question, t.answer, t.interrupted, t.withheld]), [["Q1", "A1 [1]", false, false], ["Q2", "cut", true, false], ["Q3", "hidden", false, true]]);
  assert.equal(turns[0].citations[0].resource_id, "r1");
  assert.ok(turns.every((t) => t.conversationId === "c1"));
});

test("a question without an answer is kept with a null answer", () => {
  assert.deepEqual(restoreTurns({ id: "c", messages: [msg("user", "Q")] }).map((t) => t.answer), [null]);
});

test("relativeTime is stable and treats naive timestamps as UTC", () => {
  const now = Date.parse("2026-12-09T12:00:00Z");
  assert.equal(relativeTime("2026-12-09T11:59:50Z", now), "just now");
  assert.equal(relativeTime("2026-12-09T11:30:00", now), "30 min ago");
  assert.equal(relativeTime("2026-12-09T09:00:00+00:00", now), "3 h ago");
  assert.equal(relativeTime("2026-12-08T09:00:00Z", now), "yesterday");
  assert.equal(relativeTime("2026-11-01T09:00:00Z", now), "2026-11-01");
  assert.equal(relativeTime(null, now), "");
  assert.equal(relativeTime("garbage", now), "");
});

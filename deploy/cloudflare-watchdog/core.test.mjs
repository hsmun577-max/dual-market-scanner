import test from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {decide, scheduledMode, slotsFor, tick} from "./core.mjs";

const when = s => Date.parse(s + "Z");
const now = when("2026-12-13T22:35:00");
const cutoff = when("2026-12-13T22:38:00");
const target = when("2026-12-13T22:50:00");
const row = ["preopen-delivery.yml", "market", "NXT", "Preopening analysis Telegram NXT",
             target, when("2026-12-13T21:25:00"), cutoff];
const calendar = { start: now - 86400000, end: now + 86400000, queueAge: 1320000,
                   days: {"2026-12-13": [row]} };

function fake(mode = "live", {runs = [], timeout = false} = {}) {
  const calls = [], ledger = new Set();
  const env = {MODE: mode, GH_TOKEN: "synthetic", DB: {prepare(sql) {
    assert.match(sql, /^INSERT OR IGNORE/);
    return {bind(key) {return {async run() {
      const changes = Number(!ledger.has(key));
      ledger.add(key);
      return {success: true, meta: {changes}};
    }};}};
  }}};
  const fetcher = async (url, opts) => {
    calls.push([url, opts.method, opts.body ? JSON.parse(opts.body) : null]);
    if (opts.method === "POST") {
      if (timeout) throw new Error("mock timeout");
      return Response.json({workflow_run_id: 141});
    }
    return Response.json({total_count: runs.length, workflow_runs: runs});
  };
  return {env, calls, fetcher};
}

test("green scheduled run is not counted as live before the target", () => {
  const run = {display_title: row[3], created_at: new Date(now - 60000).toISOString()};
  assert.equal(decide([{...run, status: "completed"}], row[3], target, now, calendar.queueAge),
    "recover_missing_or_failed_run");
  assert.equal(decide([{...run, status: "in_progress"}], row[3], target, now, calendar.queueAge),
    "runner_active");
});

test("audit mode detects a missing start but never sends a request", async () => {
  const {env, calls, fetcher} = fake("audit");
  const result = await tick(calendar, env, {clock: () => now, fetcher});
  assert.equal(result.results[0].reason, "recover_missing_or_failed_run");
  assert.deepEqual(calls.map(c => c[1]), ["GET"]);
});

test("two simultaneous checks share the D1 ledger; only one requests recovery", async () => {
  const {env, calls, fetcher} = fake();
  const checks = await Promise.all([1, 2].map(() => tick(calendar, env, {clock: () => now, fetcher})));
  assert.deepEqual(checks.map(c => c.results[0].request).sort(), ["accepted", "already_attempted"]);
  assert.deepEqual(calls.filter(c => c[1] === "POST").map(c => c[2]),
    [{ref: "main", inputs: {market: "NXT", automatic_recovery: true}}]);
});

test("an ambiguous timeout never triggers a second request", async () => {
  const {env, calls, fetcher} = fake("live", {timeout: true});
  await tick(calendar, env, {clock: () => now, fetcher});
  const later = await tick(calendar, env, {clock: () => now + 60000, fetcher});
  assert.equal(later.results[0].request, "already_attempted");
  assert.equal(calls.filter(c => c[1] === "POST").length, 1);
});

test("a delayed tick respects real cutoff even when nominal time was valid", async () => {
  const {env, calls, fetcher} = fake();
  await tick(calendar, env, {clock: () => cutoff + 1, nominal: now, fetcher});
  assert.deepEqual(calls, []);
  assert.throws(() => slotsFor(calendar, calendar.end), /calendar_expired/);
});

test("when lookup runs past cutoff, nothing is sent", async () => {
  const {env, calls, fetcher} = fake();
  let t = now;
  const result = await tick(calendar, env, {clock: () => t, fetcher: async (...args) => {
    t = cutoff + 1;
    return fetcher(...args);
  }});
  assert.equal(result.results[0].request, "late");
  assert.equal(calls.length, 1);
});

test("probe sends once and only to the dry-run watchdog", async () => {
  const {env, calls, fetcher} = fake("probe");
  const result = await tick(calendar, env, {clock: () => now, fetcher});
  await tick(calendar, env, {clock: () => now, fetcher});
  assert.equal(result.probe.run_id, 141);
  assert.equal(calls.length, 1);
  assert.match(calls[0][0], /scanner-watchdog\.yml\/dispatches$/);
});

test("generated schedule has separate Monday reporting and collection cutoffs", () => {
  const actual = JSON.parse(readFileSync(new URL("calendar.generated.json", import.meta.url)));
  const reports = slotsFor(actual, when("2026-12-13T22:35:00"));
  const nxt = reports.filter(r => r[2] === "NXT");
  assert.deepEqual(nxt.map(r => r[6]),
    [when("2026-12-13T22:38:00"), when("2026-12-13T22:48:00")]);
  assert.ok(slotsFor(actual, when("2026-12-13T21:00:00")).some(r => r[0] === "preopen-delivery.yml" && r[2] === "NXT"));
  assert.equal(slotsFor(actual, when("2026-12-13T20:00:00")).length, 0);
  assert.equal(slotsFor(actual, when("2026-12-25T13:00:00")).length, 0); // XNYS holiday
});


test("KS leaders retain a separate backup after daily collection", () => {
  const actual = JSON.parse(readFileSync(new URL("calendar.generated.json", import.meta.url)));
  const slots = slotsFor(actual, when("2026-12-14T00:33:00"));
  assert.ok(slots.some(r => r[2] === "KRX-leaders" && r[6] === when("2026-12-14T00:53:00")));
  assert.ok(!slots.some(r => r[2] === "KRX"));
});

test("old synthetic full-scan slot cannot dispatch, even in the internal live simulation", async () => {
  const {env, calls, fetcher} = fake();
  const stale = {...calendar, days: {"2026-12-13": [
    ["scanner.yml", "mode", "scanner-15:40", "Dual Market Scanner", ...row.slice(4)],
  ]}};
  assert.equal((await tick(stale, env, {clock: () => now, fetcher})).results[0].reason,
    "unsupported_external_lane");
  assert.deepEqual(calls, []);
});

test("December 21 missed clocks and same-day positive controls", () => {
  const actual = JSON.parse(readFileSync(new URL("calendar.generated.json", import.meta.url)));
  const select = at => slotsFor(actual, when(at));
  const morning = select("2026-12-20T22:54:35");
  assert.ok(!morning.some(r => r[2] === "NXT"));
  assert.ok(morning.some(r => r[0] === "kis-intraday.yml" && r[2] === "KRX"));
  assert.ok(morning.some(r => r[0] === "preopen-delivery.yml" && r[2] === "KRX"));
  assert.ok(select("2026-12-21T03:59:00").some(r => r[2] === "KRX-afternoon"));
  assert.ok(!select("2026-12-21T05:23:58").some(r => r[2] === "KRX-afternoon"));
  assert.ok(select("2026-12-21T08:44:47").some(r => r[2] === "US-early"));
  assert.ok(Object.values(actual.days).flat().every(r => r[0] !== "scanner.yml"));
});

test("deployed entrypoint is audit or probe only", () => {
  assert.equal(scheduledMode({}), "audit");
  assert.equal(scheduledMode({MODE: "probe"}), "probe");
  assert.throws(() => scheduledMode({MODE: "live"}), /external_live_cutover_disabled/);
});

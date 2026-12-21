const REPO = "hsmun577-max/dual-market-scanner";
const BASE = `https://api.github.com/repos/${REPO}/actions/workflows/`;
const HOUR = 3600000;
const PREWINDOW_FIELDS = new Map([
  ["kis-intraday.yml", "market"],
  ["kis-us-intraday.yml", "window"],
  ["preopen-delivery.yml", "market"],
]);

export function scheduledMode(env) {
  const mode = env.MODE || "audit";
  if (!["audit", "probe"].includes(mode)) throw new Error("external_live_cutover_disabled");
  return mode;
}
const ACTIVE = new Set(["in_progress", "waiting", "requested"]);

export function slotsFor(calendar, now) {
  if (now < calendar.start || now >= calendar.end) throw new Error("calendar_expired");
  return (calendar.days[new Date(now).toISOString().slice(0, 10)] || [])
    .filter(([, , , , , start, cutoff]) => start <= now && now <= cutoff);
}

export function decide(rows, title, target, now, queueAge) {
  const relevant = rows.filter(row => {
    const name = (row.display_title || "").trim();
    if (name !== title && name !== title + " [recovery]") return false;
    const time = Date.parse(row.created_at);
    return target - 5 * HOUR <= time && time <= now;
  });
  if (relevant.some(row => ACTIVE.has(row.status))) return "runner_active";
  if (relevant.some(row => row.display_title.trim().endsWith(" [recovery]"))) return "recovery_already_requested";
  if (relevant.some(row => ["queued", "pending"].includes(row.status) &&
       now - Date.parse(row.created_at) <= queueAge)) return "runner_queued_recently";
  return "recover_missing_or_failed_run";
}

function api(token, fetcher) {
  if (!token) throw new Error("github_token_missing");
  return (file, route, body) => fetcher(BASE + file + route, {
    method: body ? "POST" : "GET", redirect: "error",
    headers: {Authorization: "Bearer " + token, Accept: "application/vnd.github+json",
      "Content-Type": "application/json", "X-GitHub-Api-Version": "2026-03-10",
      "User-Agent": "scanner-cloudflare-watchdog"},
    ...(body ? {body: JSON.stringify(body)} : {}),
    signal: AbortSignal.timeout(10000),
  });
}

async function dispatch(request, file, inputs) {
  const response = await request(file, "/dispatches", {ref: "main", ...(inputs ? {inputs} : {})});
  if (!response.ok) throw new Error("dispatch_http_" + response.status);
  const data = response.status === 200 ? await response.json().catch(() => ({})) : {};
  return {request: "accepted", run_id: data?.workflow_run_id ?? null};
}

async function claim(db, key, now) {
  const r = await db.prepare("INSERT OR IGNORE INTO attempts(key, tried_at) VALUES (?, ?)")
    .bind(key, now).run();
  if (!r.success || !Number.isInteger(r.meta?.changes)) throw new Error("ledger_write_failed");
  return r.meta.changes === 1;
}

export async function tick(calendar, env, {clock = Date.now, fetcher = fetch, nominal = null} = {}) {
  const now = clock(), mode = env.MODE || "audit";
  if (!["audit", "probe", "live"].includes(mode)) throw new Error("invalid_mode");
  const result = {mode, scheduled_at: nominal, checked_at: now, results: []};
  const request = api(env.GH_TOKEN, fetcher);
  if (mode === "probe") {
    // This workflow forces --dry-run on workflow_dispatch; never starts a scan.
    if (await claim(env.DB, "audit-probe-v1", now)) {
      result.probe = await dispatch(request, "scanner-watchdog.yml");
    } else {
      result.probe = {request: "already_attempted"};
    }
    return result;
  }
  const requests = new Map();
  const after = new Date(now - 6 * HOUR).toISOString().replace(".000Z", "Z");
  for (const [file, field, window, title, target, , cutoff] of slotsFor(calendar, now)) {
    const record = {workflow: file, window, target, cutoff};
    result.results.push(record);
    // Reject old or mismatched calendar rows before API calls or ledger claims.
    if (PREWINDOW_FIELDS.get(file) !== field || !PREWINDOW_FIELDS.has(file)) {
      record.reason = "unsupported_external_lane";
      continue;
    }
    try {
      if (!requests.has(file)) {
        const response = await request(file, "/runs?branch=main&per_page=50&created=" + encodeURIComponent(">=" + after));
        if (!response.ok) throw new Error("list_http_" + response.status);
        const payload = await response.json();
        if (!Array.isArray(payload.workflow_runs) || payload.total_count > payload.workflow_runs.length) {
          throw new Error("incomplete_run_listing");
        }
        requests.set(file, payload.workflow_runs);
      }
      record.reason = decide(requests.get(file), title, target, clock(), calendar.queueAge);
      if (mode !== "live" || record.reason !== "recover_missing_or_failed_run") continue;
      if (clock() > cutoff) { record.request = "late"; continue; }
      if (!await claim(env.DB, `${file}/${window}/${target}`, clock())) {
        record.request = "already_attempted";
        continue;
      }
      if (clock() > cutoff) { record.request = "late"; continue; }
      Object.assign(record, await dispatch(request, file, {[field]: window, automatic_recovery: true}));
    } catch (error) {
      record.reason = "recovery_unverified";
      // Never print request data or exceptions returned by a client.
      record.error = /^(list|dispatch)_http_\d{3}$/.test(error?.message) ? error.message : "request_or_ledger_failed";
    }
  }
  return result;
}

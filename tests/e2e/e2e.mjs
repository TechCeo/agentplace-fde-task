// End-to-end suite against the REAL running service and the REAL Airtable table.
//
//   node tests/e2e/e2e.mjs https://brightside-booking-integration.onrender.com   (API_KEY in env)
//
// The same runSuite() also runs in a browser console on the service's own origin.
// Every scenario records downstream record counts (read from Airtable through
// GET /admin/upstream-records) before and after, plus status codes and response bodies.
// Each run uses unique emails, so runs never interfere with each other or old data.

export async function runSuite({ baseUrl = "", apiKey, runId = Date.now().toString(36) }) {
  const results = [];
  const H = { "X-API-Key": apiKey };

  async function call(method, path, { body, raw, headers = {} } = {}) {
    const init = { method, headers: { ...H, ...headers } };
    if (raw !== undefined) {
      init.body = raw;
      init.headers["Content-Type"] = "application/json";
    } else if (body !== undefined) {
      init.body = JSON.stringify(body);
      init.headers["Content-Type"] = "application/json";
    }
    const r = await fetch(baseUrl + path, init);
    const text = await r.text();
    let json;
    try { json = JSON.parse(text); } catch { json = text; }
    return { status: r.status, retryAfter: r.headers.get("Retry-After"), body: json };
  }

  const count = async (field, value) => {
    const r = await call("GET", `/admin/upstream-records?field=${encodeURIComponent(field)}&value=${encodeURIComponent(value)}`);
    if (r.status !== 200) throw new Error(`count failed: ${r.status} ${JSON.stringify(r.body)}`);
    return r.body.count;
  };
  const setDown = (on) => call("POST", `/admin/down-mode?enabled=${on}`);
  const email = (tag) => `e2e-${runId}-${tag}@example.com`;

  // A slot that always passes business rules: N days out, Mon-Sat, 10:00 Pacific.
  function slot(daysAhead = 3, hour = 10) {
    const tz = "America/Los_Angeles";
    let d = new Date(Date.now() + daysAhead * 864e5);
    const wd = () => new Intl.DateTimeFormat("en-US", { timeZone: tz, weekday: "short" }).format(d);
    if (wd() === "Sun") d = new Date(d.getTime() + 864e5);
    const p = Object.fromEntries(new Intl.DateTimeFormat("en-CA", { timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit" })
      .formatToParts(d).map((x) => [x.type, x.value]));
    const off = new Intl.DateTimeFormat("en-US", { timeZone: tz, timeZoneName: "longOffset" })
      .formatToParts(d).find((x) => x.type === "timeZoneName").value.replace("GMT", "") || "+00:00";
    return `${p.year}-${p.month}-${p.day}T${String(hour).padStart(2, "0")}:00:00${off}`;
  }
  const valid = (tag, over = {}) => ({
    service_id: "plumbing-repair", name: "E2E Customer", email: email(tag),
    phone: "+1 415 555 0100", preferred_time: slot(), notes: `e2e run ${runId}`, ...over,
  });

  async function scenario(name, fn) {
    const checks = [];
    const evidence = [];
    const expect = (label, ok, detail) => checks.push({ label, pass: !!ok, detail });
    try {
      await fn({ expect, evidence });
    } catch (e) {
      checks.push({ label: "scenario ran without exceptions", pass: false, detail: String(e) });
    }
    results.push({ name, pass: checks.every((c) => c.pass), checks, evidence });
  }

  await call("GET", "/health"); // wake a sleeping free instance
  await setDown(false);

  // 1. Successful submission ---------------------------------------------------------------
  await scenario("1. Successful submission", async ({ expect, evidence }) => {
    const b = valid("s1");
    const before = await count("Email", b.email);
    const r = await call("POST", "/requests", { body: b, headers: { "Idempotency-Key": `${runId}-s1` } });
    const after = await count("Email", b.email);
    const byId = r.body.request_id ? await count("Request ID", r.body.request_id) : -1;
    const ledger = r.body.request_id ? await call("GET", `/requests/${r.body.request_id}`) : {};
    evidence.push({ sent: b, response: r, before, after, recordsWithThisRequestId: byId, ledger: ledger.body });
    expect("HTTP 201", r.status === 201, r.status);
    expect("status created + BRS- reference", r.body.status === "created" && /^BRS-/.test(r.body.request_id), r.body);
    expect("message_for_customer present", typeof r.body.message_for_customer === "string", r.body.message_for_customer);
    expect("records before = 0", before === 0, before);
    expect("records after = 1", after === 1, after);
    expect("exactly 1 record with that Request ID", byId === 1, byId);
    expect("ledger says created", ledger.body?.status === "created", ledger.body);
  });

  // 2. Incomplete data ---------------------------------------------------------------------
  await scenario("2. Incomplete data", async ({ expect, evidence }) => {
    const b = valid("s2");
    delete b.phone;
    b.preferred_time = "";
    const before = await count("Email", b.email);
    const r = await call("POST", "/requests", { body: b });
    const empty = await call("POST", "/requests", { body: {} });
    const after = await count("Email", b.email);
    evidence.push({ sent: b, response: r, sentEmptyObject: {}, emptyResponse: empty, before, after });
    expect("HTTP 422", r.status === 422, r.status);
    const fields = (r.body.errors || []).map((e) => e.field).sort();
    expect("errors name exactly phone + preferred_time", JSON.stringify(fields) === JSON.stringify(["phone", "preferred_time"]), fields);
    expect("{} -> 422 listing all 5 required fields",
      empty.status === 422 && ["email", "name", "phone", "preferred_time", "service_id"].every((f) => empty.body.errors?.some((e) => e.field === f)), empty.body);
    expect("no record created (0 -> 0)", before === 0 && after === 0, { before, after });
  });

  // 3. Repeated submission -----------------------------------------------------------------
  await scenario("3a. Same request twice (same Idempotency-Key)", async ({ expect, evidence }) => {
    const b = valid("s3a");
    const before = await count("Email", b.email);
    const r1 = await call("POST", "/requests", { body: b, headers: { "Idempotency-Key": `${runId}-s3a` } });
    const r2 = await call("POST", "/requests", { body: b, headers: { "Idempotency-Key": `${runId}-s3a` } });
    const after = await count("Email", b.email);
    evidence.push({ sent: b, first: r1, second: r2, before, after });
    expect("first 201 created", r1.status === 201 && r1.body.status === "created", r1.body);
    expect("second 200 duplicate", r2.status === 200 && r2.body.status === "duplicate", r2.body);
    expect("same reference", r1.body.request_id === r2.body.request_id, [r1.body.request_id, r2.body.request_id]);
    expect("duplicate message does not claim a new booking", /already have this request/i.test(r2.body.message_for_customer || ""), r2.body.message_for_customer);
    expect("records 0 -> 1", before === 0 && after === 1, { before, after });
  });

  await scenario("3b. Same request, new key / no key / different casing", async ({ expect, evidence }) => {
    const b = valid("s3b");
    const r1 = await call("POST", "/requests", { body: b, headers: { "Idempotency-Key": `${runId}-s3b-1` } });
    const r2 = await call("POST", "/requests", { body: { ...b, email: b.email.toUpperCase(), phone: "415-555-0100" }, headers: { "Idempotency-Key": `${runId}-s3b-2` } });
    const r3 = await call("POST", "/requests", { body: b });
    const after = await count("Email", b.email);
    evidence.push({ first: r1, newKeyUppercaseEmail: r2, noKey: r3, after });
    expect("first created", r1.body.status === "created", r1.body);
    expect("new key + uppercase email -> duplicate", r2.body.status === "duplicate" && r2.body.request_id === r1.body.request_id, r2.body);
    expect("no key -> duplicate", r3.body.status === "duplicate" && r3.body.request_id === r1.body.request_id, r3.body);
    expect("exactly 1 record", after === 1, after);
  });

  await scenario("3c. Idempotency-Key reused for a different request", async ({ expect, evidence }) => {
    const a = valid("s3c-a");
    const b = valid("s3c-b", { service_id: "deep-clean" });
    const r1 = await call("POST", "/requests", { body: a, headers: { "Idempotency-Key": `${runId}-s3c` } });
    const r2 = await call("POST", "/requests", { body: b, headers: { "Idempotency-Key": `${runId}-s3c` } });
    const ca = await count("Email", a.email);
    const cb = await count("Email", b.email);
    evidence.push({ first: r1, reusedKeyDifferentBody: r2, recordsA: ca, recordsB: cb });
    expect("first created", r1.status === 201, r1.body);
    expect("reuse -> 409 conflict", r2.status === 409 && r2.body.status === "conflict", r2.body);
    expect("A has 1 record, B has 0", ca === 1 && cb === 0, { ca, cb });
  });

  await scenario("3d. Burst of 20 concurrent identical submissions", async ({ expect, evidence }) => {
    const b = valid("s3d", { service_id: "hvac-tune-up" });
    const before = await count("Email", b.email);
    const rs = await Promise.all(Array.from({ length: 20 }, (_, i) =>
      call("POST", "/requests", { body: b, headers: i % 2 ? { "Idempotency-Key": `${runId}-s3d` } : {} })));
    const after = await count("Email", b.email);
    const tally = rs.reduce((m, r) => ((m[`${r.status} ${r.body.status}`] = (m[`${r.status} ${r.body.status}`] || 0) + 1), m), {});
    const ids = new Set(rs.map((r) => r.body.request_id));
    evidence.push({ sent: b, tally, distinctRequestIds: [...ids], before, after });
    expect("exactly one 201 created", rs.filter((r) => r.body.status === "created").length === 1, tally);
    expect("all others duplicate or pending (never created, never an error)", rs.every((r) => ["created", "duplicate", "pending"].includes(r.body.status)), tally);
    expect("everyone got the same reference", ids.size === 1, [...ids]);
    expect("records 0 -> 1", before === 0 && after === 1, { before, after });
  });

  // 4. Unavailable downstream + recovery ---------------------------------------------------
  await scenario("4. Downstream unavailable, then recovery", async ({ expect, evidence }) => {
    const b = valid("s4", { service_id: "electrical-check" });
    const before = await count("Email", b.email);
    const down = await setDown(true);
    const r1 = await call("POST", "/requests", { body: b, headers: { "Idempotency-Key": `${runId}-s4` } });
    const duringCount1 = await count("Email", b.email);
    const r2 = await call("POST", "/requests", { body: b, headers: { "Idempotency-Key": `${runId}-s4` } });
    const duringCount2 = await count("Email", b.email);
    const ledgerDown = await call("GET", `/requests/${r1.body.request_id}`);
    const up = await setDown(false);
    const r3 = await call("POST", "/requests", { body: b, headers: { "Idempotency-Key": `${runId}-s4` } });
    const afterRecovery = await count("Email", b.email);
    const r4 = await call("POST", "/requests", { body: b, headers: { "Idempotency-Key": `${runId}-s4` } });
    const flush = await call("POST", "/admin/flush-queue");
    const finalCount = await count("Email", b.email);
    evidence.push({ sent: b, downMode: down.body, whileDown: r1, retryWhileDown: r2, duringCount1, duringCount2,
      ledgerWhileDown: ledgerDown.body, upMode: up.body, retryAfterRecovery: r3, afterRecovery, laterRetry: r4, flush: flush.body, finalCount, before });
    expect("while down: HTTP 503", r1.status === 503 && r2.status === 503, [r1.status, r2.status]);
    expect("while down: status queued, never created", r1.body.status === "queued" && r2.body.status === "queued", [r1.body.status, r2.body.status]);
    expect("while down: Retry-After header (retryable)", r1.retryAfter === "60", r1.retryAfter);
    expect("while down: message says NOT confirmed", /NOT yet confirmed/.test(r1.body.message_for_customer || ""), r1.body.message_for_customer);
    expect("while down: no record written (0, 0)", before === 0 && duringCount1 === 0 && duringCount2 === 0, { before, duringCount1, duringCount2 });
    expect("ledger shows queued", ledgerDown.body?.status === "queued", ledgerDown.body);
    expect("after recovery: retry -> 201 created", r3.status === 201 && r3.body.status === "created", r3.body);
    expect("after recovery: exactly 1 record", afterRecovery === 1, afterRecovery);
    expect("later retry -> duplicate", r4.body.status === "duplicate", r4.body);
    expect("flush has nothing left for this request", !(r1.body.request_id in (flush.body.results || {})), flush.body);
    expect("final records = 1", finalCount === 1, finalCount);
  });

  // 5. Edge cases (all must be rejected, nothing written) -----------------------------------
  const long = (n) => "x".repeat(n);
  const edge = [
    ["invalid email", valid("e1", { email: "not-an-email" }), 422, "email"],
    ["empty strings everywhere", { service_id: "", name: "", email: "", phone: "", preferred_time: "" }, 422, "service_id"],
    ["whitespace-only name", valid("e3", { name: "   " }), 422, "name"],
    ["extra unexpected field", valid("e4", { coupon: "FREE" }), 422, "body"],
    ["very long name (10,000 chars)", valid("e5", { name: long(10000) }), 422, "name"],
    ["very long notes (100,000 chars)", valid("e6", { notes: long(100000) }), 422, "notes"],
    ["very long email (300 chars)", valid("e7", { email: `${long(290)}@example.com` }), 422, "email"],
    ["preferred time in the past", valid("e8", { preferred_time: "2020-01-01T10:00:00-08:00" }), 422, "preferred_time"],
    ["preferred time outside business hours", valid("e9", { preferred_time: slot(3, 22) }), 422, "preferred_time"],
    ["unknown service", valid("e10", { service_id: "roof-replacement" }), 422, "service_id"],
    ["name is a number, not text", valid("e11", { name: 12345 }), 422, "name"],
    ["email is a list, not text", valid("e12", { email: ["a@example.com"] }), 422, "email"],
    ["phone is too short", valid("e13", { phone: "123" }), 422, "phone"],
  ];
  for (const [label, body, want, field] of edge) {
    await scenario(`5. Edge: ${label}`, async ({ expect, evidence }) => {
      const probe = typeof body.email === "string" && body.email.includes("@") ? body.email : null;
      const before = probe ? await count("Email", probe) : null;
      const r = await call("POST", "/requests", { body });
      const after = probe ? await count("Email", probe) : null;
      const shown = JSON.stringify(body).length > 300 ? { ...body, name: String(body.name).slice(0, 20) + "…", notes: String(body.notes ?? "").slice(0, 20) + "…", email: String(body.email).slice(0, 40) } : body;
      evidence.push({ sent: shown, response: r, before, after });
      expect(`HTTP ${want}`, r.status === want, r.status);
      expect(`error names field "${field}"`, (r.body.errors || []).some((e) => e.field === field), r.body.errors);
      if (probe) expect("no record (0 -> 0)", before === 0 && after === 0, { before, after });
    });
  }

  const raw = [
    ["malformed JSON", "{bad json", 422],
    ["JSON array instead of object", "[1,2,3]", 422],
    ["empty body", "", 422],
  ];
  for (const [label, body, want] of raw) {
    await scenario(`5. Edge: ${label}`, async ({ expect, evidence }) => {
      const r = await call("POST", "/requests", { raw: body });
      evidence.push({ sentRaw: body, response: r });
      expect(`HTTP ${want}`, r.status === want, r.status);
      expect("clear error, no stack trace", r.body?.status === "invalid" && !/Traceback/.test(JSON.stringify(r.body)), r.body);
    });
  }

  await scenario("5. Edge: very long Idempotency-Key (500 chars)", async ({ expect, evidence }) => {
    const b = valid("e14");
    const r = await call("POST", "/requests", { body: b, headers: { "Idempotency-Key": long(500) } });
    const after = await count("Email", b.email);
    evidence.push({ response: r, after });
    expect("HTTP 422", r.status === 422, r.status);
    expect("no record", after === 0, after);
  });

  await scenario("5. Edge: missing or wrong API key", async ({ expect, evidence }) => {
    const b = valid("e15");
    const r1 = await fetch(baseUrl + "/requests", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(b) });
    const r2 = await fetch(baseUrl + "/requests", { method: "POST", headers: { "Content-Type": "application/json", "X-API-Key": "wrong" }, body: JSON.stringify(b) });
    const after = await count("Email", b.email);
    evidence.push({ noKey: r1.status, wrongKey: r2.status, after });
    expect("both 401", r1.status === 401 && r2.status === 401, [r1.status, r2.status]);
    expect("no record", after === 0, after);
  });

  await scenario("5. Edge: unicode name is accepted (positive control)", async ({ expect, evidence }) => {
    const b = valid("e16", { name: "José Müller-Ødegård", service_id: "handyman-hour" });
    const r = await call("POST", "/requests", { body: b });
    const after = await count("Email", b.email);
    evidence.push({ sent: b, response: r, after });
    expect("201 created", r.status === 201, r.body);
    expect("exactly 1 record", after === 1, after);
  });

  await setDown(false);
  const passed = results.filter((r) => r.pass).length;
  return { runId, baseUrl, passed, failed: results.length - passed, total: results.length, results };
}

// CLI: node tests/e2e/e2e.mjs <baseUrl>   (reads API_KEY from the environment)
if (typeof process !== "undefined" && process.argv?.[1]?.endsWith("e2e.mjs")) {
  const baseUrl = process.argv[2] || process.env.BASE_URL;
  const report = await runSuite({ baseUrl, apiKey: process.env.API_KEY });
  for (const r of report.results) {
    console.log(`${r.pass ? "PASS" : "FAIL"}  ${r.name}`);
    for (const c of r.checks.filter((c) => !c.pass)) console.log(`      x ${c.label}: ${JSON.stringify(c.detail)}`);
  }
  console.log(`\n${report.passed}/${report.total} scenarios passed (run ${report.runId})`);
  process.exitCode = report.failed ? 1 : 0;
}

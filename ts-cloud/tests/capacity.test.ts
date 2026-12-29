import assert from "node:assert/strict";
import { test, type TestContext } from "node:test";
import timers from "node:timers/promises";

import { CelestoApiError, CelestoNetworkError, Computer } from "../src/index";

function clock(t: TestContext, oversleep = 0) {
  const delays: number[] = [];
  let now = 0;
  t.mock.method(performance, "now", () => now);
  t.mock.method(Date, "now", () => now);
  t.mock.method(Math, "random", () => 0.5);
  t.mock.method(timers, "setTimeout", async (delay: number) => {
    delays.push(delay);
    now += delay + oversleep;
  });
  return delays;
}

function stub(respond: (attempt: number) => Response) {
  const calls: RequestInit[] = [];
  const fetch: typeof globalThis.fetch = async (url, init) => {
    assert.equal(url, "https://api.example.test/v1/computers");
    assert.equal(init?.method, "POST");
    calls.push(init!);
    return respond(calls.length);
  };
  return {
    calls,
    config: { baseUrl: "https://api.example.test", token: "test", organizationId: "org", fetch },
  };
}

function refusal(attempt: number, retryAfter?: string) {
  const headers = new Headers({ "x-request-id": String(attempt) });
  if (retryAfter) headers.set("retry-after", retryAfter);
  return Response.json({ detail: { error_code: "capacity_unavailable" } }, { status: 503, headers });
}

for (const idempotencyKey of [undefined, "explicit-key"]) {
  test("capacity retries preserve the body, workspace and " + (idempotencyKey ?? "generated key"), async t => {
    const delays = clock(t);
    const params = { sizeId: "micro", idempotencyKey };
    const { calls, config } = stub(attempt => {
      params.sizeId = "large";
      if (attempt === 1) return refusal(attempt, "2");
      if (attempt === 2) return refusal(attempt, "Thu, 01 Jan 1970 00:00:05 GMT");
      return Response.json({ id: "one", status: "running" }, { status: 201 });
    });
    const computer = await Computer.create(params, config);
    assert.equal(computer.id, "one");
    assert.deepEqual(delays, [2000, 3000]);
    assert.equal(calls.length, 3);
    const key = new Headers(calls[0]!.headers).get("idempotency-key");
    assert.ok(key);
    if (idempotencyKey) assert.equal(key, idempotencyKey);
    for (const call of calls) {
      const headers = new Headers(call.headers);
      assert.equal(headers.get("idempotency-key"), key);
      assert.equal(headers.get("x-current-organization"), "org");
      assert.equal(call.body, JSON.stringify({ size_id: "micro" }));
    }
  });
}

for (const [name, budget, timeout, retryAfter, expected] of [
  ["default budget", undefined, undefined, "invalid", [750, 1500, 3000, 6000, 6000, 6000, 6000]],
  ["custom budget", 2000, undefined, undefined, [750]],
  ["caller deadline", undefined, 2000, undefined, [750]],
  ["disabled retries", 0, undefined, undefined, []],
  ["long Retry-After", undefined, undefined, "31", []],
] as const) {
  test("returns the last capacity error for " + name, async t => {
    const delays = clock(t);
    const { calls, config } = stub(attempt => refusal(attempt, retryAfter));
    await assert.rejects(
      Computer.create({ capacityRetryTimeoutMs: budget }, { ...config, timeoutMs: timeout }),
      (error: unknown) => error instanceof CelestoApiError && error.status === 503 &&
        error.requestId === String(expected.length + 1),
    );
    assert.deepEqual(delays, expected);
    assert.equal(calls.length, expected.length + 1);
  });
}

test("asctime Retry-After dates use UTC even outside the UTC timezone", async t => {
  const original = process.env.TZ;
  t.after(() => {
    if (original === undefined) delete process.env.TZ;
    else process.env.TZ = original;
  });
  process.env.TZ = "Asia/Kolkata";
  const delays = clock(t);
  const { calls, config } = stub(attempt =>
    refusal(attempt, attempt === 1 ? "Thu Jan  1 00:00:05 1970" : "60"),
  );
  await assert.rejects(Computer.create({}, config), { requestId: "2" });
  assert.deepEqual(delays, [5000]);
  assert.equal(calls.length, 2);
});

test("a late wakeup never starts a request after the deadline", async t => {
  const delays = clock(t, 500);
  const { calls, config } = stub(attempt => refusal(attempt));
  await assert.rejects(Computer.create({}, { ...config, timeoutMs: 1000 }), { requestId: "1" });
  assert.deepEqual(delays, [750]);
  assert.equal(calls.length, 1);
});

test("invalid retry budgets fail before sending a request", async () => {
  const { calls, config } = stub(attempt => refusal(attempt));
  for (const capacityRetryTimeoutMs of [-1, NaN, Infinity]) {
    await assert.rejects(Computer.create({ capacityRetryTimeoutMs }, config), /capacityRetryTimeoutMs/);
  }
  assert.equal(calls.length, 0);
});

test("other statuses and unrelated 503s fail immediately", async t => {
  const delays = clock(t);
  for (const [status, code] of [
    [402, "capacity_unavailable"], [403, "capacity_unavailable"], [422, "capacity_unavailable"],
    [429, "capacity_unavailable"], [500, "capacity_unavailable"], [503, "organization_busy"],
    [503, "placement_busy"], [503, undefined],
  ] as const) {
    const { calls, config } = stub(() => Response.json({ detail: { error_code: code } }, { status }));
    await assert.rejects(Computer.create({}, config), { name: "CelestoApiError", status });
    assert.equal(calls.length, 1);
  }
  assert.deepEqual(delays, []);
});

test("transport failure after a capacity refusal stops retries", async t => {
  const delays = clock(t);
  const { calls, config } = stub(attempt => {
    if (attempt === 1) return refusal(attempt);
    throw new Error("lost response");
  });
  await assert.rejects(Computer.create({}, config), CelestoNetworkError);
  assert.equal(calls.length, 2);
  assert.deepEqual(delays, [750]);
});

test("aborting during backoff stops the pending retry", async t => {
  const controller = new AbortController();
  const sleep = timers.setTimeout;
  t.mock.method(timers, "setTimeout", (...args: Parameters<typeof sleep>) => {
    const waiting = sleep(...args);
    controller.abort(new Error("cancelled"));
    return waiting;
  });
  const { calls, config } = stub(attempt => refusal(attempt));
  const params = { signal: controller.signal };
  await assert.rejects(Computer.create(params, config), /cancelled/);
  await assert.rejects(Computer.create(params, config), /cancelled/);
  assert.equal(calls.length, 1);
});

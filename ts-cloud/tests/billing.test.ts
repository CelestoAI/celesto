import assert from "node:assert/strict";
import { it } from "node:test";
import { Billing, CelestoApiError, CelestoError } from "../src/index";

it("reads exact prepaid credit and automatic purchases for the selected workspace", async () => {
  const fetch: typeof globalThis.fetch = async (input, init) => {
    assert.equal(init?.method, "GET");
    const headers = new Headers(init.headers);
    assert.equal(headers.get("Authorization"), "Bearer test-key");
    assert.equal(headers.get("X-Current-Organization"), "workspace");
    if (input === "https://api.celesto.ai/v1/billing/usage-overview") {
      return Response.json({
        available: true, state: "paid", prepaid_credit_remaining_usd: "12.345678901234567891",
      });
    }
    assert.equal(input, "https://api.celesto.ai/v1/billing/usage-auto-topup");
    return Response.json({
      enabled: true, threshold_usd: "10", amount_usd: "25", monthly_limit_usd: "250",
      month_charged_usd: "250", monthly_limit_reached: true, payment_method_label: "private",
    });
  };
  const config = { apiKey: "test-key", organizationId: "workspace", fetch };
  assert.equal((await Billing.balance(config)).prepaidCreditRemainingUsd, "12.345678901234567891");
  assert.deepEqual(await Billing.autoTopup(config), {
    enabled: true, thresholdUsd: "10", amountUsd: "25", monthlyLimitUsd: "250",
    monthChargedUsd: "250", monthlyLimitReached: true, pausedReason: null,
  });
});

it("fetches rates without credentials", async () => {
  const rates = await Billing.rates({
    apiKey: "test-key",
    fetch: async (input, init) => {
      assert.equal(input, "https://api.celesto.ai/v1/billing/sizes");
      assert.equal(init?.method, "GET");
      assert.equal(new Headers(init.headers).has("Authorization"), false);
      return Response.json([{ id: "micro", hourly_rate_usd: "0.015" }]);
    },
  });
  assert.deepEqual(rates, [{ id: "micro", hourlyRateUsd: "0.015" }]);
});

it("distinguishes missing credit from errors", async () => {
  const config = { apiKey: "test-key" };
  const balance = await Billing.balance({
    ...config, fetch: async () => Response.json({ available: false, state: "none" }),
  });
  assert.equal(balance.prepaidCreditRemainingUsd, null);
  await assert.rejects(Billing.rates({ fetch: async () => Response.json([]) }), CelestoError);
  await assert.rejects(Billing.autoTopup({
    ...config, fetch: async () => Response.json({}, { status: 403 }),
  }), CelestoApiError);
});

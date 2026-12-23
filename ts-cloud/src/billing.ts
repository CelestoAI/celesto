import { resolveClientConfig, resolvePublicBaseUrl } from "./core/auth";
import { buildRequestContext, ClientConfig } from "./core/config";
import { CelestoError } from "./core/errors";
import { request } from "./core/http";

export interface Balance {
  available: boolean;
  state: string;
  /** Exact USD after recorded usage. Null when there is no prepaid balance to report. */
  prepaidCreditRemainingUsd: string | null;
}

export interface Rate {
  id: string;
  hourlyRateUsd: string;
}

/** The monthly limit and total cover automatic purchases only, by UTC calendar month. */
export interface AutoTopup {
  enabled: boolean;
  thresholdUsd: string;
  amountUsd: string;
  monthlyLimitUsd: string;
  monthChargedUsd: string;
  monthlyLimitReached: boolean;
  pausedReason: string | null;
}

function invalid(): never {
  throw new CelestoError("Celesto returned invalid billing data. Retry the request.");
}

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) invalid();
  return value as Record<string, unknown>;
}

function usd(value: unknown): string {
  if (typeof value !== "string" || !/^\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?$/.test(value)) invalid();
  return value;
}

async function readWorkspace(path: string, config?: ClientConfig) {
  const context = buildRequestContext(await resolveClientConfig(config));
  return record(await request(context, { method: "GET", path }));
}

/** Read-only Cloud billing checks. No check reserves future runtime. */
export class Billing {
  static async balance(config?: ClientConfig): Promise<Balance> {
    const data = await readWorkspace("/v1/billing/usage-overview", config);
    if (typeof data.available !== "boolean" || typeof data.state !== "string") invalid();
    return {
      available: data.available,
      state: data.state,
      prepaidCreditRemainingUsd: data.prepaid_credit_remaining_usd == null
        ? null : usd(data.prepaid_credit_remaining_usd),
    };
  }

  /** Public rates for new runners and computers. Credentials are omitted. */
  static async rates(config: ClientConfig = {}): Promise<Rate[]> {
    const { fetch, timeoutMs, userAgent } = config;
    const baseUrl = await resolvePublicBaseUrl(config);
    const context = buildRequestContext({ fetch, baseUrl, timeoutMs, userAgent });
    const data = await request<unknown>(context, { method: "GET", path: "/v1/billing/sizes" });
    if (!Array.isArray(data) || !data.length) invalid();
    return data.map((item) => {
      const rate = record(item);
      if (typeof rate.id !== "string" || !/^[a-z0-9_-]+$/.test(rate.id)) invalid();
      return { id: rate.id, hourlyRateUsd: usd(rate.hourly_rate_usd) };
    });
  }

  static async autoTopup(config?: ClientConfig): Promise<AutoTopup> {
    const data = await readWorkspace("/v1/billing/usage-auto-topup", config);
    if (typeof data.enabled !== "boolean" || typeof data.monthly_limit_reached !== "boolean"
        || (data.paused_reason != null && typeof data.paused_reason !== "string")) invalid();
    return {
      enabled: data.enabled,
      thresholdUsd: usd(data.threshold_usd),
      amountUsd: usd(data.amount_usd),
      monthlyLimitUsd: usd(data.monthly_limit_usd),
      monthChargedUsd: usd(data.month_charged_usd),
      monthlyLimitReached: data.monthly_limit_reached,
      pausedReason: data.paused_reason ?? null,
    };
  }
}

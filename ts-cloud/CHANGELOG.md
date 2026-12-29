# Cloud TypeScript SDK changelog

## Unreleased

## 0.1.9

- `Computer.create()` now retries when no host has room for the requested size (HTTP 503 `capacity_unavailable`). The retry window defaults to 30 seconds. Use `capacityRetryTimeoutMs` to shorten or extend it, or set it to `0` to disable retries. Retries reuse the same request and idempotency key, respect `Retry-After`, and share the configured `timeoutMs`. Pass an `AbortSignal` as `signal` to cancel.

## 0.1.8

- Read prepaid credit, hourly rates and automatic top-up settings with `Billing.balance()`, `Billing.rates()` and `Billing.autoTopup()`.

## 0.1.7

- Moved the Cloud TypeScript SDK into the Celesto repository. The npm package
  name and the import paths for computers are unchanged. Imported from
  [`CelestoAI/sdk` at `1ab90c7`](https://github.com/CelestoAI/sdk/tree/1ab90c7fa0d845800c5e93a5a43ef163661e3f5b/ts).
- Removed `GatekeeperClient` and `@celestoai/sdk/gatekeeper`. The Cloud API no
  longer offers Gatekeeper or its delegated Google Drive access.
- Removed `ManagedAgentsClient` and `@celestoai/sdk/agents`. The Cloud API no
  longer serves managed agents, runs, sessions, or their settings.
- `Computer.create()` now sends the required `Idempotency-Key`. Pass
  `idempotencyKey` to reuse a key on retry.
- Use `sizeId` instead of CPU, memory, or disk overrides, which are now
  rejected before the request. The SDK also rejects unknown create options.
- `runStream()` and `execStream()` yield buffered output and an exit event
  after `/exec` completes. They no longer call the unavailable `/exec/stream`
  endpoint. Aborting stops the HTTP request, not necessarily the remote command.
- The computer SDK reads logins saved by `celesto auth login` and keeps each
  saved key on its original API URL.
- Requests honor their configured deadline even when a caller also supplies
  an abort signal.
- Published separate TypeScript declarations for ESM and CommonJS consumers.
- Added `lost` to the computer status type and list filter.

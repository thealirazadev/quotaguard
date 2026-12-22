# Changelog

## Unreleased

### Added
- Per-plan Redis-down policy (fail open or fail closed), and Redis status in `/health`.
- Usage report endpoint, plus `usage` and `rollup` CLI commands.
- Latency smoke test for the check path.

### Fixed
- A webhook receiver can no longer stall delivery: only the status of its reply is used, and
  at most 64 KB of the reply body is read, within `WEBHOOK_TIMEOUT_SECONDS`. The body was read
  whole, and the timeout applies to each read, so a reply sent a byte at a time held the one
  delivery loop (and every other plan's webhooks) indefinitely, and an endless body filled
  memory.
- The check that crosses a key's soft quota threshold no longer waits for the SQLite outbox
  insert before answering. The insert runs in the background, and the rollup's reconcile
  re-queues a warning that is lost (for example in a crash).
- Settings refuse an admin token, service token or webhook secret still set to its
  `replace-with-...` placeholder from `.env.example`, so an unedited copy no longer starts a
  server whose admin token is published in the repository.
- After a sustained limit is lowered below the requests a window already holds, a deny's
  `Retry-After` and the sustained `reset` name the expiry that actually frees a slot, not the
  oldest request's, which sent clients back into another deny.
- A rollup run reads only the rollup and webhook rows for the months it syncs, instead of
  every month a key ever had: with 2,000 keys and three years of history a steady-state run
  went from 7.8 s to 1.3 s.
- `quotaguard rollup run` exits 2 with an error when the run fails to write to the database,
  instead of printing `rollup complete` and exiting 0.
- A `cost` above the key's burst capacity or monthly quota is refused with
  `reason: "cost_exceeds_limit"` and no `Retry-After`, instead of a retry hint that never succeeds.
- The check path's Redis client is pinned to zero retries, so a timeout can never charge a check
  twice; the timeout behaviour per Redis-down policy is documented.
- Webhook delivery skips outbox rows whose plan no longer has a `webhook_url` and sends due rows
  oldest first, so undeliverable rows can no longer fill every batch; `webhook.exhausted` is
  logged at ERROR as documented.
- Usage no longer duplicates the current month or soft-threshold flags from the outbox.
- Webhook delivery and rollups run off the event loop.
- Rollup restore and unlock scripts run on the sync Redis client.
- `webhook.exhausted` is logged once instead of on every delivery pass.
- Upgraded FastAPI, Starlette, Black, and certifi to resolve security advisories.

## 0.1.0

Plans and API keys, an atomic Redis check endpoint with burst, sustained, and monthly quota
layers, signed webhooks, idempotent rollups to SQLite, and an admin API and CLI.

---
title: The sweep redelivers a recovery or cleared notice notifier accepted and did not deliver (#175)
date: 2026-12-09
status: built — awaiting PR and merge
---

# Redeliver an accepted, undelivered check-in notice

Spec: [2026-12-08-resend-checkin-notices-design § Addendum 2026-12-09](../specs/2026-12-08-resend-checkin-notices-design.md#addendum-2026-12-09-redeliver-an-accepted-undelivered-notice-175) (R11–R16). Issue: [#175](https://github.com/CannObserv/status/issues/175), epic [#71](https://github.com/CannObserv/status/issues/71).

## Problem

Suppose notifier accepts a recovery or cleared notice and the dispatch comes back `failed` or `partial`. Nothing retries it, so it holds `notifier-reachable` down for up to 24 h. #10 already redelivers missing alerts; the check-in's keyed notices have no such path.

## Approach

Add a nullable `monitor_events.redeliver_at`, plus a partial index on `at` where it is set.

- **Seed it at every write that records `failed`/`partial`:** the route's `_notice_event`, `_resend`, and each redelivery. The value comes from one helper on `Delivery`, which `_record_delivery` (#10) also uses.
- **The new step:** a sweep step after `_resend_notices` redelivers each latest recovery or cleared notice whose `redeliver_at` is due, inside the shared 45 s window. It writes the answer through a guarded Core `UPDATE`, and ends on 409, 404 or moved-on.
- **Expiry:** `_expire_copies` widens to null `redeliver_at` past `NOTICE_WINDOW`.
- **Report:** a new `SweepReport.redelivered_notices` goes in the journal line and the ping body.

## Tradeoffs / alternatives

- **The sweep seeds `redeliver_at` on first sight.** Rejected (R12): null would have to mean both "unseeded" and "ended".
- **No column; `GET /dispatch/{id}` each pass.** Rejected (R11): an extra call per notice per pass, and nothing to record a 409.
- **Redelivering reports.** Rejected (R14): #28 owns failed reports, and a partial one counts as heard.

## Steps

1. **Model and migration.** Add the `redeliver_at` column and the `ix_monitor_events_redeliver` partial index. The migration goes on head `4c1e9a7d2b60`, expand-only, not `CONCURRENTLY`, mirroring `4c1e9a7d2b60`. The model docstring and the `dispatch_status` comment name the second in-place update.
   - Tests: the model and migration tests that already pin columns and indexes.
   - Verified by: `alembic upgrade head` on `status_test` through the suite, and `alembic check`.
2. **`Delivery.redeliver_at(now)`** in `alerting.py`: `None` when delivered, else `redelivery_due(*latest_attempt or (1, now))`. `_record_delivery` uses it.
   - Tests: unit tests in `tests/core/test_alerting.py`, red first. The existing #10 tests stay green.
3. **Route seeding.** `_send` returns the `Delivery`, and the caller reshapes it into `DispatchOut` for the response. `_notice_event` sets `redeliver_at` for recovery and cleared only, never a report.
   - Tests: API tests for a `failed` recovery, a `partial` cleared notice, a `succeeded` one (null), a `failed` report (null), and `not_accepted` (null). The response body must be unchanged; the contract test stays green.
4. **Resend seeding.** `_resend`'s `UPDATE` also sets `redeliver_at`, and the in-memory notice follows.
   - Test: a #169 replay that comes back `failed` is seeded. When its newest attempt is old, it is redelivered in the same pass.
5. **The sweep step.** `_CheckinNotice` gains `dispatch_id` and `redeliver_at`. Add `_redeliver_notices` / `_redeliver_notice`: due = a recovery or cleared notice with a dispatch id and `redeliver_at <= now`, ordered by `(redeliver_at, recovery first)`.
   - It ends a notice that has moved on, checks the window before each call, and then calls `alerter.redeliver`.
   - On a 409 it nulls `redeliver_at` and records `capped`. On a 404 it nulls and logs. On any other refusal, or unreachable, it logs only.
   - On an answer, its guarded `UPDATE` sets `dispatch_status` and `redeliver_at`.
   - Tests: the brief's 13 cases, through the respx `notifier`/`alerter` fixtures.
6. **Expiry and report.** `_expire_copies` nulls `redeliver_at` past the window. `SweepReport.redelivered_notices` goes into the journal line in `scripts/sweep_monitors.py` and the ping body in `heartbeat.py`.
   - Tests: `tests/core/test_heartbeat.py`, the sweep-script test, and an expiry test.
7. **Docs.**
   - the `sweep.py` module and `sweep_monitors` docstrings;
   - `docs/reference/monitors.md` (`:112`, `:117-127`, `:148`, `:157`; the last two since moved to `docs/WATCHING.md` by the context curation);
   - the AGENTS.md `sweep.py` row.
8. **Dev-only migration rehearsal** against `status_dev`: upgrade, downgrade, upgrade. Then the full gate: `uv run pytest`, ruff, `pre-commit`.

## Open questions / risks

- **Whether to touch the dev units.** The dev rehearsal runs alembic against `status_dev` while the dev units still run the old release. Expand-only means the old release ignores the column. I won't touch the units.
- **Two writers on one row.** `_resend` and `_redeliver_notice` can both write the same row in one pass: a replay, then the same-pass redelivery. They run in that order, so the in-memory notice carries `dispatch_id` and the guard matches.

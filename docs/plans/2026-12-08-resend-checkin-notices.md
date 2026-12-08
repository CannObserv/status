---
title: The sweep resends a recovery or cleared notice notifier never took (#169)
date: 2026-12-08
status: built — awaiting PR and merge
---

# Resend a check-in notice notifier never took

Spec: [2026-12-08-resend-checkin-notices-design](../specs/2026-12-08-resend-checkin-notices-design.md) (R1–R10). Issue: [#169](https://github.com/CannObserv/status/issues/169), epic [#71](https://github.com/CannObserv/status/issues/71).

## Problem

A recovery or cleared notice that notifier didn't answer within the check-in's 8 s budget is recorded `not_accepted`. It then holds `notifier-reachable` on `/fail` for 24 h, even when notifier delivered it (2026-12-05). The sweep can't resend it, because neither the key nor the notice is stored.

## Approach

As the spec decides:

- Store the key and a copy of the notice on the event. The copy is kept only while the event is `not_accepted`.
- The sweep resends each latest keyed `not_accepted` recovery or cleared notice under its key:
  - after the redeliveries, within their 45 s window, each resend capped at 8 s;
  - only while the monitor hasn't moved on.
- It records notifier's answer on the same row with guarded Core `UPDATE`s, before the undelivered report is built.
- It expires every stored copy older than 24 h.

TDD throughout: each step starts with failing tests. Tests reach notifier only through the `notifier`/`alerter` respx fixtures.

## Tradeoffs / alternatives

Settled in the spec (§ Approaches): rebuilding the notice from the key (B), four columns (C), and a notifier lookup by key were all rejected. The plan adds no new choices. Helper names and the budget constant are left to the build.

## Steps

1. **Schema.** `MonitorEvent` gains:
   - `idempotency_key: str | None`;
   - `notice: dict | None` (JSONB);
   - a partial index `ix_monitor_events_notice_copy` on `(at)` `WHERE notice IS NOT NULL`.

   Add an expand-only Alembic revision on `83d7ac98f78d`, with a downgrade that drops all three.
   - *Tests:* `tests/core/test_monitor_models.py` (columns and index exist, nullable).
   - *Done when:* `alembic upgrade head` and `alembic check` are clean on `status_test`.
2. **The check-in stores them.** `_notice_event` takes `key` and `notice`. For recovery and cleared, the key goes on every owed event, and the notice only on `not_accepted`. A report gets neither, and a no-channel event (null status) gets neither.
   - *Tests:* `tests/api/test_monitors_route.py`. Cover: a recovery and a cleared that time out (key and notice stored, equal to what was sent); delivered (key only); report (neither); no channels (neither); no alerter (key and notice).
   - The response and contract tests stay unchanged and green.
3. **Split the report query.** `_undelivered_notices` becomes a candidate query plus a pure report builder. The query also returns `id`, `kind`, `at`, `idempotency_key` and `notice`.
   - *Done when:* the existing `TestTheUndeliveredNotice` tests are green without edits. This step is a refactor only.
4. **Resend** (`_resend_notices`, R1, R2, R6–R8). Runs when `notifier_ok`, after `_redeliver_due`, with the same `started`/`REDELIVERY_WINDOW`, oldest `at` first, recovery before cleared at the same `at`. New `TestTheResentNotice` in `tests/core/test_sweep.py`:
   - **replay:** respx returns an existing dispatch. Its id and status are on the row, the notice is null, the notice is gone from `undelivered_notices` in the same pass, and the request carried the stored key and body;
   - **never landed:** a fresh dispatch is recorded the same way;
   - **landed but failed/partial on replay:** recorded, and still reported (R4);
   - **refusal:** a 4xx, and also no channels left. Ends the resend (notice null, still `not_accepted`, reported); no send on the next pass;
   - **unreachable or over budget:** nothing written; resent on the next pass;
   - **pass dies between resend and commit:** roll back, run the pass again; same key, replay recorded;
   - **moved on:** a recovery with the monitor `missing`, or a cleared with `fault_since` set, ends without a send;
   - **never resent:** superseded by a later notice of the same kind; outside the window; monitor disabled; notifier not ok; legacy row with no notice; report kind;
   - **window spent:** the rest are deferred and logged;
   - **monitor deleted between the read and the write:** the guarded UPDATE is a no-op, and the pass completes.
5. **Expire copies** (R10). Every pass nulls `notice` where `at <= now - NOTICE_WINDOW`, enabled monitor or not, and whether or not notifier answered.
   - *Tests:* an expired copy (superseded, disabled, or unresolved) is nulled; a copy inside the window is kept.
6. **Report it.** Add `SweepReport.resent` (monitor id → `{recovery|cleared: status|refused|ended}`), put it in the journal line (`scripts/sweep_monitors.py`), and add a `resent` count to the heartbeat success body (`src/core/heartbeat.py`).
   - *Tests:* `tests/test_sweep_monitors_script.py`, `tests/core/test_heartbeat.py`.
7. **Docs.** Update:
   - the sweep module docstring;
   - `MonitorEvent` docstrings: the in-place exception, the new columns, D9;
   - `docs/reference/monitors.md`: § the check-in's notices, the `notifier-reachable` row/bullets, "What is still open";
   - the AGENTS.md `sweep.py` row;
   - the spec's status, to accepted.
8. **Gate and dev rehearsal.**
   - Run `uv run pytest` (full, with coverage), `ruff check`/`format --check`, and `alembic check`.
   - Dev rehearsal from the worktree, with `DATABASE_URL="$DEV_DATABASE_URL"`:
     1. `alembic upgrade head`;
     2. confirm dev's *current* release still runs on the new schema: a `status-sweep-dev` pass succeeds and `:9001/health` answers;
     3. `downgrade 83d7ac98f78d`, then `upgrade head` again;
     4. leave `status_dev` at `83d7ac98f78d`, so the post-merge `deploy.sh` migrates it as usual (DEPLOYMENT.md § abandoned branch migrations).

   No production read or write.
9. **Hand-off (no shipping).** On #169:
   - corrections already posted;
   - `For #N:` notes;
   - skipped verification and accepted limitations;
   - the post-merge host steps (`deploy.sh`, dev then live, migration included).

   File the R4 follow-up issue on the epic. Then pause for the operator before shipping-work.

## Open questions / risks

- **Live verification depends on a real `not_accepted`**, about 1 in 112. After deploy, the evidence is the journal's `resent` field the next time one happens. It can't be forced on live without a production write.
- **The dev rehearsal touches `status_dev` and the dev sweep** that's already running. Upgrading the schema under the running dev release is the point of an expand-only check.
- **The mid-pass check-in race** (spec § Design) is accepted, not tested.

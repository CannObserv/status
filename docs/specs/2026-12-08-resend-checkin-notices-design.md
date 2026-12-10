# Resend a check-in notice notifier never took

**Status:** accepted (2026-12-08); amended 2026-12-09 by [§ Addendum: redeliver an accepted, undelivered notice](#addendum-2026-12-09-redeliver-an-accepted-undelivered-notice-175) (#175, R11–R16)
**Issue:** [#169](https://github.com/CannObserv/status/issues/169) (epic [#71](https://github.com/CannObserv/status/issues/71)). Brief: [#169 comment](https://github.com/CannObserv/status/issues/169#issuecomment-7521854055); review of it: [#169 comment](https://github.com/CannObserv/status/issues/169#issuecomment-7526213165).
**Amends:** the sweep's "resends none of them" (`src/core/sweep.py` docstring; [monitors.md § the check-in's notices](../reference/monitors.md)). The check-in contract (D6) and D9 hold.
**Plan:** [2026-12-08-resend-checkin-notices](../plans/2026-12-08-resend-checkin-notices.md)

## Problem

At 2026-12-05T09:36:08Z a check-in ended a fault on `co-power-map-desired-state`, and its *cleared* notice ran out of the check-in's 8 s budget (`REQUEST_BUDGET_SECONDS`). notifier wrote the dispatch about 3.9 s in, and both channels succeeded, but it answered after co-status had stopped waiting. The event was recorded `not_accepted` (#19), and every production pass then listed it in `undelivered_notices` (#8). That held `notifier-reachable` on `/fail` for 24 h (`NOTICE_WINDOW`), over a notice that had been delivered. Any real outage starting in that window raises no new alert, because the check is already down.

The slowness is notifier's (CannObserv/notifier#200). This spec covers co-status's half: one slow answer must not cost 24 h of red.

**Why the sweep can't resend today.** A recovery or cleared notice carries a deterministic key (`recovery_key`, `cleared_key`, `src/core/alerting.py:180-196`). But both are built from monitor fields the check-in then moves or nulls (`last_checkin_at`, `fault_since`). The notice's variables quote the silence or fault that just ended. The event row keeps only `kind`, `at`, `dispatch_id` and `dispatch_status`.

**What notifier does with a reused key** (CannObserv/notifier `65273aa`, `src/api/routes/dispatch.py:96-103`): it looks the key up first, before template validation, rendering and the channel ownership check. A key it already holds gets the stored dispatch back, as a 202, whatever the body says. Only request-schema validation comes before that lookup (`channel_ids` must have at least one entry). Keys are unique per tenant and never expire. So a resend under the original key:

- *if the first send landed*, is a cheap lookup that returns the real dispatch id and status;
- *if it never landed*, is the send, late.

**How rare.** 1 `not_accepted` among 112 keyed check-in notices since 2026-10-10. 0 recovery or cleared notices came back `failed` or `partial`. [Measured by the coordinator, prod, read-only; not re-measured here.]

## Goals

- A keyed recovery or cleared notice left `not_accepted` is resolved by the sweep without operator action: replayed, delivered late, or ended.
- `notifier-reachable` clears on its own, in the pass that resolves it.

## Non-goals

- **Reports.** They have no key, and their variables are the consumer's, which events never keep (D9). A report nobody heard is still resent by the fault's next `alert` check-in (#28 F4).
- **Accepted but undelivered** (`failed`/`partial` recovery or cleared, which has a dispatch id). `redeliver()` could retry it, as #10 does for missing alerts. It's a separate gap, with 0 cases so far. Out of scope; filed as a follow-up for the epic. *Taken up by #175: see the addendum.*
- **notifier's slowness.** CannObserv/notifier#200 covers it.
- **Any change to notifier.** No lookup-by-key endpoint: a keyed POST already is one.

## Anti-goals

- **Anything on the check-in path that can cost a consumer its heartbeat.** Resends run in the sweep only, after the pass's alerts.
- **A late notice that contradicts the monitor's present state.** For example, "recovered" arriving while the monitor is missing again.
- **A second delivery path.** Resends still go through `Alerter.send` → `/dispatch`.
- **A pass that overruns its unit.** `TimeoutStartSec=120` covers the pass, the pings and the API probe.

## Decisions

| # | Decision | Why |
|---|---|---|
| **R1** | **Resend every keyed `not_accepted` recovery or cleared notice.** Which failure caused it isn't recorded and doesn't matter. Candidates are a timeout, unreachable, the endpoint check failing or spending the budget, a cleared notice left ~0 s by a recovery before it, or the API having no notifier key. **A refusal on resend is final:** the notice stops being resent, stays `not_accepted`, and is reported until `NOTICE_WINDOW` ends, as today. A refusal is an `AlertRejected` (a 4xx or 3xx), or `NoDeliverableChannel` (the monitor has no channels left, or notifier recognises none). | Simpler than storing a reason, and a refused resend costs one request. A refusal is what makes a notice undeliverable, and it still pages through `notifier-reachable` until the window ends. *Operator's call, 2026-12-08.* |
| **R2** | **Resend every pass within `NOTICE_WINDOW` (24 h of the event's `at`), while still true.** A recovery is resent only while the monitor is not `missing`. A cleared notice is resent only while no fault is open (`fault_since` is null). Once the monitor has moved on, resending ends for good, as a refusal does. **Only the latest event of its kind per monitor** is resent: a later one supersedes it. These are the rows `_undelivered_notices` already picks out. | A replay is harmless at any age. Only a never-landed notice goes out late, and the wording says how long the silence or fault lasted, not when it ended. "While still true" keeps a late notice from contradicting the present. Each case listed under **Ends** below gives the reason a new fault or silence supersedes an older notice. *Operator's call, 2026-12-08.* |
| **R3** | **Record the answer on the original event row, in place.** Set `dispatch_id` and `dispatch_status` from notifier's record. This is a deliberate exception to `monitor_events` being append-only: the only one, stated in the model's docstring. | `_undelivered_notices` then clears it in the same pass. The owner's view (`_latest_notice`, #20) shows the true status at the original `at`. A new row would move `at` and read as a second notice. *Operator's call, 2026-12-08.* |
| **R4** | **Accepted but undelivered stays out of scope** (Non-goals); a follow-up issue is filed on the epic. | 0 cases. Needs spacing state on the event row, as #10 needed on the monitor. *Operator's call, 2026-12-08.* |
| **R5** | **Two nullable columns on `monitor_events`:** `idempotency_key varchar` and `notice jsonb` (`{"title_template", "body_template", "variables"}`). The key is written on every recovery or cleared event that owed a notice, and kept. The notice is written only when the event is `not_accepted`. It is nulled once resolved (answered, refused or moved on), and in any case once the event is older than `NOTICE_WINDOW` (R10). **A row is resendable iff `dispatch_status = 'not_accepted' AND notice IS NOT NULL`**, so there is no separate stop flag. | Approach A (below). Resends go out verbatim, and the key outlives the notice for forensics. Notice copies are kept only while unresolved, so the table D9 reserves for the status page gains a key and, for at most 24 h, a copy of co-status's own wording. A notice's variables are co-status's (name, durations, times), never the consumer's, so D9 holds. |
| **R6** | **Resends run in the sweep, after `_redeliver_due`, only when `/health` answered.** They share `REDELIVERY_WINDOW`: none starts more than 45 s into the pass. Each is bounded by `within_budget(…, REQUEST_BUDGET_SECONDS)`. The oldest `at` goes first. They run before the undelivered report is built, so the report reads the resolved status. | The SDK retries a keyed `/dispatch` 3 times at a 10 s timeout each, about 31.5 s worst case, against the unit's 120 s. Missing alerts and their redeliveries matter more, so they go first. Cutting a keyed send off is safe: if it landed, the next pass replays it. The budget fires before the SDK's own timeout and retries can. |
| **R7** | **Written with guarded Core `UPDATE`s, never ORM mutation.** Resolve: `SET dispatch_id, dispatch_status, notice = NULL WHERE id = :id AND dispatch_status = 'not_accepted'`. End: `SET notice = NULL WHERE id = :id`. | A monitor deleted mid-pass cascades its events. An ORM flush would then hit 0 rows and raise `StaleDataError`, failing the pass. A Core UPDATE that matches nothing is a no-op. |
| **R8** | **Resend to the monitor's current `channel_ids`, with metadata `{"monitor_id", "reason": "recovered" \| "cleared"}`** (the check-in's own). | A replay ignores the body, so channels only matter for a never-landed notice, which should go where the monitor points now. The channels aren't stored. |
| **R9** | **Expand-only migration, no backfill.** Add the two columns, plus a partial index on `at` where `notice IS NOT NULL` (R10). The previous release ignores all three and never writes the columns. Rows written before the migration have no notice, so they're never resent; they stay reported until their window ends, as today. | Deploy spec R7. Resend candidates come from the existing window query on `(monitor_id, at)`. The one live `not_accepted` (2026-12-05) is already past its window. |
| **R10** | **Every pass, enabled or not, nulls `notice` on each event older than `NOTICE_WINDOW`:** `UPDATE monitor_events SET notice = NULL WHERE notice IS NOT NULL AND at <= :since`. This also catches rows that are never candidates: ones superseded by a later notice of their kind, ones that ran out the window unresolved, and ones belonging to a monitor disabled past it. It runs whether or not `/health` answered. | Keeps R5's promise that a copy lives at most about 24 h. Without it, those rows would keep theirs forever, on the table the status page will read. The partial index is almost always empty, so this costs about nothing per pass. *Builder check; implementer's call.* |

## Approaches

The operator picked **A** on 2026-12-08.

- **A: the key plus the whole notice, as two columns on the event (picked).** Resends go out verbatim, and the stop rule needs no flag (R5). It costs a JSON column on the event table.
- **B: store the key only, and rebuild the notice from it and the row.** Rejected. A cleared notice's "last alert check-in" can't be rebuilt, and the name or cadence may have changed since. The rebuilt body would only be used on a fresh send, which is exactly where it would be wrong.
- **C: four separate columns** (key, title, body, variables). The same as A, with more schema and migration surface.
- **notifier looks a dispatch up by key.** Not needed: a keyed POST already is that lookup (Problem). It would also need a change in notifier.

## Design

### Model and migration: `src/core/models/monitor_event.py`, `alembic/versions/`

Two nullable columns, as in R5. The `MonitorEvent` docstring and the `dispatch_status` comment change to say:

- the one in-place update (R3), in place of ":79-80 never this row" for this case;
- what the new columns hold;
- that a notice's variables are co-status's own, never a consumer's (`:9-10`).

### The check-in: `src/api/routes/monitors.py`

`_notice_event` takes the key and the `Notice` for recovery and cleared.

- On every event that owed a notice (status not null), it writes `idempotency_key`.
- When the status is `not_accepted`, it also writes `notice` as `{title_template, body_template, variables}`.

A report passes neither. Nothing else on the path changes: no new notifier call, and the same request and response.

### The sweep: `src/core/sweep.py`

`_undelivered_notices` splits in two:

- A query for each enabled monitor's latest event of each check-in kind with a status, inside the window. Today's `DISTINCT ON` query, now also returning the row's `id`, `idempotency_key` and `notice`.
- Building the report from those rows.

In between, `_resend_notices` works through the candidates, oldest `at` first:

- **Skip** reports, rows that aren't `not_accepted`, and rows with no `notice`.
- **Ends** (moved on, R2), judged from the monitor as the pass loaded it, when the recovery's monitor is `missing` or the cleared notice's monitor has `fault_since` set: run the end UPDATE (R7), log it, and record `ended` in the report.
- **Stop** for the pass once `REDELIVERY_WINDOW` is spent. Log how many were deferred, as `_redeliver_due` does.
- **Send** `alerter.send(**notice, channel_ids=…, idempotency_key=…, metadata=…)` under `within_budget`. Then:
  - `Delivery` → resolve UPDATE; the row's status in memory becomes the dispatch's.
  - `AlertRejected` or `NoDeliverableChannel` → end UPDATE, `refused`.
  - `NotifierUnavailable` or `BudgetExceeded` → nothing written; due again next pass.

`SweepReport` gains `resent: dict[str, dict[str, str]]`: monitor id → `{"recovery" | "cleared": <dispatch status> | "refused" | "ended"}`. It appears in the journal line. The heartbeat's success body carries its count, as for `redelivered`. Rows still undelivered after resending are reported as today. Then the pass runs R10's expiry.

Two calls the implementer made:
- **A check-in landing mid-pass.** One that opens a new fault or a new silence while the sweep resends could still meet a late notice that contradicts it. The window is seconds, and closing it would mean locking the monitor across a notifier call of up to 8 s, which a check-in must never wait on. Accepted.
- **Same `at`.** When one check-in left both its recovery and its cleared `not_accepted`, the recovery goes first, the order the check-in sent them.

### Docs

These change to match:

- the sweep module docstring (`:26-32`);
- `docs/reference/monitors.md` § the check-in's notices (`:117`) and "What is still open" (`:148`);
- the AGENTS.md `sweep.py` row;
- the model docstrings (above).

## Failure cases

| Case | What happens |
|---|---|
| First send landed (the incident) | The resend is a replay. Its dispatch id and status are recorded, and the notice clears from `undelivered_notices` in that pass. |
| First send never landed | The resend delivers it late; recorded as above. |
| notifier refuses the resend | The notice is ended, stays `not_accepted`, and is reported until the window ends. |
| notifier still slow or down | Nothing is written; the notice is due again next pass. Late, never lost, within 24 h. |
| Pass dies between the resend and the commit | The row is unchanged. The next pass resends under the same key, and notifier replays. |
| Monitor deleted mid-pass | The guarded UPDATE matches nothing; the pass continues. |
| Monitor missing again / new fault open | Resending ends (R2); the notice is reported until the window ends. |
| A later notice of the same kind exists | The older one is never a candidate. |
| Monitor disabled | Not a candidate, as for the report. Resumed within the window, it is resent. Its copy is still nulled at the window's end (R10). |
| Window ends unresolved, or superseded | Never a candidate. The copy is nulled once the event is older than `NOTICE_WINDOW` (R10). |

## Left to the builder

- Names of the helpers and of the `SweepReport` field (if `resent` reads badly).
- Whether the per-resend budget gets its own constant or reuses `REQUEST_BUDGET_SECONDS`.
- Migration revision id and message.
- Test layout, as long as these four are covered through the respx `notifier` and `alerter` fixtures: a replay, a never-landed resend, a refusal, and a pass that dies between resend and commit.
- Rehearse the migration on dev only (`status_dev`); never by hand against production.

## Addendum 2026-12-09: redeliver an accepted, undelivered notice (#175)

**Issue:** [#175](https://github.com/CannObserv/status/issues/175) (epic #71). Brief: [#175 comment](https://github.com/CannObserv/status/issues/175#issuecomment-7535227995); review of it: [#175 comment](https://github.com/CannObserv/status/issues/175#issuecomment-7553791008).
**Replaces** R4 and the "Accepted but undelivered" non-goal above. R1–R3 and R5–R10 hold.
**Plan:** [2026-12-09-redeliver-checkin-notices](../plans/2026-12-09-redeliver-checkin-notices.md)

**Problem.** A recovery or cleared notice that notifier accepted but did not deliver (`failed` or `partial`, with a dispatch id) is never retried. It holds `notifier-reachable` down until a later notice of its kind is delivered or `NOTICE_WINDOW` ends. Since #169, a replay can also produce one: a resend whose first send had landed and failed. **How rare:** 0 such notices ever, as of 2026-12-08 (measured by the coordinator, prod, read-only; not re-measured). This is robustness for a case not yet seen.

| # | Decision | Why |
|---|---|---|
| **R11** | **The spacing state is one nullable column, `monitor_events.redeliver_at` (`timestamptz`).** It is the time this notice's dispatch is next redelivered. **Null means nothing is due:** delivered, never accepted, ended, expired, or a kind that is never redelivered. | A monitor can have a recovery and a cleared notice outstanding at once, so the monitor row (#10's home for this) won't do. Asking notifier each pass (`GET /dispatch/{id}`) costs a call per notice per pass, and has no way to record "stop" after a 409. *Operator's call, 2026-12-09.* |
| **R12** | **Seeded at the write, the way #10 is.** Every write that records `failed` or `partial` on a recovery or cleared event also sets `redeliver_at = redelivery_due(latest attempt)`, or the write's own time + 1 min when notifier listed no attempts (the check-in's `now`, which is the event's `at`; the sweep's `now` for a resend or redelivery). That means the check-in route's event, #169's resend, and each redelivery. `succeeded` sets it null. | It mirrors `_record_delivery`, which seeds `last_alert_redeliver_at` at the send. With one writer per answer, null never has to mean both "not yet seeded" and "ended". The route's change is internal: D6 freezes the check-in's request and response, not the event row. A replay is a lookup, not an attempt, so its newest attempt can be hours old, and the notice is then due at once. *Operator's call, 2026-12-09.* |
| **R13** | **What ends it mirrors #10.** A 409 (capped) or a 404 (gone) nulls `redeliver_at`, and so does the monitor moving on (R2's `_moved_on`). Any other refusal, or notifier being unreachable, leaves it due. A delivered redelivery writes `dispatch_status` in place and nulls `redeliver_at`. The notice leaves `undelivered_notices`, and `notifier-reachable` clears, in that pass. Otherwise it stays reported until the window ends or a later notice of its kind is delivered. **Every pass also nulls `redeliver_at` on events older than `NOTICE_WINDOW`** (R10's expiry, widened), using a partial index on `at WHERE redeliver_at IS NOT NULL`. | This is #10's rule set, so the two read alike. Expiry keeps null-means-stopped true at rest. Without it, a superseded or out-of-window notice would carry a schedule forever on the table D9 reserves for the status page. The status page selects neither column. *Operator's call, 2026-12-09.* |
| **R14** | **Reports are never redelivered** (non-goal). The reason differs by status. A `failed` report is in `UNHEARD`, and #28 resends it as a new dispatch on the fault's next `alert`, so redelivering it as well could notify twice. A `partial` report is "heard" by #28's design (F4): it reached someone. | Each status already has its own rule. A report's event gets no `redeliver_at`. *Operator's call, 2026-12-09.* |
| **R15** | **They run in the sweep, after `_resend_notices` and before the undelivered report is built.** Only when `/health` answered. They share `REDELIVERY_WINDOW` (none starts past 45 s), most overdue first, and on a tie the recovery goes before the cleared notice. **No per-call budget**, as in #10: a `redeliver()` cut off mid-flight could still spend an attempt at notifier, unrecorded. | Missing alerts, their redeliveries and never-taken notices matter more, so they go first. Running after the resends lets a replay that came back `failed` with an old attempt be redelivered in the same pass. *Operator's call, 2026-12-09.* |
| **R16** | **Written with a guarded Core `UPDATE`** (`WHERE id = :id AND dispatch_id = :dispatch_id`), as R7 does. **`SweepReport.redelivered_notices`**: monitor id → `{"recovery" \| "cleared": <status> \| "capped" \| "ended"}`. It goes in the journal line, and its count in the `co-status-sweep` ping body. A 404 or any other refusal is logged and not reported, as in #10. | A monitor deleted mid-pass must not fail the pass with `StaleDataError`. `redelivered` stays the missing alerts by monitor id; notices get their own field, as `resent` does. |

### Worst-case pass length

The window bounds when calls start, not when they end. `redeliver()` is never retried, and the SDK's timeout is 10 s per phase (`notifier_client/client.py:55`). So one call started just before 45 s ends by about 45 + 10 s (connect and read both slow: 65 s). The heartbeat and the API probe (≤ 20 s) come after that, all inside `TimeoutStartSec=120`. This is unchanged from #10 and #169, because the three steps share one window. The alerts before the window have no per-call bound; that is pre-existing.

### Failure cases

| Case | What happens |
|---|---|
| Delivered on redelivery | `dispatch_status` updated in place, `redeliver_at` null; it clears from `undelivered_notices` and `notifier-reachable` in that pass. |
| Still `failed`/`partial` | Status updated, respaced by `REDELIVERY_DELAYS` from notifier's newest attempt. |
| 409 / 404 | `redeliver_at` null; reported until the window ends. |
| Other 4xx, unreachable | Nothing written; due next pass. |
| Monitor moved on | `redeliver_at` null, `ended` in the report; reported until the window ends. |
| Superseded, or past the window | Never a candidate; `redeliver_at` nulled by the expiry. |
| Monitor disabled | Not a candidate. Resumed within the window, it is redelivered. |
| Monitor deleted mid-pass | The guarded UPDATE matches nothing. |
| A #169 replay comes back `failed` | Seeded from the replayed record. If its newest attempt is old, it is redelivered in the same pass; otherwise next pass. |
| Written by the previous release during a deploy | No `redeliver_at`, so never redelivered; reported until the window ends, as today. |

### Accepted limits

- **A redelivery the client gave up on.** Past the SDK's 10 s timeout, notifier may finish the redelivery and spend the attempt while co-status records nothing, and retries next pass. The 409 still ends it. Pre-existing in #10.
- **Rows from before the migration** are never seeded. 0 exist.

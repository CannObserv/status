# Monitors — the dead-man's timer

How co-status alerts on the **absence** of a report, not only on its contents. Taken over from notifier (CannObserv/notifier#56, #83) with the contract unchanged; what changed is where alerts go. Design: [the MVP spec](../specs/2026-09-26-co-status-mvp-design.md).

## Why absence

A findings-only push is silent in exactly the cases that matter most. A dead probe, a stopped timer, a wedged `uv run` and a dead node all produce zero findings and zero traffic — indistinguishable, from outside, from a healthy consumer. CannObserv/observo#473 is what that costs: a crash-looped Redis left a cluster starved for two weeks.

So a consumer checks in **every tick regardless of findings**, and co-status alerts when a check-in fails to arrive.

## The model

| Field | Meaning |
|---|---|
| `interval_seconds` | The cadence the consumer promises |
| `grace_seconds` | Slack on top of it before silence is an outage |
| `renotify_seconds` | `null` alerts once per outage, and reports once per fault; a value repeats every N seconds while missing, and reminds while a fault lasts ([§ Faults](#faults)) |
| `channel_ids` | Channels owned by co-status's own tenant **in notifier**, checked against notifier on every write |
| `title_template` + `body_template` | The consumer's Jinja for an `alert` check-in; rendered by notifier, never here |
| `enabled` | `false` pauses the timer for planned downtime; check-ins still land |
| `state` | `pending` → `ok` → `missing`, and back |
| `fault_since`, `fault_key` | The open fault: when its first `alert` arrived, and the `metadata.fault` it opened with. Null while none is open ([§ Faults](#faults)) |

The deadline is `(last_checkin_at or created_at) + interval + grace`. Anchoring on `created_at` before the first check-in is deliberate: a monitor configured here but never wired up on the consumer's side is the likeliest misconfiguration of all.

Every state change is recorded in `monitor_events` — `imported`, `first_checkin`, `missing`, `recovered`, `alert`, `cleared`, `paused`, `resumed` — never with the consumer's `variables` (spec D9). Every `alert` check-in writes its `alert` event, including one that sent no report ([§ Faults](#faults)). An event that sent something keeps notifier's `dispatch_id` and, beside it, the delivery `status` as `dispatch_status` ([#8](https://github.com/CannObserv/status/issues/8)). A recovery, report or cleared notice notifier never took has no dispatch id, and `dispatch_status` is co-status's own `not_accepted` ([#19](https://github.com/CannObserv/status/issues/19)). A null `dispatch_status` owed nothing: no channels, or an `alert` repeat not due a report.

## The API

Byte-for-byte notifier's check-in (spec D6), so a consumer moves by base URL and key alone:

```bash
curl -s "http://status:9000/health"
# {"status":"ok","build":"…","database":"status","environment":"production"}

# The key on stdin, never in curl's argv, where `ps` shows it.
printf 'X-API-Key: %s\n' "$KEY" | curl -sX POST "http://status:9000/api/v1/monitors/$ID/checkin" \
  -H @- -H 'Content-Type: application/json' -d '{
    "status": "ok",
    "variables": {"source": "co-broker", "finding_count": 0, "findings": []}
  }'
```

- **`variables` is opaque.** Stored verbatim and forwarded to notifier; nothing here reads inside it.
- **`status` is the consumer's judgement.** `ok` records the check-in; `alert` also reports, with the monitor's templates and the `variables`, when the fault is due one ([§ Faults](#faults)). An `ok` that ends a fault sends *has cleared*.
- **`metadata.fault` is the one key co-status reads, and only when the consumer sends it.** Any JSON value, compared, never interpreted: an `alert` carrying another value than the open fault's is a new fault, and reports at once. `metadata` is otherwise forwarded to notifier with the report, as before.
- **`dispatches` lists what this check-in sent**, at most two. An `alert` answered with `[]` was a repeat not due a report (its event's `dispatch_status` is null), owed nothing, or lost (`not_accepted`). The shape is notifier's, unchanged.
- **An `ok` check-in is never checked against the template.** Rejecting a heartbeat over its payload would silence the timer to protect a notification that was never going to be sent.
- **An `alert` notifier cannot render is a 422** naming the section, and the monitor is left untouched — notifier's `preview` is the check. Only a report that is due is checked: a repeat inside a fault makes no notifier call, so a template that its `variables` would break answers 202 until the next report that is due.
- **A check-in that is not JSON is a 422, and is not recorded** ([#31](https://github.com/CannObserv/status/issues/31)). `NaN`, `Infinity` and `-Infinity` are not JSON (RFC 8259 § 6), but Python's parser takes them, and Postgres `jsonb` and httpx's encoder refuse them: anywhere in `variables` or `metadata` (`metadata.fault` included), one was a 500 and a lost check-in. Now it is a 422 naming the field and the path inside it (`variables.findings[0].depth`), before anything is written or sent. A 422 echoes a non-finite `input` as the string `"NaN"`, `"Infinity"` or `"-Infinity"`, and leaves `input` out when it is nested too deep to echo (about 900 levels). **This tightens nothing a client sending RFC 8259 JSON could send**, with one edge: a number past a double's range (`1e400`) is valid JSON, reads as infinity, and is refused the same way. RFC 8259 § 6 lets a receiver limit range, and names IEEE 754 doubles as what interoperates; it was a 500 before. Like any 422, it does not reset the timer, as the 500 did not. Checking that a value is a finite number is not reading `variables`: nothing is interpreted. Monitor create and update take no free-form JSON; a `NaN` there is a 422 like any other wrong type.
- **Some valid JSON is refused too: a 422, and not recorded** ([#33](https://github.com/CannObserv/status/issues/33)). **This tightens what a client sending RFC 8259 JSON may send.** Each of these is valid JSON that a place the check-in goes cannot take (the row, its events, notifier's `preview` and `dispatch`, or the monitor served back), or, for the size, that costs too much to check. Each was a 500 and a lost check-in, or a check-in recorded and then a 500 on every read of its monitor, its tenant's list included:

  | Refused, anywhere in `variables` or `metadata` | Why |
  |---|---|
  | `\u0000`, in a string or a key | Postgres: neither `jsonb` nor `text` holds NUL |
  | A lone surrogate (`\ud800`–`\udfff` outside a high-then-low pair), in a string or a key | Postgres `jsonb`, and UTF-8: httpx on the way to notifier, and any response echoing it. RFC 8259's grammar allows one; § 8.2 calls what a receiver does with it unpredictable |
  | Nesting deeper than 128 levels, the field itself being level 1 | pydantic serializes no deeper than 255. Half that leaves room: the 202 echoes `metadata` three levels down, in `dispatches[].metadata`, and notifier's `DispatchOut` serializes it with pydantic too |
  | More than 1 MiB, per field, as compact UTF-8 JSON | `jsonb` holds at most 256 MiB, up to 6 bytes per byte of JSON (`[0,0,…]`), so 40 MiB would store; 1 MiB is what checking costs: the check runs on the event loop, about 0.4 s at 1 MiB and 14 s at 32 MiB, while every other check-in waits |

  The 422 names the field and the path, as #31's does: `variables.findings[0].name contains \ud800, a lone surrogate: …`. A key is quoted by its escape, `variables["a\u0000"]`, and an echoed `input` spells a lone surrogate as its escape, the text `\ud800`; beside a value refused for its size, no error echoes its `input`, as a missing field's carries the whole body. **Refused rather than stored escaped, so `variables` stays verbatim:** escaped, `last_variables` and what notifier receives would differ from what was sent, and could not be told from a consumer that sent the escape itself. Unicode text is all accepted, verbatim: a surrogate pair (`\ud83d\ude00` is one character), noncharacters (`\uffff`), control characters, the empty key. Monitor `name`, `title_template` and `body_template` are `text`, so `\u0000` there is a 422 too; a lone surrogate there already was, but rendering that 422 was a 500. `interval_seconds`, `grace_seconds` and `renotify_seconds` are `integer`: past 2,147,483,647 is a 422, not a 500. Python's parser refuses two more things before any of this, as before: an integer longer than 4,300 digits, and nesting deeper than about 10,000 levels, are a **400** (`There was an error parsing the body`). No consumer is known to send any of it.
- **An update changes only the fields it sends** ([#34](https://github.com/CannObserv/status/issues/34)). `PATCH /api/v1/monitors/{id}` leaves out what stays. `null` is refused, a 422 naming the field (`name cannot be null; leave it out to keep it`), for every field but `renotify_seconds`, whose `null` means report once. That includes both templates: create requires them, and a monitor imported without one can be given one, never have it taken away. Only a taken name is a 409; any other constraint a write breaks is a 500, its traceback in the journal naming the constraint.
- **Each field takes its own JSON type, nothing coerced** ([#34](https://github.com/CannObserv/status/issues/34), [#35](https://github.com/CannObserv/status/issues/35)). The type is the one the OpenAPI document gives. `enabled` takes `true` or `false` only: `0`, `1`, `"yes"`, `"off"`, `"false"` and the like were taken as booleans, so `{"enabled": 0}` paused a monitor; now each is a 422 naming the field (`enabled is true or false, not a number`). `interval_seconds`, `grace_seconds` and `renotify_seconds` take a number, on create or update: `true` was stored as 1, `"600"` as 600; each is a 422 (`… is a number of seconds, not a string`). `600.0` is still 600, as JSON Schema's `integer` allows. The strings, `channel_ids` and the check-in's `status`, `variables` and `metadata` already took nothing of another type. `tests/api/test_request_bodies.py` sends a value of every other JSON type to every field of every request body, and to the body itself, each array's items and each nested model's fields. Within its type a value may still be normalised: a lowercase channel id is uppercased.
- **The monitor says what became of its notices.** A 202 means the check-in was recorded, not that anyone heard the report. Every monitor response (list, get, create, update) serves `last_alert_status` for the missing alert ([#6](https://github.com/CannObserv/status/issues/6)), and `last_report_status`, `last_recovery_status` and `last_cleared_status`, each with its `_at`, for the latest report, recovery and cleared notice that owed one ([#20](https://github.com/CannObserv/status/issues/20), [#28](https://github.com/CannObserv/status/issues/28)), beside `fault_since` and `fault_key`: `succeeded`, `partial`, `failed` or `not_accepted` ([§ The sweep](#the-sweep)). Each is served at any age. `last_report_*` is the latest *report*; the latest check-in is `last_checkin_at` and `last_status`.

`tests/api/test_contract.py` holds the request, the 202 and the path parameter to a snapshot of notifier's OpenAPI at `notifier@2c02dbf`.

### What gets sent

| Event | Notification |
|---|---|
| `status: "alert"` check-in that opens a fault, or is due a reminder or a resend ([§ Faults](#faults)) | The monitor's own templates, rendered by notifier against `variables` |
| `status: "alert"` check-in inside a fault, not due | Nothing; its `alert` event is recorded |
| `status: "ok"` check-in that ends a fault | Built in: *"[co-status] {name} has cleared"* |
| Deadline passes | Built in: *"[co-status] {name} has stopped reporting"* |
| First check-in after an outage | Built in: *"[co-status] {name} has recovered"* |

The built-in wording is a fixed template with the facts passed as `variables`, so a monitor name containing `{{` is data, never template syntax.

### Faults

**A run of `alert` check-ins is one fault** ([#28](https://github.com/CannObserv/status/issues/28), [spec](../specs/2026-10-09-alert-faults-design.md)). Before it, every `alert` sent its own report: a 5-minute probe sent 12 an hour while a fault lasted, and the `ok` that ended it sent nothing.

- **It reports when it opens**: an `alert` with no fault open, or with a `metadata.fault` other than the open fault's.
- **Then once per `renotify_seconds`**, on the check-in nearest it: due from `renotify − interval / 2` after the last report. Check-ins arrive with jitter: a nightly backup's timer can run 10 minutes early, and its second failed night, 23h50m later, must still report. With `renotify_seconds` null, a fault reports once.
- **At `renotify_seconds` of half the interval or less, every `alert` reports** ([#225](https://github.com/CannObserv/status/issues/225)), a retry by hand with the same `metadata.fault` included: that due time is then never after the last report. And a reminder goes out only on a check-in, so a weekly job that re-alerts daily hears nothing between two failed runs. The daily repeat is for `missing` alone.
- **A report nobody heard is resent** by the next `alert`: `not_accepted` or `failed`. `partial` reached someone. Late, never lost, as for the missing alert.
- **Every other `alert` is suppressed**: recorded, with an `alert` event whose `dispatch_status` is null, and no notifier call at all.
- **The next `ok` ends it** with *has cleared*: how long it lasted, since when, and its last `alert`. Keyed `{monitor_id}:cleared:{fault_since}`.
- **Silence doesn't end a fault.** Back from `missing` with `ok`: *recovered* and *cleared*. With an `alert` in the same fault: *recovered*, plus a report only if one is due. With another `metadata.fault`: *recovered* and a report.
- **Without `metadata.fault`, a change of fault waits for the next reminder**, or for the clear when `renotify_seconds` is null: observo's `degraded` → `disk_low`, processor's `lag` → `off_main`, a new broker finding. A consumer that sends the stable part of its finding as `metadata.fault` hears each change at once.
- A disabled monitor reports and suppresses alike. A monitor with no channels tracks its faults and owes nothing.

## Alerts go through notifier

co-status delivers nothing itself (spec D5). Every alert is a `POST /api/v1/dispatch` to notifier from co-status's own tenant, through `src/core/alerting.py`:

- **Which notifier is derived, not configured:** production sends to `notifier:9000`, development to `notifier:9001`, and `/health`'s `environment` is checked before sending. A co-status pointed at the wrong notifier refuses rather than inverting. A redirect or empty `/health` names no environment, so it counts as unreachable, not wrong ([#165](https://github.com/CannObserv/status/issues/165)).
- **A 202 is not a delivery** (notifier#70). `status` is logged when it is `failed` or `partial`. The sweep keeps it as `last_alert_status`, and the check-in on its event as `dispatch_status`, or `not_accepted` when notifier took nothing (see below).
- **Missing, recovery and cleared notices carry deterministic idempotency keys**, so a pass that dies between sending and committing does not send twice. Reports carry none: a resend after `failed` must be a new dispatch.
- **A check-in is always recorded and answered**, whatever notifier does, inside an 8-second budget below the consumers' 10-second timeout.
- **A Postgres restart can still cost one** ([#242](https://github.com/CannObserv/status/issues/242)). The API tests each pooled connection before using it, so the first check-in once Postgres is back is recorded. One that arrives while Postgres is down, or loses its connection partway, gets a 500: send it again.

## The sweep

`status-sweep.timer` fires every 60 seconds: `scripts/sweep.sh` → `scripts/sweep_monitors.py` → `sweep_monitors()`.

**A monitor is marked `missing` whether or not the alert went out** — the state describes the consumer. But **`last_alert_at` moves only when notifier accepted the alert.** A monitor that went missing while notifier was unreachable is still owed its alert, and every pass retries it under the same key until notifier takes it: late, never lost. The journal line reports `owed` every pass.

**Accepted is not delivered** ([#6](https://github.com/CannObserv/status/issues/6)). `last_alert_status` holds notifier's delivery `status` for the alert at `last_alert_at` (served with the monitor, so its owner can see it), and is cleared when a new outage begins. Every pass lists each `missing` monitor whose last alert came back `failed` or `partial` as `undelivered` — every pass, not just the one that sent it, so the heartbeat below does not go *down* and then *up* 60 seconds later while nobody has been told. It clears when the monitor recovers, or when a redelivery or a later renotify is delivered. A disabled monitor is not reported, but resuming one still missing brings it back. A `partial` counts: a monitor's channels are meant to be redundant.

**And redelivered** ([#10](https://github.com/CannObserv/status/issues/10)). The sweep asks notifier to redeliver that dispatch (`POST /api/v1/dispatch/{id}/redeliver`, notifier v0.3.2). notifier retries only the channels whose latest attempt failed, as further attempts under the same dispatch: no new key, no repeat to a channel that delivered. `last_alert_dispatch_id` names the dispatch `last_alert_status` describes (the `missing` event's `dispatch_id` is the first crossing's only). `last_alert_redeliver_at` says when to redeliver it next: **1, 5, 15, then 60 minutes** after the newest attempt's `started_at` in the record notifier returns, by attempt number (the original send is attempt 1). That gives retries at about +1, +6, +21 and +81 minutes, rather than spending notifier's cap of 5 attempts per channel in four 60-second passes.
- Redeliveries run after the pass's alerts, only when `/health` answered, oldest due first, and none starts more than 45 s into the pass (`REDELIVERY_WINDOW`, counted from the pass's start, so slow sends spend it too). The unit has 120 s for the pass and the heartbeat after it. notifier sends to the failed channels one after another, each for up to 60 s, and co-status waits 10 s for the answer (the SDK's default timeout). The rest wait for the next pass. **Never on the check-in path**, for the same reason.
- A delivered redelivery takes the monitor out of `undelivered` **in the same pass**, and `notifier-reachable` clears without a new alert. `last_alert_at` stays when the alert was sent.
- **A 409 is terminal for that dispatch.** Every failed channel has used its attempts. `last_alert_redeliver_at` goes null, and the monitor stays `undelivered` until it recovers or a renotify is delivered: a person has to look. Fixing the channel afterwards does not reopen the dispatch. The cap is notifier's: co-status counts nothing, and learns it from the 409, one call after the fifth attempt. A 404 (dispatch gone) ends it the same way. Any other refusal, or notifier unreachable, leaves it due for the next pass.
- **A timed-out redelivery counts as an attempt** ([#179](https://github.com/CannObserv/status/issues/179)). When notifier took the call and did not answer within 10 s, it runs the call to the end anyway and records the attempt against its cap. Left due, the next pass would ask again, and a channel that hangs would spend the cap in a few passes. So `last_alert_redeliver_at` moves to **60 minutes from now**, the longest delay: co-status cannot read the attempt number without spending another. The next call reads notifier's real state. A delivery that landed meanwhile clears then, and until then the alert stays `undelivered`. This applies only to a read timeout. Every other failure leaves the redelivery due on the next pass, as before. A connect, pool or write timeout, or another network error, never reached notifier. A 5xx, a 429 or an unreadable answer came back without a wait ([#165](https://github.com/CannObserv/status/issues/165)). The journal says `redelivery of … timed out; counted as an attempt, next at …`.
- **Monitors that renotify are redelivered too.** #7 left them out because a retry needed a new key and re-alerted channels that had delivered, and `redeliver()` does neither. A renotify's dispatch replaces the old one, and only the new one is retried.
- **At least once.** A channel that reported a failure may still have delivered (a read timeout after the server took it), so a redelivery can arrive twice. Since notifier v0.4.0 there is one more such case, accepted rather than worked around (#125): a channel still sending after 60 s is recorded `failed` even if it then delivers (an unbatched `mailgun` with a dozen recipients, say), and its redelivery reaches those recipients twice. A duplicate alert is the cheaper failure for a dead-man's timer. Over the 30 days to 2026-11-17, all 150 of co-status's dispatches were `succeeded`, none `failed`.
- The journal line's `redelivered` gives `{monitor id: status}` for each one this pass, or `capped`. The `co-status-sweep` ping body carries its count.

**The check-in's notices too** ([#8](https://github.com/CannObserv/status/issues/8)). A recovery, report or cleared notice has no pass of its own: the check-in sends it once and answers. Its `recovered`, `alert` or `cleared` event keeps the delivery `status` as `dispatch_status`. When notifier never took it, it is `not_accepted` ([#19](https://github.com/CannObserv/status/issues/19)): unreachable, out of the budget, refused (revoked key, 422, every channel deleted), the endpoint check or the report's preview failed, or the API has no notifier key. A monitor with no channels owed nothing and keeps null, as the sweep's `undeliverable` does. Every pass lists, per monitor, the latest recovery, report and cleared notice of the last 24 hours, if it came back `failed`, `partial` or `not_accepted`, as `undelivered_notices` (`{monitor id: {"recovery" | "report" | "cleared": status}}`). It clears when a later one of the same kind is delivered: a fault whose report nobody heard resends it on its next `alert` ([§ Faults](#faults)), and clears on the first delivered. A delivered recovery does not clear a report, nor a report a cleared notice. A later notice notifier never took is reported in an earlier failure's place, as `not_accepted`. Otherwise it clears 24 hours after it was sent: a one-off report has no later one, and the sweep never resends a report. A resend from here would need the report's `variables`, which events never keep (D9). Disabled monitors are not reported, as above. The owner sees the latest of each kind, at any age, on the monitor itself ([§ The API](#the-api), [#20](https://github.com/CannObserv/status/issues/20)): the 24 hours bound the operator's check, not what the owner is told.

**And a recovery or cleared notice notifier never took is resent** ([#169](https://github.com/CannObserv/status/issues/169), [spec](../specs/2026-12-08-resend-checkin-notices-design.md)). Both carry a deterministic key, so the event keeps it (`idempotency_key`) and, while `not_accepted`, a copy of the notice (`notice`: templates and co-status's own variables, never a consumer's). Every pass resends the latest of each kind under that key:
- **A landed first send is only looked up.** notifier checks the key first and returns the dispatch it has; one that never landed goes out late.
- **The answer is written on the original event** (`dispatch_id`, `dispatch_status`; copy dropped): one of the two exceptions to `monitor_events` being append-only, the other #175's below. The notice leaves `undelivered_notices`, and `notifier-reachable` clears, in that pass.
- **A refusal ends it** (4xx or redirect, or no channel left): reported until the 24 hours end, never sent again. No answer within 8 s waits for the next pass.
- **Only while still true:** no recovery once the monitor is missing again, no cleared notice once a new fault is open.
- **Within 24 hours, enabled monitors only, after the pass's alerts and redeliveries, while `/health` answers, inside their 45 s window.** Every pass drops copies older than 24 hours; the key stays.
- Never a report (no key; its `variables` are the consumer's). One that comes back `failed` or `partial` is recorded and left to the redelivery below.
- The journal line's `resent`: `{monitor id: {"recovery" | "cleared": status}}`, or `refused` / `ended` when nothing came back to record. The `co-status-sweep` ping body carries the count, `refused` and `ended` included.

**And one notifier took and did not deliver is redelivered** ([#175](https://github.com/CannObserv/status/issues/175), [spec addendum](../specs/2026-12-08-resend-checkin-notices-design.md#addendum-2026-12-09-redeliver-an-accepted-undelivered-notice-175)): a `failed` or `partial` recovery or cleared notice, as a missing alert is (call, spacing, 409/404, timeout, window), after the resends, under the resends' limits (24 hours, latest of each kind, enabled, `/health` up). What differs:
- **The schedule is the event's `redeliver_at`**, written with every `failed`/`partial` (check-in, resend, redelivery); null means nothing is due. A replayed resend can be due at once.
- **The answer goes on the original event** (`dispatch_status`), the second in-place exception; delivered, it clears in that pass.
- **The monitor moving on ends it too**, as for a resend; every pass drops schedules older than 24 hours.
- **Never a report:** #28 resends a `failed` one, and counts a `partial` one as heard.
- Journal: `redelivered_notices`, `{monitor id: {"recovery" | "cleared": status | "capped" | "ended"}}`; its count in the ping body.

**A timer, not a task in the API process**, and **`TimeoutStartSec` is not decoration**: both for notifier's reasons (its monitors.md § The sweep).

## Who watches co-status

healthchecks.io, the API's probes and the drift check: [WATCHING.md](../WATCHING.md).

## Check the endpoint before the timer

A consumer pointed at the wrong co-status is worse than a broken one: check-ins land in `status_dev`, and the production sweep reports a healthy consumer as dead. Assert on `environment`, never `build`:

```bash
test "$(curl -s "$STATUS_URL/health" | jq -r .environment)" = production
```

# Watching co-status

What watches co-status, what it checks, and how it is set up. What to do when one of its checks alerts: [RUNBOOK.md § Routine ops](RUNBOOK.md#routine-ops).

**The sweeps are the only thing watching for consumer silence; healthchecks.io watches the production one** (#1): checks `co-status-sweep` and `notifier-reachable`, key `LoadCredential=hc-ping-key:/etc/status/hc-ping.key` on `status-sweep.service` and `status-drift.service` only, with a `SetCredential=` fallback so a missing key never stops the sweep. Local check: `systemctl list-timers 'status-sweep*' status-drift.timer`.

**The production API is watched by that sweep, not `OnFailure=`** (#13): each pass asks `http://status:9000/ready` and pings `co-status-api`. Dev units are deliberately unwatched.

**This host's disk** (#68): the cohort's disk GC and headroom sensor (`maintaining-host-disk`; `/etc/cannobserv/disk-gc/`, timers `cannobserv-disk-*`), checking in with this co-status as `co-status` / `co-status-disk-headroom` at 80/75. A full root silences that path, so past it healthchecks.io's checks are the watcher. Provisioner owns the GC; never edit the installed copy.

**The nightly backup** ([#220](https://github.com/CannObserv/status/issues/220)): `status-backup.service` checks in with this co-status as `co-status` / `co-status-backup`, with the disk sensor's key. A failed run is an `alert`; no run is silence. If co-status itself is down, healthchecks.io says so. [RECOVERY.md § When it alerts](RECOVERY.md#when-it-alerts).

## Who watches co-status

**healthchecks.io, outside the cohort** ([#1](https://github.com/CannObserv/status/issues/1), [#13](https://github.com/CannObserv/status/issues/13), `src/core/heartbeat.py`). The spec (D10) shipped two unannounced failures: co-status stopping, and notifier being down. A third came with the API itself: a failed API was invisible until consumers went `missing`. Every production pass now pings three checks at `https://hc-ping.com/<ping-key>/<slug>`:

| Check | Success ping | `/fail` | Silence past the 5-minute grace |
|---|---|---|---|
| `co-status-sweep` | The pass completed and committed. Body: the counts. | The pass raised, Postgres down included. Body: the exception's type, never its message. | Timer, VM or OOM killer |
| `notifier-reachable` | notifier's `/health` answered in production, nothing was left `owed`, and nothing is `undelivered` or in `undelivered_notices` | Unreachable at the start of the pass, *n* alerts owed, *n* undelivered, *n* check-in notices undelivered: the body names each that applies, and counts `failed` and `partial` (per notice for the check-in's, `not_accepted` too: `1 report failed`, `1 recovery not_accepted`) | The sweep itself is not running |
| `co-status-api` | `GET http://status:9000/ready`, the name consumers use, answered 200 from `production`. Body: the answer. | Still not, after asking every 2 s for 20 s. Body: the answer (`503 {…}`), or the error and its message (`ConnectError: All connection attempts failed`) | The sweep itself is not running |

healthchecks alerts over its own email and Slack, **never through notifier**.

- **A ping never fails a pass.** A failed ping is a `healthchecks ping … failed` warning in the journal; if it persists, the checks' silence is the alert.
- **The key is a credential on `status-sweep.service` and `status-drift.service` alone** (D13): anyone holding it can report a dead sweep as alive. Without `/etc/status/hc-ping.key`, the sweep runs, warns every pass and pings nothing. The unit's `SetCredential=` fallback exists because a missing `LoadCredential=` file would otherwise fail the unit (243), and with it every timer.
- **Why the API is watched from the sweep.** The API records check-ins. While it is down, consumers' check-ins fail, and after each one's grace the sweep reports it `missing` through notifier: a false alarm about the consumer, when the fault is co-status. The API is asked last, after the pass and its own pings, whatever the pass did, so a slow API never delays an alert. The 20-second retry rides out a restart: the forced pass of a deploy runs while uvicorn is still starting.
- **What `co-status-api` cannot see.** The probe runs on the API's own host, so it never crosses the tailnet ACL. A consumer that the ACL blocks still goes `missing` while the check stays green.
- **No `OnFailure=`.** Under `Restart=` it fires on every crash, even one the restart fixes, because systemd's default `RestartMode=normal` passes through `failed`. With `RestartMode=direct` it fires only once the unit gives up. It never fires for an API that is up but not ready, and a check fed only `/fail` never comes back up by itself. A failed unit cannot answer `/ready`, so the probe reports it one pass later ([plan](plans/2026-10-01-watch-the-api.md)).
- **Dev is deliberately unwatched.** The dev sweep pings nothing and asks nothing, and no dev unit has `OnFailure=`. `scripts/deploy.sh` verifies `:9001` on every deploy, and dev's callers see their own failures.
- **`notifier-reachable` is broader than its name.** It also goes `/fail` when notifier *refuses* an alert: a revoked key (401), a monitor whose channels were all deleted, a 422. It stays down until that is fixed, and healthchecks alerts once per change of state, so a real outage starting meanwhile raises no new alert. A refused alert is still an alert that reaches no one, which is why it counts. The same goes for an alert, recovery, report or cleared notice notifier accepted and could not deliver, and for a recovery, report or cleared notice it never took: either holds the check down for up to 24 hours, including after a short outage ends. A recovery or cleared notice it never took usually clears in the next pass, once the sweep's resend gets an answer ([#169](https://github.com/CannObserv/status/issues/169)). One it took and did not deliver clears once a redelivery is delivered ([#175](https://github.com/CannObserv/status/issues/175)).

**A fourth check watches what is deployed, not what runs: `co-status-drift`** ([#12](https://github.com/CannObserv/status/issues/12), `src/core/drift.py`). Since #9, pushed is not deployed. Every hour `status-drift.timer` asks GitHub how far the live release's `REVISION` is behind `origin/main`:

- **Up** while live is `main`, behind only in paths that never run (`docs/`, `tests/`, `.github/`, the skills, `*.md`; a rename counts by either name, so a file moved out of code counts, [#26](https://github.com/CannObserv/status/issues/26)), or behind in code for under 8 h. The clock starts at the push that brought the code, from the `created_at` of its CI run, never from a commit date.
- **`/fail`** past 8 h. The body names both builds, the push and `main`'s CI result: a red one is refused by the deploy gate ([#11](https://github.com/CannObserv/status/issues/11)), so the fix is CI, not a deploy. Also `/fail` at once when live is not on `main`, GitHub does not know it (404: `main` rewritten, or the repo no longer public), or it has no `REVISION`.
- **`/log`** when GitHub cannot answer (unauthenticated, 60 requests an hour per address; a run costs 1 in sync or behind in docs, 2 behind in code, at most 10 past the grace). The check's state does not change; an outage longer than its 2-hour grace goes silent, and that alerts.
- Production only, own unit, no database and no notifier key: GitHub never joins the sweep's failure modes. Dev is not checked; it is often ahead of `main` on purpose.

**What is still open:** notifier being down is now *announced*, not closed. Missing alerts still wait for notifier. Recovery and cleared notices sent during the outage are surfaced, and resent under their keys for 24 hours once it answers ([#19](https://github.com/CannObserv/status/issues/19), [#169](https://github.com/CannObserv/status/issues/169)). Missing alerts and recovery and cleared notices that notifier accepted and failed to deliver are redelivered until delivered or capped ([#10](https://github.com/CannObserv/status/issues/10), [#175](https://github.com/CannObserv/status/issues/175)). A report is resent by the fault's next `alert`, if one comes; a `partial` one never is ([#28](https://github.com/CannObserv/status/issues/28)). A healthchecks.io outage produces false alarms, never silence.

## Health checks

**On this VM, `curl http://127.0.0.1:9000/health` fails.** The units bind the tailnet address alone:

```bash
curl "http://$(tailscale ip -4):9000/health"     # this VM
curl http://status:9000/health                   # any tailnet node, this VM too
```

```json
{"status": "ok", "build": "0123456789ab", "database": "status",     "environment": "production"}
{"status": "ok", "build": "0123456789ab", "database": "status_dev", "environment": "development"}
```

- **`build`** is the release's `REVISION`, or `dev` for a hand-run server. Dev and live may run the same release, so a matching build says nothing about which port answered. Read `environment` for that (notifier#58).
- **The two probes cross-check the database.** `/health` reports it from the configured URL. `/ready` reports the one actually connected, via `current_database()`, plus `schema_state`. `/health` and `/ready` disagreeing means the running engine and `DATABASE_URL` have diverged; nothing else surfaces that.
- **Why these are unauthenticated.** The case they serve is a consumer wiring up before it has a working key. Neither the database names nor the `_dev`/`_test` suffix rule is a secret (both are published in this repo), and the ports are tailnet-only regardless.

The sweep logs `build` in every `monitor sweep complete` line.

**The production sweep asks `http://status:9000/ready` after every pass** and pings healthchecks.io's `co-status-api` with the answer (#13, [§ Who watches co-status](#who-watches-co-status)). So `journalctl -u status` has a `/ready` line every minute.

## Drift

**Pushed is not deployed, and an hourly check says so** ([#12](https://github.com/CannObserv/status/issues/12), [§ Who watches co-status](#who-watches-co-status)). `status-drift.timer` compares live's `REVISION` with `origin/main` on GitHub and fails healthchecks.io's `co-status-drift` once code (not docs or tests) has waited 8 h since its push. After a deploy the check clears on its next run, within the hour; `sudo systemctl start status-drift` clears it now.

Units are not part of this check: every deploy installs them, so they drift only between deploys, by hand edits ([DEPLOYMENT.md § Units](DEPLOYMENT.md#units)).

## Watching co-status: healthchecks.io

Org account, free plan (#1, #13). Set up once:

1. Create four checks: slugs **`co-status-sweep`**, **`notifier-reachable`** and **`co-status-api`**, **period 1 minute, grace 5 minutes**: that absorbs `OnBootSec=2min` and `TimeoutStartSec=120` without flapping. And **`co-status-drift`** (#12), **period 1 hour, grace 2 hours**: hourly runs, and GitHub refusing for a run or two. Create a check before deploying the sweep that pings it: until it exists, every ping to it answers 404 and the sweep warns on every pass.
2. Attach the project's email and Slack integrations to all four. Never route them through notifier: it is one of the things being watched.
3. Copy the project's **ping key** (project Settings → Ping key) into `/etc/status/hc-ping.key`, as under [RUNBOOK § First-time setup](RUNBOOK.md#first-time-setup). It is a credential: never in `.env`, a tracked file or a chat.
4. Deploy (`scripts/deploy.sh` installs the unit, [DEPLOYMENT.md § Units](DEPLOYMENT.md#units)) and confirm:

```bash
sudo systemctl start status-sweep.service
journalctl -u status-sweep -n 5 -o cat | grep -i healthchecks   # nothing: every ping answered OK
```

The sweep's three turn green in the dashboard within a minute. The drift check runs hourly from `status-drift.timer` ([RUNBOOK § First-time setup](RUNBOOK.md#first-time-setup)); its first run, now:

```bash
sudo systemctl start status-drift.service
journalctl -u status-drift -n 3 -o cat     # "drift check: live <build> is main", or how far behind
```

**Test an alert once.** It must reach email and Slack, and the next pass turns the check green again. The key goes to curl as config on stdin, so it never appears in `ps`:

```bash
sudo sh -c 'printf "url = https://hc-ping.com/%s/co-status-sweep/fail\n" "$(cat /etc/status/hc-ping.key)" | curl -fsS -X POST -K -'
```

**Rotating the key:** healthchecks.io → project Settings → Ping key → regenerate. Then rewrite the file; the next pass reads it, and no restart is needed.

**The dev units are not watched**, by design (#13): no check, no `OnFailure=`. `scripts/deploy.sh` verifies `:9001` on every deploy. Otherwise, run `systemctl status status-dev status-sweep-dev`.

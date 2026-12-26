# Nightly Postgres backup off the VM, with a tested restore

**Status:** accepted (2026-12-26)
**Issue:** [#220](https://github.com/CannObserv/status/issues/220) (epic [#71](https://github.com/CannObserv/status/issues/71)). Corrections to its brief: [#220 comment](https://github.com/CannObserv/status/issues/220#issuecomment-8102574896)
**Ported from:** CannObserv/notifier@d6770dc (CannObserv/notifier#245), `docs/RECOVERY.md` there

## Problem

The only copy of `status` is on this VM's disk. Losing it means new tenants, keys and monitors, and new settings on every consumer's host.

A plain restore causes a second problem. A deadline counts from the last check-in in the database (`deadline_for`), so a restored database thinks every consumer has been silent since the dump. From today's check-in times and a 07:17Z dump, the first sweep would page for:

| Sweep starts, after the dump | 1 h | 3 h | 12 h | 24 h |
|---|---|---|---|---|
| Monitors paged, of 59 | 22 | 37 | 44 | 56 |

## Goals

- A verified dump of `status` in a bucket every night, and an alert when there isn't one.
- One command that brings it back, tested against the real `pg_restore`.
- The first sweep after a restore pages for nobody who is reporting on time.

## Non-goals

- `status_dev` and `status_test`: nothing in either needs recovering (the owner, 2026-12-23).
- Point-in-time recovery. Up to a day of history is lost.
- Joining the operator's patch cycles: an issue of its own.

## How the sweep starts after a restore

**B1. The restore moves every enabled monitor's `last_checkin_at` forward by whole intervals, to the latest one not after the restore.** A monitor that has never checked in gets the restore time. Disabled monitors are left alone.

```sql
UPDATE public.monitors SET last_checkin_at = CASE WHEN last_checkin_at IS NULL THEN now()
  ELSE last_checkin_at + floor(extract(epoch FROM now() - last_checkin_at) / interval_seconds)
       * interval_seconds * interval '1 second' END
WHERE enabled AND (last_checkin_at IS NULL OR last_checkin_at < now());
```

In effect, it assumes every check-in due since the dump arrived. The options, simulated on the 59 production monitors for a restore at any time up to 48 h after the dump:

| | Paged at the first sweep | Shortest time to a deadline | A dead consumer is noticed late by up to |
|---|---|---|---|
| Keep the sweep stopped until consumers check in | the daily ones | – | as long as it is stopped, for all 59 |
| Move to the restore time | 0 | 10 min | 1 day (daily), 7 days (weekly) |
| **Move by whole intervals (picked)** | **0** | **9 min** | **0: each keeps its place in its schedule** |

**What it costs:** a check-in missed because the API was still down after the restore can page once. So can a job that ran earlier than its usual time in that gap, or that changed its hour since the dump. B3 covers the first.

**B2. The load and the move are one transaction.** `pg_restore` writes SQL to a private file. Once that has succeeded, the file and the `UPDATE` go through one `psql --single-transaction`. So a restored database with old deadlines never exists, whatever starts a sweep next: the timer, a reboot, or `deploy.sh`, which starts one to verify itself. If either half fails, the target stays empty. Tried on a throwaway PostgreSQL 16 cluster, both ways.

The command prints each monitor's original time first, from the same transaction. The SQL is plain, so an older dump never meets today's ORM model.

**B3. `--move-deadlines <database>` runs the same `UPDATE` alone.** The runbook runs it last, once the API answers and before the sweep timer starts, to cover check-ins missed in between. Running it twice is safe.

**B4. What else comes back with the dump:**

| Restored | What happens | Handling |
|---|---|---|
| An open fault | The next `ok` clears it. If that notice was already sent, notifier replays it | None |
| A fault opened after the dump | Its next `alert` reports again | None: it's true |
| A monitor that was `missing` | Quiet until its moved deadline, then pages if still silent. If it had recovered before the loss, *has recovered* is sent twice | The command names any without `renotify_seconds`, which would never page again. Today there are none |
| An owed or undelivered notice | Retried under its stored key or dispatch until it is 24 h old, as now | None |
| A key revoked after the dump | **Works again** | Runbook: revoke it before the API starts (`journalctl -t status-keys`, if the host survived) |
| A tenant, key or monitor made after the dump | Gone. Its consumer gets 401 or 404 | Runbook: find them in the API's journal and create them again, with new ids |
| A monitor deleted after the dump | Comes back, and pages when its deadline passes | Runbook: delete it again |

Until a consumer's next check-in, *Last check-in* on a monitor, and in a *has stopped reporting* notice, is the moved time.

**B5. healthchecks.io is left alone.** `co-status-sweep`, `notifier-reachable` and `co-status-api` are all pinged by the sweep, so they alert about 6 minutes after it stops and go green on its first pass. Pausing them would hide a sweep nobody restarted.

### The order

On this host. The full commands go in `docs/RECOVERY.md`.

1. Stop the sweep timer, the API and the backup timer.
2. Rename the damaged database, and create an empty `status`.
3. Restore (B1, B2).
4. Run the role SQL again. Revoke the keys B4 names.
5. Start the API, or run `scripts/deploy.sh` if the dump's schema is behind the release.
6. `--move-deadlines status`, then start the sweep timer and the backup timer.

**On a replacement host,** steps 2 and 3 come before the first deploy, which migrates `status` and so would leave it not empty. There is no release yet, so the restore runs from the checkout's venv.

## The backup

| # | Decision | Why |
|---|---|---|
| **B6** | `src/core/{backup,restore}.py`, ported with their tests: dump, verify, create-only upload, check in. Exit non-zero if the dump isn't in the bucket | notifier's has run on schedule since 2026-12-25 |
| **B7** | The Fernet key and `--check-key` are dropped | Nothing here is encrypted; API keys are stored as hashes |
| **B8** | The check-in uses `httpx2` with `verify=trusted()`, not notifier's `urllib` | The rule here (`src/core/tls.py`). It never changes the exit code |
| **B9** | `status-backup.service`: `DynamicUser=` as `status_backup`, peer auth, no capabilities, `MemoryMax=256M`, run from `/srv/status/live` | As notifier's. A deploy installs it and never enables it |
| **B10** | It loads the disk sensor's key, `/etc/cannobserv/disk-gc/checkin.key`, by `LoadCredential=` | The `co-status` tenant already has that key here. Without the file, the backup runs and the check-in doesn't |
| **B11** | Timer at 07:17 UTC, 10 min of jitter, `TimeoutStartSec=3600` | After the disk GC, clear of Wed 17:00–23:00. Ends by 08:28, inside PR 2's `quiet 07:10-08:30` |
| **B12** | Monitor `co-status-backup`: 86400 / 7200 / 86400, created disabled, enabled after the first `ok` | Watched by this co-status, as the disk sensor is. If co-status is down, healthchecks.io says so |
| **B13** | The role SQL also revokes `CONNECT` from PUBLIC on `status`, `status_dev` and `status_test` | Otherwise the backup role can read all three. The only other login roles are the owner and `postgres`, and neither uses that grant. It has to be run again after any `createdb` |
| **B14** | Bucket `co-gcs-status-backup`, project `co-gcs`, deleted at 30 days, soft delete 7 days | The siblings' naming. The issue suggested `co-status-backup` |
| **B15** | `google-cloud-storage>=3.18.2,<4` as a runtime dependency | It verifies TLS with certifi, the rule here. A test holds that, and `tls.py` says so |

**The dump is sensitive:** key hashes, and each monitor's `last_variables`, which is whatever its consumer last sent. Only the service account and the owner should read the bucket.

## Tests

First, as copied from notifier, then changed. The new ones:

- **The point of B1:** restore a day-old dump into a throwaway cluster, run the real `sweep_monitors` on it, and nothing is sent. The same dump without the move does page, so the test can fail.
- B1 case by case: sub-daily, daily, weekly, never checked in, disabled, and run twice.
- B2: a failed move leaves the target empty.
- The role SQL, run for real: `status_backup` can dump `status` and can't connect to the other two.

The cluster is the rehearsal's own, from the machine's PostgreSQL binaries, because the test role can't create databases. It fails, not skips, on CI without them.

## Build order

1. **PR 1:** all of the above, `docs/RECOVERY.md` with the owner's commands, and #225's two sentences. Then the deploy.
2. **By hand:** bucket, key, role, monitor, first run, the two 403s, a forced failure, the restore drill, the timer.
3. **PR 2, after the first scheduled `ok`:** the knob.

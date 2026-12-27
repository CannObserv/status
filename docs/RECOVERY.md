# Recovery: the nightly backup and the restore

`status-backup.timer` runs `python -m src.core.backup` from the live release at 07:17 UTC, with up to 10 minutes of jitter ([#220](https://github.com/CannObserv/status/issues/220), [spec](specs/2026-12-26-postgres-backup-design.md)). It dumps `status`, checks the archive, creates `gs://co-gcs-status-backup/<hostname>/<UTC timestamp>.dump`, and checks in to this co-status as `co-status-backup`. The code: `src/core/backup.py`, `src/core/restore.py`.

**A patch run's recovery point is this backup** (`.skills/patching-hosts`): `recovery-point.sh` starts `status-backup.service`, and the run stops unless it succeeds. The knob's `quiet` range covers the timer's jitter plus the unit's timeout, so change them together (`tests/ci/test_patching_hosts_knob.py`).

**Database lost or damaged? Go to [§ A real recovery](#a-real-recovery).** Never start the sweep on a restored database before its last step.

**Not backed up:** `status_dev` and `status_test`, the Postgres roles, and everything in `/etc/status/`.

**The dump is sensitive.** It holds the hash of every API key, and each monitor's `last_variables`: whatever its consumer last sent. Only the backup's service account and the owner should be able to read the bucket. Keep a scratch restore only as long as the check takes.

## How it holds

| Property | How |
|---|---|
| No database credential | The unit's `DynamicUser=` is `status_backup`. Peer auth maps it to the role of that name, which can read `status` and nothing else of ours (`scripts/setup-backup-role.sql`) |
| No secret in the environment | `LoadCredential=` for both keys, no `EnvironmentFile=`. The job refuses a GCS key path that isn't its own credential copy |
| Verified before upload | `pg_restore --list` must show data for every table, and `pg_restore --file=/dev/null` must read every block |
| Create-only | `if_generation_match=0`, and a service account with no `delete`. The bucket's lifecycle rule deletes at 30 days |
| Never blocks a migration | `pg_dump --lock-wait-timeout=30s` fails instead of queueing |
| Bounded | Its own deadline (3300 s) fires before the unit's (3600 s), so a hung run still alerts. `MemoryMax=256M` |
| No row content in logs | PostgreSQL's `DETAIL:`, `CONTEXT:` and statement text are cut from every error |

## Setting it up (once)

**1. The bucket and its service account**, on a workstation with `gcloud`:

```bash
PROJECT=co-gcs BUCKET=co-gcs-status-backup SA=co-status-backup
LOCATION=$(gcloud storage buckets describe gs://co-gcs-blobs --format='value(location)')
gcloud storage buckets create "gs://$BUCKET" --project="$PROJECT" --location="$LOCATION" \
    --uniform-bucket-level-access --public-access-prevention --soft-delete-duration=7d
printf '{"rule":[{"action":{"type":"Delete"},"condition":{"age":30}}]}\n' > lifecycle.json
gcloud storage buckets update "gs://$BUCKET" --lifecycle-file=lifecycle.json
gcloud iam service-accounts create "$SA" --project="$PROJECT" \
    --display-name="co-status DB backup writer"
for role in roles/storage.objectCreator roles/storage.objectViewer; do
    gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
        --member="serviceAccount:$SA@$PROJECT.iam.gserviceaccount.com" --role="$role"
done
gcloud iam service-accounts keys create co-status-backup.json \
    --iam-account="$SA@$PROJECT.iam.gserviceaccount.com"
gcloud storage buckets get-iam-policy "gs://$BUCKET"     # who else can read it?
gcloud projects get-iam-policy "$PROJECT"                # project-wide storage roles reach it too
```

**2. The key**, copied to this host by `scp`, then installed. Delete both loose copies afterwards, here and on the workstation:

```bash
sudo install -m 0400 -o root -g root co-status-backup.json /etc/status/co-status-backup.json
shred -u co-status-backup.json
```

**3. The Postgres role**, from the main checkout:

```bash
sudo -u postgres psql -d status < scripts/setup-backup-role.sql
```

It prints three reports:

- The role: `t` for `login`, `inherit`, `no_password`, `reads_all_data` and `can_connect`, `f` for the rest.
- Three zeros.
- `can_open`: `postgres status template1`, and nothing else.

It also takes `CONNECT` on `status`, `status_dev` and `status_test` away from PUBLIC. Only `status`, which owns them, and `postgres` log in here, and neither used that grant. **Run it again after any `createdb` of the three:** a new database lets PUBLIC in.

**4. The monitor**, on this co-status, created **disabled** (done 2026-12-26). Its id is in `deploy/status-backup.service`. The key is the `co-status` tenant's, the disk sensor's own file. It reaches `curl` on stdin, never in argv:

```bash
api() { # <method> <path> [curl args]
  sudo sh -c 'printf "X-API-Key: "; cat /etc/cannobserv/disk-gc/checkin.key' |
    curl -fsS -X "$1" -H @- -H 'Content-Type: application/json' "${@:3}" "http://status:9000/api/v1$2"
}
CHANNELS=$(api GET /monitors | jq -c '.[] | select(.name == "co-status-disk-headroom") | .channel_ids')
echo "$CHANNELS"                                         # two ids
api POST /monitors -d "$(jq -n --argjson channels "$CHANNELS" '{
  name: "co-status-backup", enabled: false, channel_ids: $channels,
  interval_seconds: 86400, grace_seconds: 7200, renotify_seconds: 86400,
  title_template: "status backup {{ outcome }} on {{ source_host }}",
  body_template: "{{ error }}"}')" | jq '{id, name, enabled}'
```

The grace covers the jitter and the unit's one-hour timeout. Re-alerting daily makes every failed night report.

## Turning it on (once)

After the deploy that installs the units. **The deploy suggests `systemctl enable --now` for both. Ignore it:** enabled before the steps above, the timer would page, and the service has no `[Install]`.

**1. The first run, by hand:**

```bash
sudo systemctl start status-backup.service
sudo journalctl -u status-backup -n 5 -o cat   # "backup uploaded: gs://…/<timestamp>.dump"
```

After a failure, read the journal instead of waiting for a page: a second failure within 12 h is recorded and not sent, whatever its cause.

**2. Enable the monitor**, right after that `ok` and never before it: without one, it pages *has stopped reporting*. Finish this section the same day, since each check-in must now land within 26 h of the last.

```bash
MONITOR=$(systemctl show status-backup -p Environment --value | tr ' ' '\n' |
  sed -n 's/^STATUS_BACKUP_MONITOR_ID=//p')
api PATCH "/monitors/$MONITOR" -d '{"enabled": true}' | jq '{name, enabled, last_status}'
```

`api` is the function from setup step 4.

**3. Prove the grant is create-only.** Both lines must say 403: anything else means this host could erase its own history. The object isn't named `.dump`, so no listing shows it, and the lifecycle rule removes it.

```bash
(cd -P /srv/status/live && sudo env PYTHONDONTWRITEBYTECODE=1 \
  GOOGLE_APPLICATION_CREDENTIALS=/etc/status/co-status-backup.json .venv/bin/python -) <<'PY'
from datetime import UTC, datetime

from google.api_core.exceptions import Forbidden
from google.cloud import storage

bucket = storage.Client().bucket("co-gcs-status-backup")
blob = bucket.blob(f"probe/{datetime.now(UTC):%Y%m%dT%H%M%SZ}")
blob.upload_from_string(b"probe", if_generation_match=0)
for name, act in (
    ("overwrite", lambda: blob.upload_from_string(b"again")),
    ("delete", blob.delete),
):
    try:
        act()
        print(f"{name}: ALLOWED, the grant is too wide")
    except Forbidden:
        print(f"{name}: 403, create-only holds")
PY
```

**4. Force a failure:** the real job, as the unit runs it, against a bucket that doesn't exist. It must exit 1, and the alert must arrive **on both channels**. Look at each one.

```bash
sudo systemd-run --wait --pipe --collect --expand-environment=no \
  -p DynamicUser=yes -p User=status_backup -p WorkingDirectory=/srv/status/live \
  -p LoadCredential=gcs:/etc/status/co-status-backup.json \
  -p LoadCredential=status-checkin-key:/etc/cannobserv/disk-gc/checkin.key \
  -E PYTHONDONTWRITEBYTECODE=1 -E STATUS_BACKUP_MONITOR_ID="$MONITOR" \
  -E STATUS_BACKUP_BUCKET=co-gcs-status-backup-does-not-exist \
  /bin/sh -c 'GOOGLE_APPLICATION_CREDENTIALS="$CREDENTIALS_DIRECTORY/gcs" exec .venv/bin/python -m src.core.backup'
```

To test the channels alone, append `--test-alert` inside the quotes: one alert, no backup attempted.

**5. The drill** ([below](#the-drill)).

**6. Clear the alert with a good run, then enable the timer:**

```bash
sudo systemctl start status-backup.service      # sends "has cleared"
sudo systemctl enable --now status-backup.timer
systemctl list-timers status-backup.timer
```

## Restore

By hand, as root. **Name the source host**, `co-status`: a replacement host ships under its own name, so `--latest` needs `--prefix`.

```bash
cd -P /srv/status/live
R='sudo env PYTHONDONTWRITEBYTECODE=1 STATUS_BACKUP_BUCKET=co-gcs-status-backup GOOGLE_APPLICATION_CREDENTIALS=/etc/status/co-status-backup.json .venv/bin/python -m src.core.restore'
$R --list
$R --latest --prefix co-status --download-only /root/status-restore   # fetch and verify, no database
```

`--object co-status/<timestamp>.dump` takes a named dump in place of `--latest`.

**What `--into` refuses:** a name without a `_test` or `_dev` suffix, unless given `--allow-production`; a database that isn't empty, whatever the flags; and a dump or a `pg_restore` from a newer PostgreSQL major than the server. It never drops anything.

**It moves the deadlines too.** A deadline counts from the last check-in in the database, so a restored one thinks every consumer has been silent since the dump, and its first sweep would page for most of them. In the same transaction as the load, each enabled monitor's last check-in moves forward by whole intervals, to the latest one not after now. A monitor that never checked in gets the present time. If the load or the move fails, the target stays empty. It prints each original time. Until a consumer checks in again, its *Last check-in* is the moved time.

`--move-deadlines <database>` runs the move alone. Running it twice is safe.

### The drill

Into a scratch database, compared with production, then dropped:

```bash
sudo -u postgres createdb status_restore_test
$R --latest --prefix co-status --into status_restore_test --run-as postgres

Q="SELECT 'head', version_num FROM alembic_version
   UNION ALL SELECT tablename || ' owner=' || tableowner,
     (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I', tablename),
       false, true, '')))[1]::text
   FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"
summary() { sudo -u postgres psql -XAt -d "$1" -c "$Q"; }
diff <(summary status) <(summary status_restore_test) && echo same
```

`diff` compares the alembic head, and each table's owner and row count. `monitor_events` differs by the check-ins since the dump. Nothing else should.

Confirm the name before dropping it:

```bash
sudo -u postgres psql -XAt -d status_restore_test -c 'SELECT current_database()'
sudo -u postgres dropdb status_restore_test
```

### A real recovery

**On this host.** For a new one, read [§ On a replacement host](#on-a-replacement-host) first.

1. **Stop everything that uses the database.**

   ```bash
   sudo systemctl stop status-sweep.timer status-sweep.service status.service \
     status-backup.timer status-backup.service
   ```

   About 6 minutes later healthchecks.io reports `co-status-sweep`, `notifier-reachable` and `co-status-api` down. Leave them: they go green on the sweep's first pass, and paused they would hide a sweep nobody restarted.

2. **Set the damaged database aside, and create an empty one.** Rename it, don't drop it. Skip the first line if it is already gone.

   ```bash
   sudo -u postgres psql -c 'ALTER DATABASE status RENAME TO status_damaged'
   sudo -u postgres createdb -O status status
   ```

3. **Restore.** Keep the output: it has the original times, and names any monitor that would never page again.

   ```bash
   $R --latest --prefix co-status --into status --allow-production --run-as postgres
   ```

4. **Run the role SQL again, then revoke what came back.** A key revoked since the dump works again. From the main checkout:

   ```bash
   cd /home/exedev/status
   sudo -u postgres psql -d status < scripts/setup-backup-role.sql
   journalctl -t status-keys -o cat --since '<the dump time>' | grep revoked   # tenant_id, key_id
   . scripts/load_env.sh
   STATUS_ALLOW_PROD_DB=1 uv run python scripts/rotate_key.py --tenant-id <id> --revoke <key id>
   ```

5. **Start the API.**

   ```bash
   sudo systemctl start status.service
   curl -s "http://$(tailscale ip -4):9000/ready"
   ```

   If `schema_state` is `behind`, run `scripts/deploy.sh`, which migrates. It also runs a sweep to verify itself, which is safe: the deadlines have moved.

6. **Move the deadlines again**, for check-ins missed while the API was down. **Then start the sweep.**

   ```bash
   cd -P /srv/status/live
   $R --move-deadlines status --allow-production --run-as postgres
   sudo systemctl start status-sweep.timer status-backup.timer
   journalctl -u status-sweep -n 3 -o cat          # "monitor sweep complete"
   ```

7. **Put right what changed after the dump:**

   | Since the dump | Now | Do |
   |---|---|---|
   | A tenant, key or monitor was created | Gone. Its consumer gets 401 or 404 | Find them: `journalctl -u status -o cat --since '<now>' \| grep -E '" (401\|404)'`. Create each again; the ids are new, so its consumer needs them |
   | A monitor was deleted | Back, and it pages once its deadline passes | Delete it again |
   | A monitor's settings changed | The old settings | Change them again |
   | A monitor recovered | *has recovered* may arrive twice | Nothing |

**What can still page:** a job that ran earlier than usual during the outage, or changed its hour since the dump. It clears at its next check-in.

Drop `status_damaged` once nothing more is wanted from it.

### On a replacement host

**Restore before the first deploy.** The deploy migrates `status`, and the restore refuses a database that isn't empty.

1. Follow [RUNBOOK § First-time setup](RUNBOOK.md#first-time-setup) through its Postgres lines, and **stop before the deploy root**. The database password is a new one. The notifier and healthchecks.io keys come from the owner.
2. Install the backup's GCS key ([setup step 2](#setting-it-up-once)). The old one was lost with the host: create a new key for the same service account, and delete the old one.
3. Restore from the checkout, since there is no release yet. Set `R` as in [§ Restore](#restore), without its `cd`:

   ```bash
   cd /home/exedev/status && uv sync
   $R --latest --prefix co-status --into status --allow-production --run-as postgres
   sudo -u postgres psql -d status < scripts/setup-backup-role.sql
   ```

   `journalctl -t status-keys` was lost too. Ask the owner which keys were revoked since the dump, and revoke them now (step 4 above).
4. Go on with First-time setup from the deploy root, but **enable `status-sweep.timer` last**, after step 6's `--move-deadlines`.
5. Mint the `co-status` tenant a new key for `/etc/cannobserv/disk-gc/checkin.key`, which the disk sensor and the backup share, and revoke the old one (`scripts/rotate_key.py`).
6. `sudo systemctl enable --now status-backup.timer`. If the new host has another hostname, its dumps go under that name: use it for `--prefix` from then on.

Consumers' API keys work as they are, since their hashes are in the dump, as long as the tailnet name is still `status`.

## When it alerts

| Alert | What to do |
|---|---|
| `status backup failed` | The body names the step. `bucket … not found`: the bucket, or the account's `objectViewer`. `pg_dump exited`: often a lock it wouldn't wait for during a deploy, so start the service again. A `google.auth` error: the key was revoked. `passed its 3300 s deadline`: something hung |
| `status backup failed`, naming a variable | The unit was overridden: `STATUS_BACKUP_BUCKET not set`, or `GOOGLE_APPLICATION_CREDENTIALS` points outside the unit's own credential. The run exits 2 |
| *has stopped reporting* | Nothing checked in. `systemctl status status-backup.timer`, then `sudo journalctl -u status-backup`. If the dump was uploaded, only the check-in failed: the journal says why. A failed start sends nothing (`243/CREDENTIALS`: the GCS key is missing), and neither does a run killed at `MemoryMax=` |

`FATAL: role "status_backup" does not exist`, or `permission denied for database "status"`: run setup step 3.

## Variables

The unit sets the first two. Nothing else needs any of them.

- `STATUS_BACKUP_BUCKET`: the bucket. No default.
- `STATUS_BACKUP_MONITOR_ID`: the monitor. Never run the job by hand with the real id except as above: a stray `ok` hides a backup that stopped.
- `STATUS_BACKUP_PREFIX`: replaces the hostname in the object's name.
- `STATUS_BACKUP_CHECKIN_URL`: co-status's base URL, default `http://status:9000`.

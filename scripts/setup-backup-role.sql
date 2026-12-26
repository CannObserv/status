-- The nightly backup's database role (#220).
--
-- READ THIS BEFORE RUNNING IT. It runs as the superuser against the live
-- `status` database. It adds one role, which can read and do nothing else, and
-- takes one grant away: PUBLIC's CONNECT on our three databases. Ported from
-- CannObserv/notifier's (notifier#245), whose databases PUBLIC never could reach.
--
--   sudo -u postgres psql -d status < scripts/setup-backup-role.sql
--
-- Redirected, not `-f`: the `postgres` OS user cannot read anything under
-- /home/exedev. The invoking shell, which can, performs the redirect.
--
-- WHAT IT DOES
--
--   status_backup  LOGIN, no password, a member of pg_read_all_data: SELECT
--                    on every table and sequence and USAGE on every schema,
--                    which is everything pg_dump reads and all it can do.
--                    That holds in every database the role may CONNECT to.
--                    createdb lets PUBLIC into each one, so the revoke below
--                    is what shuts `status_dev` and `status_test`, and the
--                    grant is what lets the role into the database this runs
--                    against. `status` owns all three, and `postgres` is a
--                    superuser: neither used PUBLIC's grant.
--                    Reached only by peer auth over the local socket (pg_hba's
--                    `local all all peer`) from the OS user of the same name:
--                    the dynamic user deploy/status-backup.service gets for
--                    each run, which exists only while the job does.
--
-- WHEN: once, before the backup's first run, and again after any createdb of
-- the three, a restore's included: a new database admits PUBLIC again. A role is
-- cluster state, which no dump carries. The runbook is docs/RECOVERY.md.
--
-- IDEMPOTENT. Re-running re-asserts the role's attributes and grants.
-- tests/core/test_backup_restore_rehearsal.py runs this file for real.

\set ON_ERROR_STOP on

-- Must equal the unit's User=: peer auth maps the OS user to the role of the
-- same name. tests/deploy/test_backup_units.py holds the two together.
\set backup_role status_backup

BEGIN;

SELECT format('CREATE ROLE %I LOGIN', :'backup_role')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'backup_role');
\gexec

-- Re-asserted every run, so a role that acquired an attribute by hand loses it
-- again. NOBYPASSRLS keeps a table under row security a loud pg_dump failure
-- rather than a dump of only the rows a policy shows. PASSWORD NULL: no
-- password rule in pg_hba can ever admit it.
ALTER ROLE :"backup_role" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
  NOREPLICATION NOBYPASSRLS INHERIT PASSWORD NULL;

-- WITH INHERIT TRUE, explicitly: pg_read_all_data's rights reach the role only
-- through an inheriting membership, and on PostgreSQL 16 a re-grant that omits
-- the option keeps whatever the existing membership has.
GRANT pg_read_all_data TO :"backup_role" WITH INHERIT TRUE;

-- Only those that exist: a replacement host has no dev or test database yet.
SELECT format('REVOKE CONNECT ON DATABASE %I FROM PUBLIC', datname)
FROM pg_database WHERE datname IN ('status', 'status_dev', 'status_test');
\gexec

-- Required, not a precaution, once PUBLIC has no CONNECT.
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'backup_role');
\gexec

COMMIT;

-- Report. Read-only. The role row must read t for login, inherit,
-- no_password, reads_all_data and can_connect, and f for every other column.
SELECT
  r.rolname,
  r.rolcanlogin AS login,
  r.rolinherit AS inherit,
  r.rolsuper AS superuser,
  r.rolcreatedb AS createdb,
  r.rolcreaterole AS createrole,
  r.rolreplication AS replication,
  r.rolbypassrls AS bypassrls,
  a.rolpassword IS NULL AS no_password,
  pg_has_role(r.rolname, 'pg_read_all_data', 'USAGE') AS reads_all_data,
  has_database_privilege(r.rolname, current_database(), 'CONNECT') AS can_connect
FROM pg_roles r
JOIN pg_authid a ON a.oid = r.oid
WHERE r.rolname = :'backup_role';

-- Every count must be 0. A relation the role cannot read, a table under row
-- security, or a large object (which pg_read_all_data does not cover) each
-- fails the nightly pg_dump.
SELECT
  (SELECT count(*)
     FROM pg_class c
     JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'S', 'm')
      AND n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND n.nspname NOT LIKE 'pg_toast%'
      AND NOT has_table_privilege(:'backup_role', c.oid, 'SELECT')) AS unreadable,
  (SELECT count(*) FROM pg_class WHERE relrowsecurity) AS under_row_security,
  (SELECT count(*) FROM pg_largeobject_metadata) AS large_objects;

-- What the role can open. `status`, `postgres` and `template1`, nothing else:
-- the last two hold no data of ours.
SELECT string_agg(datname, ' ' ORDER BY datname) AS can_open
FROM pg_database
WHERE datallowconn AND has_database_privilege(:'backup_role', datname, 'CONNECT');

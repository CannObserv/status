# Testing and CI

The commands: [AGENTS.md § Common Commands](../AGENTS.md#common-commands).

## CI and the commit hook

`pre-commit` runs ruff only, never pytest. A clean commit hook says nothing about correctness — only CI does (`.github/workflows/ci.yml`: `lint`, `test`, `migrations`). CI pins CPython 3.12 and installs with `uv sync --locked`, because `core = "sysmon"` coverage needs both; `tests/ci/` asserts it. **Local-gate attestation** (#133): with `.skills/attest-local-gate` = `on`, shipping-work's `push.sh` runs the gate, pushes, and posts `gate/local`; `test` then skips its `Run tests` step on that human PR's head. The gate is `scripts/pre-ship.sh` (#187): the vendored one, given `.env`'s `TEST_DATABASE_URL` and no other value from either env file, so no `GH_TOKEN_<REPO>` or production `DATABASE_URL` reaches it; `tests/test_pre_ship_script.py`. `lint` and `migrations` never skip, nor does Dependabot's, a fork's, or `main`'s push run. Install the hook once per clone, from the main checkout; worktrees share its `.git/hooks`. Never `pre-commit install` from a worktree: it pins that worktree's venv, and once the worktree is removed every commit is refused (no `pre-commit` on PATH to fall back to) until reinstalled from the main checkout (#110).

**Required checks, not strict** (#195): ruleset `29505010` requires `lint`, `test` and `migrations` on a PR's head, but not that the branch is up to date with `main`, so a `behind` PR reads `CLEAN` and merges as it is. What still holds: a PR merges only when its head passes all three; `main`'s push run tests every merge commit in full; `deploy.sh` refuses a `main` that isn't green, so a bad combination can land but not deploy, and is fixed forward; a conflicting PR reads `DIRTY`. To change the ruleset, `PUT` its `rules` built from the live copy; never untick the box in the UI, which removes the whole required-checks rule. On a Dependabot PR, `@dependabot rebase` is only for a conflict; never *Update branch*, since Dependabot then stops maintaining the PR (`@dependabot recreate` after).

**Postgres in CI** (#228): `test` and `migrations` start it with a step running `scripts/ci_service.sh`, never `services:`, which takes one image and fails the job before any step when its registry refuses the pull. The script tries `mirror.gcr.io`, then ECR Public, never Docker Hub, and waits for the health check; the step's log names the registry that served, and a refusal it got past is a warning on the run's page. If both refuse, re-run the failed job. It is a copy of the vendored `init-project-fastapi`'s: never edit it. `tests/ci/test_workflows.py` fails on an edit, and warns with the `cp` to run when a submodule bump brings a newer version. The copy counts as code for the drift check, so a new version needs a deploy. A job that fails, times out or is cancelled prints the server's log as its last step, and `log lock waits` turns that setting on so the log names the lock a stuck test waited on, and its holder (#239).

## How tests reach notifier

Tests reach notifier through the real `notifier-client` intercepted by `respx` — the `notifier` and `alerter` fixtures in `tests/conftest.py`. respx mocks `httpx` only, and the SDK (≥0.4.0) and the service send through **httpx2**, so `tests/conftest.py` calls `httpx2.alias_httpx()` before any import and loads respx's plugin itself (`-p no:respx` in `addopts`). The alias is tests-only and hides a stray `import httpx`; `tests/ci/test_http_stack.py` keeps `httpx`/`httpcore` out of `src/`, `scripts/` and `alembic/`, and out of a fresh interpreter (#125). `unreachable` raises httpx2's `ConnectError` at its transport.

## The audit journal

The suite's key mints go to a socket of its own, never to `journalctl -t status-keys` (notifier#84). `tests/conftest.py` opens it at import, since for a path such as `tests/api` pytest imports that directory's conftest, and the app with it, before any hook (#236). `tests/test_conftest_env.py` checks it.

**Test records from before #236 stay in this host's journal** until it rotates them out; a journal can't be edited. They look like production mints (`environment: production`, `csk_`), but journald names the sender: `_COMM=pytest` is a test, `python` a real `scripts/` run. Real ones only:

```bash
journalctl -t status-keys -o json | jq -r 'select(._COMM != "pytest") | .MESSAGE'
```

## The backup and restore rehearsal

`tests/core/test_backup_restore_rehearsal.py` (#220) dumps, ships and restores for real, against a throwaway PostgreSQL cluster of its own (`tests/core/pg_cluster.py`): the test role can't create databases or roles. It needs the server's binaries (`initdb`, `postgres`), not only the client's. Without them it skips on a workstation and **fails on CI**, where a skip would read as a tested restore. The bucket and notifier are fakes.

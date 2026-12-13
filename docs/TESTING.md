# Testing and CI

The commands: [AGENTS.md § Common Commands](../AGENTS.md#common-commands).

## CI and the commit hook

`pre-commit` runs ruff only, never pytest. A clean commit hook says nothing about correctness — only CI does (`.github/workflows/ci.yml`: `lint`, `test`, `migrations`). CI pins CPython 3.12 and installs with `uv sync --locked`, because `core = "sysmon"` coverage needs both; `tests/ci/` asserts it. **Local-gate attestation** (#133): with `.skills/attest-local-gate` = `on`, shipping-work's `push.sh` runs the gate, pushes, and posts `gate/local`; `test` then skips its `Run tests` step on that human PR's head. The gate is `scripts/pre-ship.sh` (#187): the vendored one, given `.env`'s `TEST_DATABASE_URL` and no other value from either env file, so no `GH_TOKEN_<REPO>` or production `DATABASE_URL` reaches it; `tests/test_pre_ship_script.py`. `lint` and `migrations` never skip, nor does Dependabot's, a fork's, or `main`'s push run. Install the hook once per clone, from the main checkout; worktrees share its `.git/hooks`. Never `pre-commit install` from a worktree: it pins that worktree's venv, and once the worktree is removed every commit is refused (no `pre-commit` on PATH to fall back to) until reinstalled from the main checkout (#110).

## How tests reach notifier

Tests reach notifier through the real `notifier-client` intercepted by `respx` — the `notifier` and `alerter` fixtures in `tests/conftest.py`. respx mocks `httpx` only, and the SDK (≥0.4.0) and the service send through **httpx2**, so `tests/conftest.py` calls `httpx2.alias_httpx()` before any import and loads respx's plugin itself (`-p no:respx` in `addopts`). The alias is tests-only and hides a stray `import httpx`; `tests/ci/test_http_stack.py` keeps `httpx`/`httpcore` out of `src/`, `scripts/` and `alembic/`, and out of a fresh interpreter (#125). `unreachable` raises httpx2's `ConnectError` at its transport.

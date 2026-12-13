"""``scripts/pre-ship.sh``: the ship gate gets ``TEST_DATABASE_URL`` from ``.env`` and
nothing else (#187).

shipping-work's ``push.sh`` and Step 1 run a repo's ``scripts/pre-ship.sh`` ahead of the
vendored gate. Before #187 the push recipe sourced ``load_env.sh`` for the gate's one
need, which put every ``GH_TOKEN_<REPO>``, ``ANTHROPIC_API_KEY`` and production's
``DATABASE_URL`` into the shell that ships. These tests run the real wrapper in a
scratch repository, against a stand-in gate that records the environment and arguments
it was given, and the vendored ``env-value.sh`` as the reader. CI checks out no
submodule, so the tests that need the reader skip there, as other vendor tests do.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.ci.test_dependencies import REPO_ROOT

WRAPPER = REPO_ROOT / "scripts" / "pre-ship.sh"
READER = REPO_ROOT / "skills" / "using-github-cli" / "scripts" / "env-value.sh"
DELEGATE = Path("skills") / "shipping-work" / "scripts" / "pre-ship.sh"
READER_AT = Path("skills") / "using-github-cli" / "scripts" / "env-value.sh"

needs_vendor = pytest.mark.skipif(not READER.is_file(), reason="skills-vendor not checked out (CI)")

# git, isolated from this host's global and system config.
HERMETIC_GIT = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

TEST_URL = "postgresql://u:p w@localhost/status_test"
# Every value that must not reach the gate, each distinct so a leak names itself.
SECRETS = {
    "GH_TOKEN": "ghp_repo_secret",
    "GH_TOKEN_NOTIFIER": "ghp_notifier_secret",
    "ANTHROPIC_API_KEY": "sk-ant-secret",
    "DEV_DATABASE_URL": "postgresql://dev-secret/status_dev",
}
PROD_URL = "postgresql://prod-secret/status"

ENV_TEXT = f'# agent secrets\nTEST_DATABASE_URL="{TEST_URL}"\n' + "".join(
    f"{k}={v}\n" for k, v in SECRETS.items()
)

# The stand-in gate: its environment, NUL-separated, and its arguments, one per line.
STAND_IN = (
    "#!/usr/bin/env bash\n"
    'env -0 > "$SEEN_DIR/env"\n'
    'printf "%s\\n" "$@" > "$SEEN_DIR/args"\n'
    'pwd > "$SEEN_DIR/cwd"\n'
    'exit "${STAND_IN_RC:-0}"\n'
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=cwd, env=os.environ | HERMETIC_GIT, check=True, capture_output=True
    )


def _repo(tmp_path: Path, env_text: str | None = ENV_TEXT) -> Path:
    """A committed scratch repository with the real wrapper, the stand-in gate and,
    when vendored, the real reader; ``.env`` untracked, as in a clone."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(WRAPPER, repo / "scripts" / "pre-ship.sh")
    (repo / DELEGATE).parent.mkdir(parents=True)
    (repo / DELEGATE).write_text(STAND_IN)
    if READER.is_file():
        (repo / READER_AT).parent.mkdir(parents=True)
        shutil.copy(READER, repo / READER_AT)
    (repo / ".gitignore").write_text(".env\n.worktrees/\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    if env_text is not None:
        (repo / ".env").write_text(env_text)
    return repo


def _run(
    cwd: Path, tmp_path: Path, *args: str, **extra: str
) -> tuple[subprocess.CompletedProcess, dict[str, str]]:
    """Run the wrapper as push.sh does (``bash scripts/pre-ship.sh``) with a minimal
    environment plus ``extra``; return the result and the environment the gate saw."""
    seen = tmp_path / "seen"
    seen.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "SEEN_DIR": str(seen),
        "PRE_SHIP_ETC_ENV": str(tmp_path / "etc.env"),
    } | HERMETIC_GIT
    env |= extra
    result = subprocess.run(
        ["bash", "scripts/pre-ship.sh", *args], cwd=cwd, env=env, capture_output=True, text=True
    )
    gate_env: dict[str, str] = {}
    if (seen / "env").exists():
        for entry in (seen / "env").read_bytes().split(b"\0"):
            if entry:
                k, _, v = entry.decode().partition("=")
                gate_env[k] = v
    return result, gate_env


def _no_secret_printed(result: subprocess.CompletedProcess) -> None:
    for value in [*SECRETS.values(), PROD_URL, TEST_URL]:
        assert value not in result.stdout + result.stderr


@needs_vendor
def test_the_gate_gets_test_database_url_from_env(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    result, gate_env = _run(repo, tmp_path)
    assert result.returncode == 0, result.stderr
    assert gate_env["TEST_DATABASE_URL"] == TEST_URL
    # The names (never values) the gate folds into its stamp key.
    assert gate_env["PRE_SHIP_ENV_NAMES"] == "TEST_DATABASE_URL"
    _no_secret_printed(result)


@needs_vendor
def test_no_other_value_from_either_env_file_reaches_the_gate(tmp_path: Path) -> None:
    """Not loaded, and not passed on either when the calling shell already has them:
    a shell that sourced ``load_env.sh``, or the session's ``GH_TOKEN`` line."""
    repo = _repo(tmp_path)
    (tmp_path / "etc.env").write_text(f"DATABASE_URL={PROD_URL}\n")
    result, gate_env = _run(repo, tmp_path, **SECRETS, DATABASE_URL=PROD_URL)
    assert result.returncode == 0, result.stderr
    for name in [*SECRETS, "DATABASE_URL"]:
        assert name not in gate_env, name
    for value in [*SECRETS.values(), PROD_URL]:
        assert value not in "\n".join(gate_env.values())
    _no_secret_printed(result)


@needs_vendor
def test_a_name_after_export_and_any_blanks_is_dropped(tmp_path: Path) -> None:
    """``export  KEY=v`` and ``export<TAB>KEY=v`` set ``KEY`` when ``load_env.sh``
    sources the file, so an inherited value of either is not passed on (CR 3)."""
    text = (
        f"TEST_DATABASE_URL={TEST_URL}\nexport  GH_TOKEN_NOTIFIER=x\nexport\tANTHROPIC_API_KEY=x\n"
    )
    repo = _repo(tmp_path, text)
    result, gate_env = _run(
        repo,
        tmp_path,
        GH_TOKEN_NOTIFIER=SECRETS["GH_TOKEN_NOTIFIER"],
        ANTHROPIC_API_KEY=SECRETS["ANTHROPIC_API_KEY"],
    )
    assert result.returncode == 0, result.stderr
    assert "GH_TOKEN_NOTIFIER" not in gate_env
    assert "ANTHROPIC_API_KEY" not in gate_env


@needs_vendor
def test_a_name_the_wrapper_uses_itself_changes_nothing(tmp_path: Path) -> None:
    """Names are removed from the gate's environment only, never the wrapper's own
    shell: an env file that happens to define one of its variables can't redirect it,
    and the names it hands the gate survive (CR 1)."""
    clashes = "ENV_FILE=/nowhere\nREADER=/nowhere\nDELEGATE=/nowhere\nWANT=OTHER\n"
    repo = _repo(tmp_path, ENV_TEXT + clashes + "PRE_SHIP_ENV_NAMES=x\n")
    result, gate_env = _run(repo, tmp_path, ENV_FILE="inherited")
    assert result.returncode == 0, result.stderr
    assert "WARN" not in result.stderr
    assert gate_env["TEST_DATABASE_URL"] == TEST_URL
    assert gate_env["PRE_SHIP_ENV_NAMES"] == "TEST_DATABASE_URL"
    assert "ENV_FILE" not in gate_env


@needs_vendor
def test_from_a_linked_worktree_the_primary_checkouts_env_is_read(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "worktree", "add", "-q", "-b", "wt", ".worktrees/wt")
    worktree = repo / ".worktrees" / "wt"
    assert not (worktree / ".env").exists()
    result, gate_env = _run(worktree, tmp_path)
    assert result.returncode == 0, result.stderr
    assert gate_env["TEST_DATABASE_URL"] == TEST_URL
    # The gate's stamp hashes the .env it depends on: the primary's, not the
    # worktree's absent one, so editing it invalidates a recorded pass.
    assert gate_env["GATE_STAMP_INPUTS"] == str(repo / ".env")
    assert (tmp_path / "seen" / "cwd").read_text().strip() == str(worktree)


@needs_vendor
def test_a_stamp_input_already_chosen_is_kept(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _, gate_env = _run(repo, tmp_path, GATE_STAMP_INPUTS="custom.env")
    assert gate_env["GATE_STAMP_INPUTS"] == "custom.env"

    (repo / ".skills").mkdir()
    (repo / ".skills" / "gate-stamp-inputs").write_text("other.env\n")
    _, gate_env = _run(repo, tmp_path)
    assert "GATE_STAMP_INPUTS" not in gate_env


@needs_vendor
@pytest.mark.parametrize("parent", ["a b", "a:b", "a*b"])
def test_a_path_gate_stamp_would_split_or_glob_is_not_named(tmp_path: Path, parent: str) -> None:
    """gate-stamp splits ``GATE_STAMP_INPUTS`` on ``:`` and globs each piece, so such
    a path would hash as absent and a pass would outlive an edited ``.env``; its
    default is left instead (CR 4)."""
    repo = _repo(tmp_path / parent)
    result, gate_env = _run(repo, tmp_path)
    assert result.returncode == 0, result.stderr
    assert gate_env["TEST_DATABASE_URL"] == TEST_URL
    assert "GATE_STAMP_INPUTS" not in gate_env


@needs_vendor
@pytest.mark.parametrize(
    "env_text", [None, "GH_TOKEN=ghp_repo_secret\n"], ids=["no-env-file", "no-key"]
)
def test_without_the_value_the_gate_still_runs_and_records_no_pass(
    tmp_path: Path, env_text: str | None
) -> None:
    """A gate that cannot reach its database fails in pytest, loudly, as it does today;
    an empty name list tells the gate to record no pass for the tree."""
    repo = _repo(tmp_path, env_text)
    result, gate_env = _run(repo, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "WARN" in result.stderr and "TEST_DATABASE_URL" in result.stderr
    assert "fail" in result.stderr
    assert gate_env["PRE_SHIP_ENV_NAMES"] == ""
    assert "TEST_DATABASE_URL" not in gate_env
    _no_secret_printed(result)


@needs_vendor
def test_a_caller_test_database_url_stands_when_env_has_none(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "GH_TOKEN=ghp_repo_secret\n")
    result, gate_env = _run(repo, tmp_path, TEST_DATABASE_URL=TEST_URL)
    assert result.returncode == 0, result.stderr
    # The warning says the caller's value is used, not that the tests fail (CR 2).
    assert "the caller's is used" in result.stderr and "fail" not in result.stderr
    assert gate_env["TEST_DATABASE_URL"] == TEST_URL
    assert gate_env["PRE_SHIP_ENV_NAMES"] == ""


@needs_vendor
def test_env_is_read_as_data(tmp_path: Path) -> None:
    """Nothing in ``.env`` runs, a readonly name doesn't stop the gate, and a value
    with shell metacharacters arrives verbatim."""
    nasty = "postgresql://u:$(touch pwned)`id`;x@h/status_test"
    text = f"export TEST_DATABASE_URL='{nasty}'\r\n$(touch pwned2)=x\nUID=1\nnot an assignment\n"
    repo = _repo(tmp_path, text)
    result, gate_env = _run(repo, tmp_path)
    assert result.returncode == 0, result.stderr
    assert gate_env["TEST_DATABASE_URL"] == nasty
    assert not list(tmp_path.rglob("pwned*"))


@needs_vendor
def test_the_gates_exit_code_and_arguments_pass_through(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    result, _ = _run(repo, tmp_path, "--help", STAND_IN_RC="7")
    assert result.returncode == 7
    assert (tmp_path / "seen" / "args").read_text() == "--help\n"


def test_a_missing_gate_exits_2_and_says_how_to_fix_it(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / DELEGATE).unlink()
    result, gate_env = _run(repo, tmp_path)
    assert result.returncode == 2
    assert str(DELEGATE) in result.stderr and "git submodule update" in result.stderr
    assert gate_env == {}


def test_a_missing_reader_exits_2(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / READER_AT).unlink(missing_ok=True)
    result, gate_env = _run(repo, tmp_path)
    assert result.returncode == 2
    assert str(READER_AT) in result.stderr
    assert gate_env == {}

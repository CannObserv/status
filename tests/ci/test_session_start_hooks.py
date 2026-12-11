"""The SessionStart hooks that touch ``GH_TOKEN``: ``gh-env`` and the refresh hook.

``gh-env.sh`` is ``using-github-cli``'s, vendored (#180, gregoryfoster/skills#748):
it writes a line to ``$CLAUDE_ENV_FILE`` that reads the token inside each Bash call,
so the value is never on a command line. Its behaviour is tested upstream; these
tests hold only that it is the vendored hook, linked and registered once as
``install-hook.sh`` writes it. CI checks out no submodule, so links are read with
``os.readlink``, never followed.

The refresh hook (gregoryfoster/skills#576) reads ``.env`` as data itself and hands
the token to ``gh`` and its https push per call, never exported, so its registration
is ``install-refresh.sh``'s own, with no prefix; the tests below hold it there.
"""

import json
import os
import subprocess
from pathlib import Path

from tests.ci.test_dependencies import REPO_ROOT

SETTINGS = REPO_ROOT / ".claude" / "settings.json"
HOOKS_DIR = REPO_ROOT / ".claude" / "hooks"
GH_ENV = HOOKS_DIR / "gh-env.sh"
REFRESH_HOOK = Path(".claude") / "hooks" / "skills-submodule-update.sh"
SKILL = "using-github-cli"

#: What ``install-hook.sh --hook gh-env.sh --skill using-github-cli --marker gh-env``
#: links and registers (``skills/using-github-cli/scripts/gh-env.install``).
GH_ENV_TARGET = f"../../skills-vendor/gregoryfoster-skills/skills/{SKILL}/scripts/gh-env.sh"
GH_ENV_COMMAND = 'bash "${CLAUDE_PROJECT_DIR:-.}/.claude/hooks/gh-env.sh" # gh-env'

#: The refresh hook's registration as ``install-refresh.sh`` writes it, with nothing
#: before ``bash``. An exported token reaches the new pointer's ``install-doctor.sh``
#: before anyone has reviewed the bump, and a set ``GIT_CONFIG_COUNT`` keeps the hook
#: from adding its own credential helper.
REFRESH_COMMAND = 'bash "${CLAUDE_PROJECT_DIR:-.}/.claude/hooks/skills-submodule-update.sh"'

# Shell metacharacters, both quotes and a command substitution.
NASTY = 'gh\'p_"a b" $(touch pwned) ;x`y`'
# git, isolated from this host's global and system config.
HERMETIC_GIT = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def _session_start() -> list[dict]:
    return [
        h for g in json.loads(SETTINGS.read_text())["hooks"]["SessionStart"] for h in g["hooks"]
    ]


def test_gh_env_is_the_vendored_hook() -> None:
    """A local copy is what wrote the token's value into every command line (#180)."""
    assert GH_ENV.is_symlink(), "a local gh-env.sh, not using-github-cli's"
    assert os.readlink(GH_ENV) == GH_ENV_TARGET


def test_using_github_cli_is_linked() -> None:
    """The hook's line names the primary checkout's ``skills/using-github-cli``."""
    assert os.readlink(REPO_ROOT / "skills" / SKILL) == (
        f"../skills-vendor/gregoryfoster-skills/skills/{SKILL}"
    )
    assert os.readlink(REPO_ROOT / ".claude" / "skills" / SKILL) == f"../../skills/{SKILL}"


def test_gh_env_is_registered_once_as_the_installer_writes_it() -> None:
    entries = [h for h in _session_start() if h["command"].endswith("# gh-env")]
    assert len(entries) == 1, entries
    assert entries[0]["command"] == GH_ENV_COMMAND
    assert entries[0]["timeout"] == 5


def _refresh_entry() -> dict:
    (entry,) = [h for h in _session_start() if REFRESH_HOOK.name in h["command"]]
    return entry


def _run_refresh_registration(tmp_path: Path, env_text: str | None) -> Path:
    """Run the registered command as the harness does, against a stand-in hook that
    records the token and the git config its environment carries."""
    project = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(project)], check=True)
    if env_text is not None:
        (project / ".env").write_text(env_text)
    stand_in = project / REFRESH_HOOK
    stand_in.parent.mkdir(parents=True)
    stand_in.write_text(
        "#!/usr/bin/env bash\n"
        'printf %s "${GH_TOKEN-}" > "$CLAUDE_PROJECT_DIR/seen"\n'
        'printf %s "${GIT_CONFIG_COUNT-}" > "$CLAUDE_PROJECT_DIR/config-count"\n'
        'git config --get-all credential.helper > "$CLAUDE_PROJECT_DIR/helpers" || true\n'
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GH_TOKEN", "GITHUB_TOKEN") and not k.startswith("GIT_CONFIG_")
    }
    env |= HERMETIC_GIT | {"CLAUDE_PROJECT_DIR": str(project)}
    subprocess.run(["bash", "-c", _refresh_entry()["command"]], env=env, cwd=project, check=True)
    return project


def test_the_refresh_registration_is_the_installers_own() -> None:
    """No prefix: re-running ``install-refresh.sh`` changes nothing it owns."""
    entry = _refresh_entry()
    assert entry["command"] == REFRESH_COMMAND
    assert entry["timeout"] == 120


def test_the_refresh_registration_exports_no_token_and_no_git_config(tmp_path: Path) -> None:
    """``.env``'s token stays in ``.env`` for the hook to read; nothing scopes git."""
    project = _run_refresh_registration(tmp_path, f"GH_TOKEN={NASTY}\n")
    assert (project / "seen").read_text() == ""
    assert (project / "config-count").read_text() == ""
    assert (project / "helpers").read_text() == ""
    assert not (project / "pwned").exists()


def test_the_refresh_hook_still_runs_without_a_token(tmp_path: Path) -> None:
    """It reinstalls the doctor every session, token or not."""
    project = _run_refresh_registration(tmp_path, None)
    assert (project / "seen").read_text() == ""

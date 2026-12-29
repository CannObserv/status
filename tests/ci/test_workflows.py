"""Drift tests for .github/workflows/ — the gates that run unattended.

Every other check in this repo is something a human or agent chose to run.
These workflows are the only ones that fire on their own, so the conditions
that make them meaningful have to be asserted somewhere that fails loudly.

The first thing asserted is that each gate still *does* something: a `test`
job that installs dependencies and stops would satisfy every other check in
this file, and "present in form, doing nothing" is precisely what notifier#27 was
filed about. The rest are conditions a reader cannot see in the YAML:

* **Both databases must be named with a ``_test`` suffix.** ``db_safety``
  matches the suffix, not a substring, and every connection crosses it,
  ``alembic/env.py``'s included (#15). A Postgres holding one named ``status``
  fails the whole suite at fixture setup, or the migrations job at
  ``upgrade head``, with what reads like a security refusal rather than the
  config typo it is.
* **The migrations job needs its own database.** ``tests/conftest.py`` builds
  schema with ``Base.metadata.create_all``; pointing ``alembic upgrade head``
  at a database pytest has touched fails on "relation already exists".
* **The interpreter must be pinned.** ``[tool.coverage.run] core = "sysmon"``
  falls back silently on CPython < 3.12 and reports ~6 points low against a
  live ``fail_under = 80`` (issue notifier#27).
* **Dependencies must install from the lockfile.** ``coverage`` is pinned
  nowhere in ``pyproject.toml`` but sysmon needs >= 7.10, so an unlocked
  resolve can change what the coverage gate measures.
* **Only one step may skip, and only on a pull request** (#133). shipping-work's
  ``push.sh`` posts ``gate/local`` after the local gate passed on the head it
  pushed, and ``test`` then skips ``Run tests``. A bot's or a fork's PR never
  skips, and nor does a push to ``main``: that run is the one ``deploy.sh``
  reads (#11). ``lint`` and ``migrations`` never skip; the local gate runs no
  alembic.
* **No image is pulled from Docker Hub** (#208, gregoryfoster/skills#793).
  When ``auth.docker.io`` fails, every pull fails at *Initialize containers*,
  before any step runs. That turns ``main`` red and blocks ``deploy.sh``
  with nothing wrong in the code.
* **Nor does a database hang on one registry** (#228, gregoryfoster/skills#854).
  ``services:`` takes one image, and ECR Public refuses pulls too. A step runs
  ``scripts/ci_service.sh``, which tries a second registry when the first
  refuses. The script is the vendored skill's, never edited here.
"""

import hashlib
import os
import re
import shlex
import subprocess
import warnings
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"
#: Starts a job's database, from a second registry when the first refuses (#228).
SERVICE = REPO_ROOT / "scripts" / "ci_service.sh"

# PyYAML resolves a bare `on:` key to the boolean True (the YAML 1.1 "Norway
# problem"). GitHub Actions means the string. Look up both rather than
# quoting the key in the workflow, which would be unidiomatic there.
ON = True


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def triggers(doc: dict) -> dict:
    return doc.get(ON, doc.get("on"))


def steps(job: dict) -> list[dict]:
    return job.get("steps", [])


def run_lines(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in steps(job))


def run_tokens(job: dict) -> list[str]:
    """Every run line split into shell words.

    Token-level, not substring: `"-m" in run_lines(job)` also matches
    `--no-modify-path` and would fail a step about something else entirely
    with a message about marker expressions.
    """
    return [token for step in steps(job) for token in shlex.split(step.get("run", ""))]


def only_step(job: dict, **match) -> dict:
    found = [s for s in steps(job) if all(s.get(k) == v for k, v in match.items())]
    assert len(found) == 1, f"{match}: {len(found)} steps"
    return found[0]


def postgres(job: dict) -> dict:
    return only_step(job, id="postgres")


def service_options(job: dict, option: str) -> list[str]:
    """Every value the job's Postgres step gives ci_service.sh for *option*."""
    words = shlex.split(postgres(job)["run"])
    return [value for word, value in zip(words, words[1:]) if word == option]


def service_env(job: dict) -> dict:
    return dict(pair.split("=", 1) for pair in service_options(job, "--env"))


@pytest.fixture(scope="module")
def ci() -> dict:
    return load(CI)


def test_ci_workflow_exists():
    assert CI.is_file(), "the repo's only automated correctness gate"


def test_ci_fires_on_push_to_main(ci):
    """The trigger that matters: main's push run is the only one deploy.sh
    reads (#11), and the only run a merge made on GitHub gets.

    A pull_request-only gate would leave what is deployed untested — the
    shape of notifier#27.
    """
    assert "main" in triggers(ci)["push"]["branches"]


def test_ci_also_covers_pull_requests_and_manual_runs(ci):
    on = triggers(ci)
    assert "main" in on["pull_request"]["branches"]
    assert "workflow_dispatch" in on


def test_ci_never_cancels_a_run_on_main(ci):
    """Superseding a PR run is free; superseding main's loses that commit's
    only signal, and on this VM main is what is deployed."""
    concurrency = ci["concurrency"]
    assert "github.event_name == 'pull_request'" in str(concurrency["cancel-in-progress"])
    assert "github.head_ref || github.ref" in concurrency["group"]


def test_ci_takes_read_only_permissions(ci):
    """Read-only, and only what is read: the checkout, and the commit statuses
    the attest step asks about (#133). No job widens it."""
    grants = ci["permissions"]
    assert set(grants) == {"contents", "statuses"}
    assert set(grants.values()) == {"read"}
    for name, job in ci["jobs"].items():
        assert "permissions" not in job, name


def test_every_run_block_splits_into_shell_words(ci):
    """tests/ci reads `run:` as shell words. A comment inside one is a shell
    comment shlex can't skip, so an apostrophe in it (`context's`) is an
    unbalanced quote that errors every test touching that job. Comments go in
    YAML, above the step (#133; watcher's finding on gregoryfoster/skills#688).
    """
    for name, job in ci["jobs"].items():
        for step in steps(job):
            run = step.get("run", "")
            shlex.split(run)
            assert not any(line.lstrip().startswith("#") for line in run.splitlines()), (
                f"{name}: {step.get('name', step.get('id'))} carries a comment in run:"
            )


def test_ci_runs_lint_test_and_migrations(ci):
    assert {"lint", "test", "migrations"} <= set(ci["jobs"])


def test_lint_names_its_own_failure(ci):
    """Separate steps, so a red run says whether it was style or format."""
    runs = [step["run"] for step in steps(ci["jobs"]["lint"]) if "ruff" in step.get("run", "")]
    assert "uv run ruff check ." in runs
    assert "uv run ruff format --check ." in runs


def test_test_job_database_carries_the_non_production_suffix(ci):
    """`db_safety` matches the suffix; any other name fails all 240 tests."""
    name = service_env(ci["jobs"]["test"])["POSTGRES_DB"]
    assert name.endswith("_test"), (
        f"{name!r} reads as production to src/core/db_safety.py, which every "
        f"connection path crosses"
    )


def test_test_job_passes_that_database_as_test_database_url(ci):
    job = ci["jobs"]["test"]
    assert service_env(job)["POSTGRES_DB"] in job["env"]["TEST_DATABASE_URL"]


def test_test_job_actually_runs_the_suite(ci):
    """The absence checks below say what the step must not carry. This one
    says the step exists at all.

    Without it the whole file is satisfiable by a `test` job that installs
    dependencies and stops — present in form, doing nothing, which is the
    exact failure notifier#27 was filed about.
    """
    assert "uv run pytest" in run_lines(ci["jobs"]["test"])


def test_test_job_does_not_restate_the_marker_expression(ci):
    """`-m 'not integration'` is already in addopts. A second spelling on the
    command line overrides rather than composes, and can drift."""
    assert "-m" not in run_tokens(ci["jobs"]["test"])


def test_migrations_job_uses_a_database_pytest_never_touches(ci):
    """conftest's create_all would leave tables behind and break upgrade head."""
    test_db = service_env(ci["jobs"]["test"])["POSTGRES_DB"]
    migrations_db = service_env(ci["jobs"]["migrations"])["POSTGRES_DB"]
    assert migrations_db != test_db


def test_migrations_job_database_carries_the_non_production_suffix(ci):
    """alembic crosses `db_safety` too (#15), and the job has no opt-in."""
    job = ci["jobs"]["migrations"]
    name = service_env(job)["POSTGRES_DB"]
    assert name.endswith("_test"), f"{name!r} reads as production to alembic/env.py"
    assert job["env"]["DATABASE_URL"].endswith(f"/{name}")


def test_migrations_job_builds_from_scratch_and_checks_for_drift(ci):
    """The one gate the suite structurally cannot be: conftest builds schema
    with create_all, so a broken migration chain surfaces only on deploy."""
    runs = run_lines(ci["jobs"]["migrations"])
    assert "alembic upgrade head" in runs
    assert "alembic check" in runs


def test_no_job_carries_the_production_opt_in(ci):
    """The opt-in belongs to the live units, deploy.sh's commands against
    live, and deliberate hand-run operations. CI opens only ``_test``
    databases, alembic included, so no job needs it — and none may grow one.

    Checked against the parsed workflow, not the raw text: ci.yml explains in
    a comment why the flag is absent, and matching raw text would make that
    comment fail the test it documents.
    """
    from src.core import db_safety

    flag = db_safety.ALLOW_PROD_ENV_VAR
    assert flag not in ci.get("env", {})
    for name, job in ci["jobs"].items():
        assert flag not in job.get("env", {}), name
        for step in steps(job):
            assert flag not in step.get("env", {}), name
            assert flag not in step.get("run", ""), name


@pytest.mark.parametrize("workflow", [CI], ids=["ci"])
def test_every_workflow_pins_the_interpreter(workflow):
    """sysmon falls back silently below 3.12 and reports ~6 points low."""
    doc = load(workflow)
    for name, job in doc["jobs"].items():
        pinned = [
            step
            for step in steps(job)
            if "setup-uv" in step.get("uses", "") and step.get("with", {}).get("python-version")
        ]
        assert pinned, f"{workflow.name}:{name} does not pin python-version"


@pytest.mark.parametrize("workflow", [CI], ids=["ci"])
def test_every_job_installs_from_the_lockfile(workflow):
    """`coverage` is pinned nowhere in pyproject but sysmon needs >= 7.10, so
    an unlocked resolve can change what the coverage gate measures.

    Walks parsed steps rather than grepping the file: raw text waves through
    `uv sync --no-dev`, misses a trailing `uv sync` with no newline after it,
    and cannot tell that *every* job installs this way.
    """
    for name, job in load(workflow)["jobs"].items():
        syncs = [
            shlex.split(step["run"])
            for step in steps(job)
            if step.get("run", "").startswith("uv sync")
        ]
        assert syncs, f"{workflow.name}:{name} installs nothing"
        for tokens in syncs:
            assert "--locked" in tokens, f"{workflow.name}:{name} runs {' '.join(tokens)}"


@pytest.mark.parametrize("workflow", [CI], ids=["ci"])
def test_every_job_bounds_its_own_runtime(workflow):
    """GitHub's default is 360 minutes. A wedged `uv sync` or a postgres that
    never comes up would burn six hours before anyone noticed; these runs
    finish in under a minute."""
    for name, job in load(workflow)["jobs"].items():
        assert job.get("timeout-minutes"), f"{workflow.name}:{name} has no timeout"


#: The jobs that need a database.
DATABASE_JOBS = ("test", "migrations")


@pytest.mark.parametrize("job_name", DATABASE_JOBS)
def test_database_jobs_start_postgres_through_ci_service(ci, job_name):
    """Said outright: with no `services:` left, the Docker Hub guard below
    would pass on a job that asks for no image at all (#228)."""
    job = ci["jobs"][job_name]
    script, *_ = shlex.split(postgres(job)["run"])[1:]
    assert script == "$GITHUB_WORKSPACE/scripts/ci_service.sh"
    assert service_options(job, "--image") == ["postgres:16"]
    assert service_options(job, "--publish") == ["5432:5432"]


def test_no_job_uses_services(ci):
    """`services:` takes one image: its registry refusing the pull fails the
    job before any step runs, and `main` has no verdict (#228)."""
    assert [name for name, job in ci["jobs"].items() if "services" in job] == []


@pytest.mark.parametrize("job_name", DATABASE_JOBS)
def test_database_services_are_waited_for(ci, job_name):
    """Without a health check the job races container startup, and the failure
    surfaces as an intermittent red — the hardest kind to attribute. Over TCP
    (`-h`): while the image initialises, a temporary server answers on the
    socket alone, then stops."""
    job = ci["jobs"][job_name]
    (check,) = service_options(job, "--health-cmd")
    env = service_env(job)
    assert shlex.split(check) == [
        *("pg_isready", "-h", "127.0.0.1"),
        *("-U", env["POSTGRES_USER"], "-d", env["POSTGRES_DB"]),
    ]


@pytest.mark.parametrize("job_name", DATABASE_JOBS)
def test_the_database_starts_before_anything_uses_it(ci, job_name):
    job = steps(ci["jobs"][job_name])
    users = [i for i, s in enumerate(job) if re.search(r"pytest|alembic", s.get("run", ""))]
    assert job.index(postgres(ci["jobs"][job_name])) < min(users)


@pytest.mark.parametrize("job_name", DATABASE_JOBS)
def test_database_jobs_log_lock_waits(ci, job_name):
    """Off by default in Postgres 16, and then the log printed after a timeout
    says nothing about the lock a stuck test waited on (#239). Right after the
    start, so before anything can wait. Without ON_ERROR_STOP, psql goes on
    past a failed `-c` and exits 0."""
    job = ci["jobs"][job_name]
    step = only_step(job, name="log lock waits")
    assert steps(job).index(step) == steps(job).index(postgres(job)) + 1
    assert shlex.split(step["run"]) == [
        *("docker", "exec", *service_options(job, "--name")),
        *("psql", "-U", service_env(job)["POSTGRES_USER"], "-d", "postgres"),
        *("-v", "ON_ERROR_STOP=1"),
        *("-c", "ALTER SYSTEM SET log_lock_waits = on"),
        *("-c", "SELECT pg_reload_conf()"),
    ]


@pytest.mark.parametrize("job_name", DATABASE_JOBS)
def test_a_job_that_does_not_pass_prints_postgres_log(ci, job_name):
    """`services:` printed it when the job ended; a step's container doesn't.
    Last, so that any step's failure reaches it. `!success()`, not `failure()`:
    GitHub cancels a job that reaches `timeout-minutes`, and `failure()` is
    false in a cancelled job (#239)."""
    job = ci["jobs"][job_name]
    step = only_step(job, name="Postgres's log")
    assert step == steps(job)[-1]
    assert step["if"] == "${{ !success() && steps.postgres.outcome == 'success' }}"
    assert shlex.split(step["run"]) == ["docker", "logs", *service_options(job, "--name")]


# Docker Hub (#208), ported from init-project-fastapi's test-ci-workflow.py
# (gregoryfoster/skills#793, #797, #854). Credentials don't help: they ask the
# same token service. ci_service.sh picks the registries for an image a step
# starts; for any other Official Image, public.ecr.aws/docker/library/<name>
# serves the same one, anonymously.

DOCKER_HUB = {
    "docker.io",
    "index.docker.io",
    "registry-1.docker.io",
    "registry.hub.docker.com",
}
#: An image this repo pulls from Docker Hub on purpose, the reason beside it.
DOCKER_HUB_ALLOWED: set[str] = set()
HUB_ADVICE = (
    "pulled from Docker Hub, whose auth outages fail the job before any step "
    "runs; use another registry or name it in DOCKER_HUB_ALLOWED"
)


def registry(image: str) -> str:
    """Where an image is pulled from, by Docker's reference grammar: the first
    component names a registry only with a `.`, `:` or capital in it, or as
    `localhost` (distribution/reference's splitDockerDomain)."""
    first, slash, _ = image.partition("/")
    named = "." in first or ":" in first or first != first.lower()
    if slash and (named or first == "localhost"):
        return first
    return "docker.io"


def images(doc: dict) -> list[tuple[str, str]]:
    """Every image a job pulls before its steps run: container, services and
    `docker://` steps, as (where, image)."""
    found = []
    for job_id, job in doc["jobs"].items():
        container = job.get("container")
        if container:
            image = container.get("image") if isinstance(container, dict) else container
            found.append((f"{job_id}.container", image))
        for svc_id, svc in (job.get("services") or {}).items():
            image = svc.get("image") if isinstance(svc, dict) else svc
            found.append((f"{job_id}.services.{svc_id}", image))
        for step in steps(job):
            uses = str(step.get("uses", ""))
            if uses.startswith("docker://"):
                found.append((f"{job_id}.uses", uses.removeprefix("docker://")))
    # GitHub starts no service, and pulls nothing, for an empty image.
    return [(where, str(image)) for where, image in found if image]


def asked_images(doc: dict) -> list[tuple[str, str]]:
    """Every `--image` a step gives ci_service.sh, as (where, image). An
    expression reads as `$EXPR`, which the script takes in a tag only. An image
    in a step's own `docker run` or `docker pull` isn't read."""
    found = []
    for job_id, job in doc["jobs"].items():
        for step in steps(job):
            run = str(step.get("run", ""))
            if SERVICE.name not in run:
                continue
            run = re.sub(r"\$\{\{.*?\}\}", "$EXPR", run).replace("\\\n", " ")
            words = shlex.split(run, comments=True)
            asked = [value for word, value in zip(words, words[1:]) if word == "--image"]
            found += [(f"{job_id}.{SERVICE.name}", image) for image in asked or [""]]
    return found


def service_pulls(doc: dict, script: Path = SERVICE) -> list[tuple[str, str]]:
    """What ci_service.sh would pull for each step that runs it, by its own
    answer, so an edit to its registries is read too. A refusal fails."""
    pulled = []
    for where, image in asked_images(doc):
        asked = subprocess.run(
            ["bash", str(script), "--refs", image], capture_output=True, text=True
        )
        assert asked.returncode == 0, f"{where}: {asked.stderr.strip()}"
        pulled += [(where, ref) for ref in asked.stdout.split()]
    return pulled


def unreadable(image: str) -> bool:
    """An expression where the registry is named: nothing in the file says
    where it pulls from. One past the first `/` leaves the registry readable."""
    return "${{" in image.partition("/")[0]


def from_docker_hub(image: str) -> bool:
    if image in DOCKER_HUB_ALLOWED:
        return False
    return unreadable(image) or registry(image) in DOCKER_HUB


@pytest.mark.parametrize(
    ("image", "hub"),
    [
        ("postgres:16", True),
        ("library/postgres:16", True),
        ("docker.io/library/postgres:16", True),
        ("registry-1.docker.io/library/postgres:16", True),
        ("${{ vars.REGISTRY }}/postgres:16", True),
        ("public.ecr.aws/docker/library/postgres:16", False),
        ("ghcr.io/owner/image:1", False),
        ("localhost/image:1", False),
        ("localhost:5000/image:1", False),
        ("public.ecr.aws/${{ vars.REPO }}:16", False),
    ],
)
def test_docker_hub_is_read_by_the_reference_grammar(image, hub):
    """A bare name and `library/` resolve to Docker Hub as surely as
    `docker.io/` does."""
    assert from_docker_hub(image) is hub


@pytest.mark.parametrize("workflow", sorted(WORKFLOWS.glob("*.y*ml")), ids=lambda p: p.stem)
def test_no_image_is_pulled_from_docker_hub(workflow):
    """Every workflow, not just ci.yml: the next one added is covered the day
    it appears."""
    doc = load(workflow)
    hub = [
        f"{where}: {image}{' (registry not readable from the file)' if unreadable(image) else ''}"
        for where, image in images(doc) + service_pulls(doc)
        if from_docker_hub(image)
    ]
    assert not hub, f"{workflow.name}: {HUB_ADVICE}: {'; '.join(hub)}"


def asking(image: str) -> dict:
    """A workflow whose one step asks ci_service.sh for *image*."""
    run = f'bash "$GITHUB_WORKSPACE/scripts/ci_service.sh" --image {image} --name db'
    return {"jobs": {"test": {"steps": [{"run": run}]}}}


def test_the_guard_reads_what_ci_service_would_pull(tmp_path):
    """Two registries, neither Docker Hub; and a copy edited to try Docker Hub
    is seen, since the script is asked rather than assumed."""
    pulled = [image for _, image in service_pulls(asking("postgres:16"))]
    assert pulled == [
        "mirror.gcr.io/library/postgres:16",
        "public.ecr.aws/docker/library/postgres:16",
    ]
    assert not any(from_docker_hub(image) for image in pulled)

    edited = tmp_path / SERVICE.name
    edited.write_text(SERVICE.read_text().replace("mirror.gcr.io/library/", "docker.io/library/"))
    pulled = [image for _, image in service_pulls(asking("postgres:16"), edited)]
    assert [from_docker_hub(image) for image in pulled] == [True, False]


@pytest.mark.parametrize("image", ["docker.io/library/postgres:16", "${{ vars.IMAGE }}", "''"])
def test_ci_service_is_never_told_the_registry(image):
    """A Docker Hub name, or an image nothing in the file states, is refused."""
    with pytest.raises(AssertionError, match="is not <name:tag>|is no Official Image"):
        service_pulls(asking(image))


# The scripts copied from init-project-fastapi (#228, gregoryfoster/skills#854,
# #877). The skill's own guard skips a copy that is missing, or that has lost
# its marker, since a repo may have a script of its own by that name. Here a
# job runs each, so both fail.

VENDORED = "skills-vendor/*/skills/init-project-fastapi/assets"
COPIED = ("ci_service.sh",)


def marker(name: str) -> str:
    return f"# init-project-fastapi-{Path(name).stem.replace('_', '-')}"


def copy_version(text: str, mark: str) -> int:
    """A copied script's version; 0 for one from before it had a marker."""
    found = re.search(rf"(?m)^{mark}: version (\d+)$", text)
    return int(found[1]) if found else 0


def is_declared_own(text: str, mark: str) -> bool:
    """Whether the marker lines were replaced by a reason to keep an edit."""
    return re.search(rf"(?m)^{mark}: this repo's own, [^\s<]", text) is not None


def is_unedited(text: str, mark: str) -> bool:
    """Whether the text hashes to the digest it records, that digest zeroed."""
    line = re.compile(rf"(?m)^({mark}-sha256: )(.*)$")
    recorded = line.search(text)
    digest = hashlib.sha256(line.sub(rf"\g<1>{'0' * 64}", text).encode()).hexdigest()
    return recorded is not None and recorded[2] == digest


@pytest.mark.parametrize("name", COPIED)
def test_a_copied_script_is_the_skills_own_and_current(name):
    """A copy is never edited here: the next one would drop the edit. A lag
    only warns, so a submodule bump's own PR stays green, and it's seen only
    where skills-vendor/ is checked out, which CI doesn't do. The script's
    header calls this file tests/ci/test_ci_workflow.py, its name upstream."""
    text = (REPO_ROOT / "scripts" / name).read_text(encoding="utf-8")
    mark = marker(name)
    if is_declared_own(text, mark):
        pytest.skip(f"scripts/{name} is declared this repo's own")
    assert is_unedited(text, mark), (
        f"{name} was edited by hand: restore it from {VENDORED}/{name}, and raise the "
        "change on gregoryfoster/skills. To keep the edit, put this in place of its marker "
        f"lines: {mark}: this repo's own, <reason>"
    )
    mine = copy_version(text, mark)
    for path in sorted(REPO_ROOT.glob(f"{VENDORED}/{name}")):
        theirs = copy_version(path.read_text(encoding="utf-8"), mark)
        if theirs > mine:
            warnings.warn(
                f"scripts/{name} is version {mine}, the vendored skill's is version {theirs}: "
                f"cp {path.relative_to(REPO_ROOT)} scripts/{name}",
                stacklevel=1,
            )


def test_a_hand_edit_of_a_copied_script_is_seen():
    """One changed line, a dropped digest and a whole rewrite each read as
    edited. Only a reason, not the placeholder, declares a copy our own."""
    mark = marker("a_script.sh")
    zeroed = f"#!/usr/bin/env bash\n{mark}: version 3\n{mark}-sha256: {'0' * 64}\necho hi\n"
    signed = zeroed.replace("0" * 64, hashlib.sha256(zeroed.encode()).hexdigest())
    assert is_unedited(signed, mark)
    assert copy_version(signed, mark) == 3
    assert not is_unedited(signed.replace("echo hi", "echo ho"), mark)
    assert not is_unedited(re.sub(rf"(?m)^{mark}-sha256: .*\n", "", signed), mark)
    assert not is_unedited("echo rewritten\n", mark)

    assert not is_declared_own(signed, mark)
    assert not is_declared_own(f"{mark}: this repo's own, <reason>\n", mark)
    assert is_declared_own(f"{mark}: this repo's own, it needs a third registry\n", mark)


# The local-gate attestation (#133, gregoryfoster/skills#688).

#: The heavy tier's `if:`, term by term, as shipping-work's reference gives it.
SKIP_TERMS = (
    "steps.attest.outputs.attested != 'yes'",
    "(github.event_name != 'push' && github.event_name != 'pull_request')",
    "startsWith(github.ref, 'refs/tags/')",
    "github.event_name == 'pull_request'",
    "github.event.pull_request.user.type == 'Bot'",
    "github.event.pull_request.head.repo.full_name != github.repository",
)

#: The shell Actions runs a bash `run:` with.
ACTIONS_BASH = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]


def attest_step(ci: dict) -> dict:
    return only_step(ci["jobs"]["test"], id="attest")


def run_tests_step(ci: dict) -> dict:
    return only_step(ci["jobs"]["test"], name="Run tests")


def test_attest_step_reads_gate_local_on_the_pr_head(ci):
    """On pull_request, github.sha is the merge commit, which nobody gated;
    the combined status keeps each context's latest state only."""
    step = attest_step(ci)
    assert step["env"]["HEAD"] == "${{ github.event.pull_request.head.sha || github.sha }}"
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    run = step["run"]
    assert "commits/$HEAD/status?per_page=100" in run
    assert '.context == "gate/local" and .state == "success"' in run
    assert "$GITHUB_OUTPUT" in run


def test_attest_step_reads_only_on_pull_requests(ci):
    """main's push run is a merge GitHub made, with no status, and the run
    deploy.sh reads (#11): reading there could skip nothing, and a refused read
    would fail main's `test`. Unset reads as not attested."""
    assert attest_step(ci)["if"] == "github.event_name == 'pull_request'"


def test_attest_step_runs_before_the_suite(ci):
    job = steps(ci["jobs"]["test"])
    assert job.index(attest_step(ci)) < job.index(run_tests_step(ci))


def test_the_suite_skips_only_when_attested_on_a_humans_pr(ci):
    """Every term of the reference's `if:`: an attested push or pull request,
    never a tag, a bot's PR (Dependabot) or a fork's."""
    condition = " ".join(run_tests_step(ci)["if"].split())
    for term in SKIP_TERMS:
        assert term in condition, term
    assert run_tests_step(ci)["run"] == "uv run pytest"


def test_nothing_else_can_skip(ci):
    """Step-level: a skipped step leaves `test` success. lint and migrations
    never skip (the local gate runs no alembic), and no job carries an `if:`.
    Postgres's log runs only when the job doesn't pass, so it skips no check."""
    allowed = {
        "lint": set(),
        "test": {"attest", "Run tests", "Postgres's log"},
        "migrations": {"Postgres's log"},
    }
    for name, job in ci["jobs"].items():
        assert "if" not in job, name
        conditional = {s.get("id") or s.get("name") for s in steps(job) if "if" in s}
        assert conditional == allowed[name], name


@pytest.mark.parametrize(
    ("answer", "attested"), [("1", "yes"), ("2", "yes"), ("0", "no")], ids=["one", "two", "none"]
)
def test_attest_step_writes_and_logs_its_verdict(ci, tmp_path, answer, attested):
    out, called = run_attest(ci, tmp_path, f'echo "$*" >"$CALLED"; echo {answer}')
    assert out == f"attested={attested}\n"
    assert "repos/CannObserv/status/commits/0123abc/status?per_page=100" in called


def test_a_refused_read_fails_the_step_loudly(ci, tmp_path):
    """Never a silent skip: the step fails, and writes no verdict."""
    with pytest.raises(subprocess.CalledProcessError):
        run_attest(ci, tmp_path, 'echo "HTTP 403" >&2; exit 1')
    assert (tmp_path / "output").read_text() == ""


def run_attest(ci: dict, tmp_path: Path, gh_body: str) -> tuple[str, str]:
    """Run the attest step's script as Actions would, against a stub `gh`.

    Returns what it wrote to $GITHUB_OUTPUT and the stub's arguments; asserts
    the verdict was logged too.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"#!/usr/bin/env bash\n{gh_body}\n")
    gh.chmod(0o755)
    output = tmp_path / "output"
    output.write_text("")
    called = tmp_path / "called"
    script = attest_step(ci)["run"].replace("${{ github.repository }}", "CannObserv/status")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HEAD": "0123abc",
        "GITHUB_OUTPUT": str(output),
        "CALLED": str(called),
    }
    result = subprocess.run(
        [*ACTIONS_BASH, script], env=env, capture_output=True, text=True, check=True
    )
    written = output.read_text()
    assert written in result.stdout, "the verdict is logged, not only written"
    return written, called.read_text()

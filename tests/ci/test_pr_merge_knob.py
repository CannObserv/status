"""Tests for ``.skills/pr_merge``: a ``pr``-mode ship merges on green CI.

Nobody reviews this repo's PRs; the operator merges once CI is green. With
``on-green``, shipping-work's ``pr-merge.sh merge`` waits for every check on
the pushed head, merges, and runs the post-merge pass in the same "ship it"
(gregoryfoster/skills#760). Absent, the ship stops at "PR open, awaiting
review".

The first tests hold the file, read with the script's grammar (whole-line
``#`` comments and blank lines dropped, one word): CI checks out no
submodule, so it can't run the script. The others run the vendored
``pr-merge.sh mode`` against a scratch repo carrying this knob, and no knob
as the control, so a submodule bump that renames the knob or its value fails
a local run. They skip until the vendored skills include #760.
"""

import os
import subprocess
from pathlib import Path

import pytest

from tests.ci.test_dependencies import REPO_ROOT

KNOB = REPO_ROOT / ".skills" / "pr_merge"
PR_MERGE = REPO_ROOT / "skills" / "shipping-work" / "scripts" / "pr-merge.sh"


def configured(text: str) -> list[str]:
    """The knob's words as ``pr-merge.sh mode`` reads them."""
    lines = [line.strip() for line in text.splitlines()]
    return [word for line in lines if line and not line.startswith("#") for word in line.split()]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("on-green\n", ["on-green"]),
        ("# merge on green CI\n\n  on-green  \n", ["on-green"]),
        ("", []),
        ("# only a comment\n", []),
    ],
)
def test_configured_reads_as_the_script_does(text: str, expected: list[str]):
    """Comments and blank lines aren't values; whitespace around one is dropped."""
    assert configured(text) == expected


def test_knob_reads_on_green():
    """Tracked, so every clone's ``pr``-mode ship merges on green."""
    assert configured(KNOB.read_text()) == ["on-green"]


def test_merge_mode_is_pr():
    """``on-green`` only adds to ``pr`` mode; under ``direct`` it does nothing."""
    assert configured((REPO_ROOT / ".skills" / "merge_mode").read_text()) == ["pr"]


def isolated(home: Path) -> dict[str, str]:
    """An env for the scratch repo: the caller's PATH, no ``GIT_*``, ``home`` as HOME."""
    return {"PATH": os.environ["PATH"], "HOME": str(home)}


def mode(tmp_path: Path, knob: str | None) -> subprocess.CompletedProcess[str]:
    """Run the vendored ``pr-merge.sh mode`` in a scratch primary carrying ``knob``."""
    primary = tmp_path / "primary"
    (primary / ".skills").mkdir(parents=True)
    if knob is not None:
        (primary / ".skills" / "pr_merge").write_text(knob)
    env = isolated(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=primary, env=env, check=True)
    return subprocess.run(
        ["bash", str(PR_MERGE), "mode"],
        cwd=primary,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


needs_vendor = pytest.mark.skipif(
    not PR_MERGE.is_file(), reason="skills-vendor without pr-merge.sh (CI, or before skills#760)"
)


@needs_vendor
def test_pr_merge_reads_this_knob_as_on_green(tmp_path: Path):
    """The vendored reader takes this file as ``on-green``."""
    out = mode(tmp_path, KNOB.read_text())
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "on-green"


@needs_vendor
def test_pr_merge_reads_no_knob_as_review(tmp_path: Path):
    """The control: no file is ``review``, so the test above reaches the knob."""
    out = mode(tmp_path, None)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "review"

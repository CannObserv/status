"""Tests for ``.skills/patching-hosts``: ``bulk-factor`` (#115), the backup (#220),
the third-party origins (#250).

``apply.sh`` budgets the bulk at ``bulk_factor`` times its dry run, 3 when the
knob has no line. This host's bulks ran 2.9x and 3.1x, so the knob sets 3.5.

A patch run's recovery point is the nightly backup, so the knob is held to the
units in ``deploy/``: a changed schedule, timeout or timer fails here, not on
the day of a run. ``tests/core/test_backup.py`` holds the ``object=`` pattern to
the job's real log line.

Most tests hold the file itself, parsed with the reader's grammar (whole-line
``#`` comments and blank lines dropped, whitespace-split): CI checks out no
submodule, so it can't run the reader. The others run ``read-knob.sh`` where the
vendored skill is checked out, so a grammar change in a submodule bump fails a
local run.
"""

import json
import re
import subprocess
from fnmatch import fnmatchcase

import pytest

from tests.ci.test_dependencies import REPO_ROOT
from tests.deploy.test_backup_units import SERVICE, TIMER, seconds, values
from tests.deploy.test_nodesource import APT, stanzas

KNOB = REPO_ROOT / ".skills" / "patching-hosts"
READ_KNOB = REPO_ROOT / "skills" / "patching-hosts" / "scripts" / "read-knob.sh"

#: ``_knob-lib.sh``'s pattern for the value (gregoryfoster/skills#556): 1 to 99.99,
#: at most two decimals.
BULK_FACTOR = re.compile(r"^[1-9][0-9]?([.][0-9][0-9]?)?$")


def tokens(line: str) -> list[str]:
    """One line's words, as ``_knob_parse_file`` reads them.

    A trailing ``\\r`` dropped; a comment cut at the first ``#`` at the start or
    after whitespace; then split on spaces and tabs alone, as ``read -a`` does.
    """
    line = re.split(r"(?:^|[ \t])#", line.removesuffix("\r"), maxsplit=1)[0]
    return [t for t in re.split(r"[ \t]+", line) if t]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("bulk-factor 3.5", ["bulk-factor", "3.5"]),
        ("bulk-factor 3.5\r", ["bulk-factor", "3.5"]),
        ("\tbulk-factor  3.5  # 3.1x on 2026-11-13", ["bulk-factor", "3.5"]),
        ("# bulk-factor 3.5", []),
        ("health curl http://h/#frag", ["health", "curl", "http://h/#frag"]),
        ("bulk-factor 3.5\x0b", ["bulk-factor", "3.5\x0b"]),
    ],
)
def test_tokens_splits_as_the_reader_does(line: str, expected: list[str]):
    """A comment the reader cuts isn't a value; a character it refuses isn't a space."""
    assert tokens(line) == expected


def lines_of(directive: str) -> list[tuple[int, list[str]]]:
    """Each ``directive`` line's values, by line number, as the reader tokenises it."""
    found = []
    for number, line in enumerate(KNOB.read_bytes().decode().split("\n"), start=1):
        words = tokens(line)
        if words and words[0] == directive:
            found.append((number, words[1:]))
    return found


def excepted(kind: str) -> set[str]:
    """What the knob's ``exception <kind>:<name>`` lines name, whatever their date."""
    whats = [words[0] for _, words in lines_of("exception")]
    return {what.removeprefix(f"{kind}:") for what in whats if what.startswith(f"{kind}:")}


def minutes(clock: str) -> int:
    """``HH:MM`` as minutes after midnight."""
    hours, mins = clock.split(":")
    return int(hours) * 60 + int(mins)


def test_knob_sets_bulk_factor_3_5_once():
    """One line, one well-formed value: a second would override the first unseen."""
    lines = lines_of("bulk-factor")
    assert len(lines) == 1, lines
    _, values = lines[0]
    assert values == ["3.5"]
    assert BULK_FACTOR.fullmatch(values[0])


def test_only_production_is_captured():
    """Nothing in the other two needs recovering (the owner, 2026-12-23), and each
    needs its exception: dropped from ``datastore`` alone, it is a finding."""
    assert [words for _, words in lines_of("datastore")] == [
        ["postgres", "postgresql@16-main", "status"]
    ]
    assert excepted("database") == {"status_dev", "status_test"}


def test_the_nightly_backup_is_the_recovery_point():
    """The unit ``deploy/`` ships, for the datastore the knob declares."""
    ((_, (unit, datastore, pattern)),) = lines_of("backup")
    assert unit == SERVICE.name
    assert datastore == "postgresql@16-main"
    assert pattern.startswith("object=")
    assert re.compile(r"(?<!\\)\((?!\?)").findall(pattern) == ["("], "one capture group"


def test_no_step_can_overlap_a_backup_run():
    """From the timer's first start to the unit's timeout after its last."""
    (calendar,) = values(TIMER, "OnCalendar", "Timer")
    first = minutes(re.fullmatch(r"\*-\*-\* (\d\d:\d\d):00 UTC", calendar).group(1))
    slack = sum(
        int(values(TIMER, key, "Timer")[0].removesuffix("min"))
        for key in ("RandomizedDelaySec", "AccuracySec")
    )
    last = first + slack + seconds(SERVICE, "TimeoutStartSec", "Service") / 60
    daily = [words[0].split("-") for _, words in lines_of("quiet") if len(words) == 1]
    assert any(minutes(start) <= first and last <= minutes(end) for start, end in daily)


def test_inflight_counts_every_timers_service():
    """A job mid-run holds the next step, the backup's included."""
    ((_, command),) = lines_of("inflight")
    patterns = [word.strip("'") for word in command if word.strip("'").endswith(".service")]
    services = {values(timer, "Unit", "Timer")[0] for timer in TIMER.parent.glob("*.timer")}
    assert SERVICE.name in services
    assert not {s for s in services if not any(fnmatchcase(s, p) for p in patterns)}


def test_the_backup_is_declared_no_restarter():
    """The probe can't follow the release's own interpreter, so it has to be told."""
    assert SERVICE.name in excepted("not-restarter")


def test_tailscale_and_nodesource_are_followed():
    """By site: NodeSource's ``o=`` field is aptly's generic ``. nodistro``."""
    assert {words[0]: words[1:] for _, words in lines_of("origin")} == {
        "pkgs.tailscale.com": ["follow"],
        "deb.nodesource.com": ["follow"],
    }


def test_tailscale_is_a_held_step_and_node_is_not():
    """``follow`` alone would restart tailscaled, this host's only DNS, in the bulk.
    Node goes in the bulk (the owner, 2026-12-31): no unit runs it."""
    held = {words[-1]: words[:-1] for _, words in lines_of("hold")}
    assert held["tailscale"] == ["tailscale"]
    assert not [g for globs in held.values() for g in globs if fnmatchcase("nodejs", g)]


def test_each_followed_site_is_scoped_by_a_preferences_file():
    """A followed site with no pins puts everything it serves in the bulk."""
    entries = [entry for pref in sorted(APT.glob("*.pref")) for entry in stanzas(pref)]
    for _, (site, policy, *_) in lines_of("origin"):
        if policy != "follow":
            continue
        pins = {
            entry["Package"]: int(entry["Pin-Priority"])
            for entry in entries
            if entry["Pin"] == f"origin {site}"
        }
        assert pins.pop("*", 500) < 500, site
        assert pins and all(priority > 500 for priority in pins.values()), site


@pytest.mark.skipif(not READ_KNOB.is_file(), reason="skills-vendor not checked out (CI)")
def test_read_knob_has_no_finding_but_a_passed_date():
    """A malformed line makes the host report-only. An exception past its date is
    the owner's to review, and shouldn't fail the suite that day."""
    out = subprocess.run(
        ["bash", str(READ_KNOB), "--config", str(KNOB), "--host", "co-status"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    knob = json.loads(out.stdout)
    assert not [f for f in knob["findings"] if f["kind"] != "expired-exception"]
    (backup,) = knob["backup"]
    assert backup["unit"] == SERVICE.name
    assert backup["object"]


@pytest.mark.skipif(not READ_KNOB.is_file(), reason="skills-vendor not checked out (CI)")
def test_read_knob_reads_bulk_factor_3_5_with_no_finding_on_its_line():
    """The vendored reader accepts the line: no finding names it.

    Findings on other lines are another line's business: the knob's exceptions
    expire 2027-04-21, and that finding shouldn't fail this test.
    """
    out = subprocess.run(
        ["bash", str(READ_KNOB), "--config", str(KNOB)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    knob = json.loads(out.stdout)
    assert knob["bulk_factor"]["value"] == 3.5, knob["bulk_factor"]
    number = knob["bulk_factor"]["line"]
    assert [n for n, _ in lines_of("bulk-factor")] == [number]
    assert not [f for f in knob["findings"] if f.get("line") == number], knob["findings"]

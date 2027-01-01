"""Tailscale's site is scoped to Tailscale's own packages (#250).

The knob follows ``pkgs.tailscale.com``, so a patch run takes every upgradable package
that site serves. ``deploy/apt/tailscale.pref`` limits that to the two it was added for,
as ``nodesource.pref`` does for Node. Nothing here touches the host: ``apt-cache policy
tailscale`` shows the pins there, and patching-hosts' ``probe.sh`` reports a missing one.
"""

from tests.deploy.test_deploy import host_configs
from tests.deploy.test_nodesource import APT, stanzas

PREF = APT / "tailscale.pref"


def test_preference_pins_tailscales_two_packages_to_its_site() -> None:
    own, rest = stanzas(PREF)
    # The keyring too: it is installed from there, and unpinned it is a probe finding.
    assert own["Package"].split() == ["tailscale", "tailscale-archive-keyring"]
    assert own["Pin"] == "origin pkgs.tailscale.com"
    # Above Ubuntu's 500, below 1000 (never a downgrade).
    assert 500 < int(own["Pin-Priority"]) < 1000


def test_preference_keeps_everything_else_from_that_site_below_ubuntus() -> None:
    own, rest = stanzas(PREF)
    assert rest["Package"] == "*"
    assert rest["Pin"] == own["Pin"]
    assert 0 < int(rest["Pin-Priority"]) < 500


def test_deploy_compares_the_file_where_apt_reads_it() -> None:
    """A host config: a live deploy warns when the installed copy differs (#18)."""
    assert host_configs()["apt/tailscale.pref"] == "apt/preferences.d/tailscale.pref"

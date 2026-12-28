"""The two empty-sweep classes, run through the REAL bootstrap.sh (t_5618ce8a).

test_bootstrap_memori_stage.py pins the stage statically against the module's
two tokens; this file proves the two outcomes end-to-end, because the bug
this card closes is exactly what a static pin cannot see: with the 1075 head,
a user whose Hermes is NOT pm-managed (no <checkout>/.hermes/bin/hermes
anywhere on the homes ladder — an older or hand-made install) hit the
zero-environment die and their `hscc bootstrap` UPDATE run never reached the
later stages. Two names now split the empty sweep —
``no-environments-resolved`` (managed launcher exists, environment does not
resolve: die, layout broken) and ``hermes-not-managed`` (no managed launcher
at all: warn loudly, memory off, GO ON).

Both arms run the real installer (same skip-flag posture as
``test_bootstrap_isolated``); each asserts only what its class owes:

  * unmanaged: a WARN naming the token appears, and a LATER stage header is
    printed after it — the installer demonstrably went on;
  * managed-unresolvable: a die naming the token appears, and no later stage
    header is ever printed — the installer demonstrably stopped here.

HOME IS SEALED for these runs (the sibling file deliberately leaves it
alone). Why it is load-bearing HERE: the homes ladder's last candidate is
``~/.hermes/hermes-agent``, and an operator host has a PUBLISHED launcher
there — an unsealed not-managed run would resolve the operator's managed
checkout, name the wrong class, and go green against the machine instead of
the code. With HOME sealed to the sandbox, no candidate on the ladder
publishes a launcher unless the test publishes one itself, inside the home.

The venv is symlinked (DIRECTORY symlink, hermes_tree posture) so PYBIN
resolves the real interpreter — this tests the class routing at the memori
stage, not a python-less machine.
"""

import os
import subprocess
from pathlib import Path

import pytest

import hermes_tree
from test_bootstrap_isolated import (FAKE_REGISTRY, SKIP_ARGS,
                                     _sealed_hermes_bin, _sealed_sparkrun_bin)

REPO = Path(__file__).resolve().parent.parent.parent
BOOTSTRAP = REPO / "hscc-bootstrap" / "bootstrap.sh"

CAPABILITY = ("test_bootstrap_memori_unmanaged — running bootstrap.sh with "
              "the real Hermes venv interpreter")
needs_runtime = pytest.mark.skipif(
    not hermes_tree.runtime_available(),
    reason=hermes_tree.runtime_skip_reason(CAPABILITY))

#: bootstrap.sh's own stage-header face (hdr()). The memori stage and the
#: stage that immediately follows it — their presence/absence IS the
#: went-on / stopped-here evidence.
MEMORI_HDR = "━━━ Install: memori SDK in Hermes environments"
NEXT_HDR = "━━━ Install: hscc CLI entry point"

import ensure_memori_sdk as ems  # noqa: E402  (the stage greps THESE constants)


def _sandbox(tmp_path, *, managed_launcher: bool) -> Path:
    """A fabricated home with a hermes-agent checkout (real venv symlinked);
    a published launcher only when the managed class is wanted."""
    home = tmp_path / "home"
    hermes = home / ".hermes"
    checkout = hermes / "hermes-agent"
    (hermes / ".hscc").mkdir(parents=True)
    (home / ".hscc").mkdir()
    checkout.mkdir(parents=True)
    (checkout / "venv").symlink_to(hermes_tree.agent_dir_or_skip(CAPABILITY) / "venv")
    if managed_launcher:
        launcher = checkout / ".hermes" / "bin" / "hermes"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("#!/bin/sh\n# sealed stub — this arm only needs it to EXIST\nexit 1\n",
                            encoding="utf-8")
        launcher.chmod(0o755)
    registry = home / "flightdeck" / "registry.yaml"
    registry.parent.mkdir(parents=True)
    registry.write_text(FAKE_REGISTRY, encoding="utf-8")
    return home


def _run_bootstrap(home: Path) -> subprocess.CompletedProcess:
    """The real installer, sealed like test_bootstrap_isolated — plus HOME."""
    env = dict(os.environ)
    env.update({
        # The seal this file exists to state (module docstring): the ladder
        # must see ONLY this home, so the not-managed arm cannot resolve an
        # operator checkout that publishes a real launcher.
        "HOME": str(home),
        "HERMES_HOME": str(home / ".hermes"),
        "HSCC_DIR": str(home / ".hscc"),
        "HERMES_SCRIPTS": str(home / ".hermes" / "scripts"),
        "HERMES_BIN": str(_sealed_hermes_bin(home)),
        "HSCC_REGISTRY": str(home / "flightdeck" / "registry.yaml"),
        "PATH": f'{home / "bin"}{os.pathsep}{env.get("PATH", "")}',
    })
    _sealed_sparkrun_bin(home)
    return subprocess.run(
        ["bash", str(BOOTSTRAP), "--yes", *SKIP_ARGS],
        capture_output=True, text=True, env=env, timeout=900)


def _combined(r: subprocess.CompletedProcess) -> str:
    return r.stdout + "\n" + r.stderr


@needs_runtime
def test_unmanaged_hermes_warns_and_the_installer_goes_on(tmp_path):
    home = _sandbox(tmp_path, managed_launcher=False)
    r = _run_bootstrap(home)
    out = _combined(r)
    assert r.returncode == 0, (
        "an unmanaged Hermes must not abort an hscc UPDATE run — the whole "
        f"bootstrap must complete:\n{out[-3000:]}")
    assert MEMORI_HDR in out, f"the memori stage never ran:\n{out[-3000:]}"
    assert ems.NOT_MANAGED_ERROR in out, \
        f"the empty sweep did not name the unmanaged class:\n{out[-3000:]}"
    assert ems.NO_ENVS_ERROR not in out, \
        "the unmanaged class must not be named as the fatal one"
    assert NEXT_HDR in out, (
        "bootstrap DIED at the memori stage for an unmanaged Hermes — the "
        f"later stages never ran:\n{out[-3000:]}")
    assert out.index(ems.NOT_MANAGED_ERROR) < out.index(NEXT_HDR), \
        "the warning must PRECEDE the next stage — proof the run went on past it"


@needs_runtime
def test_managed_launcher_without_environment_kills_the_installer(tmp_path):
    home = _sandbox(tmp_path, managed_launcher=True)
    # The managed class is: a PUBLISHED launcher and NO resolvable
    # environment. Deliberately no installs/<key>/ state is seeded here —
    # seeding one is what hermes_tree.seed_sealed_managed_env exists for in
    # the other harnesses, and this arm is the shape of a broken install
    # layout, which is exactly the case that must stay fatal.
    r = _run_bootstrap(home)
    out = _combined(r)
    assert MEMORI_HDR in out, f"the memori stage never ran:\n{out[-3000:]}"
    assert ems.NO_ENVS_ERROR in out, \
        f"a managed launcher with no environment must name the fatal class:\n{out[-3000:]}"
    assert NEXT_HDR not in out, \
        "bootstrap went ON past a broken managed layout — it must die here"
    assert r.returncode != 0, "a managed-but-unresolvable sweep must exit non-zero"

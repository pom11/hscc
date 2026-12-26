"""t_6d026956 — /cluster-apt-upgrade kernel-nvidia refusal gate.

The old flow ran a plain `apt-get -y upgrade` per node: a transaction that
pulled a new linux-image WITHOUT the matching nvidia module/dkms package for
that kernel left the GPU node unbootable-into-GPU. The gate simulates the
transaction on every node FIRST and refuses the whole run (apt never runs on
any node, nothing changes) when a target kernel has no matching nvidia
package in the same simulated transaction, or when a node cannot be
simulated at all.

Synthetic apt-get -s fixtures only; ssh_exec is faked, nothing spawns.
"""
import cmdlib
import __init__ as plugin


SERVING = {
    "version": 1, "port": 8000,
    "units": [
        {"id": "orch-a3b", "role": "orchestrator", "nodes": ["192.0.2.1"]},
        {"id": "worker-2", "role": "worker", "nodes": ["192.0.2.2"]},
    ],
}

KERNEL = "6.8.0-85-generic"

# Synthetic `apt-get -s upgrade` output shapes (Ubuntu noble, arm64).
SIM_MATCHING = f"""Reading package lists...
Building dependency tree...
The following NEW packages will be installed:
  linux-image-{KERNEL} linux-modules-{KERNEL}
  linux-modules-extra-{KERNEL}
  linux-modules-nvidia-535-{KERNEL}
The following packages will be upgraded:
  curl libcurl4
2 upgraded, 4 newly installed, 0 to remove and 0 not upgraded.
Inst curl [7.81.0-1ubuntu1] (7.81.0-1ubuntu1.10 Ubuntu:24.04/noble [arm64])
Inst linux-image-{KERNEL} (6.8.0-85.85 Ubuntu:24.04/noble [arm64])
Conf curl (7.81.0-1ubuntu1.10 Ubuntu:24.04/noble [arm64])
Conf linux-image-{KERNEL} (6.8.0-85.85 Ubuntu:24.04/noble [arm64])
"""

SIM_MISSING = f"""Reading package lists...
Building dependency tree...
The following NEW packages will be installed:
  linux-image-{KERNEL} linux-modules-{KERNEL}
  linux-modules-extra-{KERNEL}
The following packages will be upgraded:
  curl libcurl4
2 upgraded, 3 newly installed, 0 to remove and 0 not upgraded.
Inst curl [7.81.0-1ubuntu1] (7.81.0-1ubuntu1.10 Ubuntu:24.04/noble [arm64])
Inst linux-image-{KERNEL} (6.8.0-85.85 Ubuntu:24.04/noble [arm64])
Conf curl (7.81.0-1ubuntu1.10 Ubuntu:24.04/noble [arm64])
Conf linux-image-{KERNEL} (6.8.0-85.85 Ubuntu:24.04/noble [arm64])
"""

# An old unversioned nvidia-dkms metapackage riding along is NOT a match:
# only a package name ending in the target kernel version pins that kernel.
SIM_STALE_NVIDIA = SIM_MISSING + """The following packages will be upgraded:
  nvidia-dkms-535
Inst nvidia-dkms-535 [535.183.01-0ubuntu1] (535.216.03-0ubuntu1 Ubuntu:24.04/noble [arm64])
"""

SIM_NO_KERNEL = """Reading package lists...
Building dependency tree...
The following packages will be upgraded:
  curl libcurl4
2 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.
Inst curl [7.81.0-1ubuntu1] (7.81.0-1ubuntu1.10 Ubuntu:24.04/noble [arm64])
Conf curl (7.81.0-1ubuntu1.10 Ubuntu:24.04/noble [arm64])
"""


def _install_fake_ssh(monkeypatch, sim_by_node, sim_default=(True, SIM_NO_KERNEL, "")):
    """Fake cmdlib.ssh_exec: records every call; '-s upgrade' answers from
    sim_by_node/sim_default, everything else (the real apt leg) answers ok."""
    calls = []

    def fake_ssh(node, remote_cmd, timeout=120):
        calls.append((node, remote_cmd))
        if "-s upgrade" in remote_cmd:
            return sim_by_node.get(node, sim_default)
        return (True, "", "")

    monkeypatch.setattr(cmdlib, "ssh_exec", fake_ssh)
    monkeypatch.setattr(cmdlib, "read_units", lambda: SERVING["units"])
    return calls


def _real_apt_nodes(calls):
    """Nodes a REAL apt upgrade command actually ran on."""
    return sorted({n for n, c in calls if "-y" in c and "-s" not in c})


# ── parser units ─────────────────────────────────────────────────────────────

def test_target_kernels_extracts_new_kernel_version():
    assert plugin._upgrade_target_kernels(SIM_MATCHING) == [KERNEL]


def test_target_kernels_empty_without_kernel_change():
    assert plugin._upgrade_target_kernels(SIM_NO_KERNEL) == []
    assert plugin._upgrade_target_kernels("") == []


def test_target_kernels_dedups_and_sorts_multiple_kernels():
    sim = SIM_MISSING + "\nInst linux-image-6.9.0-10-generic (x)\n"
    assert plugin._upgrade_target_kernels(sim) == [KERNEL, "6.9.0-10-generic"]


def test_nvidia_match_requires_kernel_version_in_name():
    assert plugin._transaction_has_nvidia(SIM_MATCHING, KERNEL) is True
    assert plugin._transaction_has_nvidia(SIM_MISSING, KERNEL) is False
    # a stale, unversioned nvidia-dkms metapackage does not pin the kernel
    assert plugin._transaction_has_nvidia(SIM_STALE_NVIDIA, KERNEL) is False


# ── gate behaviour ───────────────────────────────────────────────────────────

def test_matching_transaction_proceeds_and_keeps_reboot_tail(monkeypatch):
    calls = _install_fake_ssh(monkeypatch, {})
    out = plugin.cmd_cluster_apt_upgrade("confirm")
    assert "REFUSED" not in out
    assert _real_apt_nodes(calls) == ["192.0.2.1", "192.0.2.2"]
    # existing completion behaviour kept intact
    assert "No reboot required. Done." in out


def test_missing_nvidia_refuses_naming_kernel_and_touches_no_apt(monkeypatch):
    calls = _install_fake_ssh(monkeypatch, {"192.0.2.2": (True, SIM_MISSING, "")})
    out = plugin.cmd_cluster_apt_upgrade("confirm")
    assert "REFUSED" in out
    assert KERNEL in out
    assert "192.0.2.2" in out
    # change nothing: no real apt ran on ANY node, not even the clean one
    assert _real_apt_nodes(calls) == []


def test_no_kernel_change_passes_gate(monkeypatch):
    calls = _install_fake_ssh(monkeypatch, {})
    out = plugin.cmd_cluster_apt_upgrade("confirm")
    assert "REFUSED" not in out
    assert _real_apt_nodes(calls) == ["192.0.2.1", "192.0.2.2"]


def test_simulation_failure_refuses_fail_closed(monkeypatch):
    calls = _install_fake_ssh(
        monkeypatch, {"192.0.2.1": (False, "", "E: Could not get lock /var/lib/dpkg/lock")})
    out = plugin.cmd_cluster_apt_upgrade("confirm")
    assert "REFUSED" in out
    assert "192.0.2.1" in out
    assert _real_apt_nodes(calls) == []


def test_preview_performs_no_ssh(monkeypatch):
    calls = _install_fake_ssh(monkeypatch, {})
    out = plugin.cmd_cluster_apt_upgrade("")
    assert calls == []
    assert "/cluster-apt-upgrade confirm" in out


def test_partial_nvidia_still_refuses_naming_only_the_gap(monkeypatch):
    """One target kernel covered, one not — the refusal names the missing one."""
    other = "6.9.0-10-generic"
    sim = SIM_MATCHING + f"\nInst linux-image-{other} (6.9.0-10.11 x [arm64])\n"
    calls = _install_fake_ssh(monkeypatch, {"192.0.2.1": (True, sim, "")})
    out = plugin.cmd_cluster_apt_upgrade("confirm")
    assert "REFUSED" in out
    assert other in out
    assert KERNEL not in out
    assert _real_apt_nodes(calls) == []

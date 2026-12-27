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
# Parsing law (t_cdeee1af): only the 'Inst ' lines are the install plan, so
# every package that is really (un)installed by the transaction has one.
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
Inst linux-modules-{KERNEL} (6.8.0-85.85 Ubuntu:24.04/noble [arm64])
Inst linux-modules-extra-{KERNEL} (6.8.0-85.85 Ubuntu:24.04/noble [arm64])
Inst linux-modules-nvidia-535-{KERNEL} (535.216.03-1ubuntu1 Ubuntu:24.04/noble [arm64])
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


#: The node's resting state the installed-not-booted arm reads (t_cdeee1af):
#: the booted kernel IS the installed one, so no unbooted kernel exists and
#: the arm passes without any nvidia module installed.
BOOTED = KERNEL


def _install_fake_ssh(monkeypatch, sim_by_node, sim_default=(True, SIM_NO_KERNEL, "")):
    """Fake cmdlib.ssh_exec: records every call; '-s upgrade' answers from
    sim_by_node/sim_default, the installed-kernel reads answer 'nothing new'
    (t_cdeee1af arm), everything else (the real apt leg) answers ok."""
    calls = []

    def fake_ssh(node, remote_cmd, timeout=120):
        calls.append((node, remote_cmd))
        if "-s upgrade" in remote_cmd:
            return sim_by_node.get(node, sim_default)
        if "dpkg-query" in remote_cmd and "linux-image" in remote_cmd:
            return (True, f"installed linux-image-{BOOTED}\n", "")
        if "dpkg-query" in remote_cmd:
            return (True, "", "")
        if "uname -r" in remote_cmd:
            return (True, BOOTED + "\n", "")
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
    # A minimal 'Inst '-only transaction (t_cdeee1af law): the covered kernel
    # stays out of the refusal text only because it, too, has its module line.
    sim = (f"Reading package lists...\n"
           f"Inst linux-modules-nvidia-535-{KERNEL} (535.216.03-1ubuntu1 Ubuntu:24.04/noble [arm64])\n"
           f"Inst linux-image-{other} (6.9.0-10.11 Ubuntu:24.04/noble [arm64])\n")
    calls = _install_fake_ssh(monkeypatch, {"192.0.2.1": (True, sim, "")})
    out = plugin.cmd_cluster_apt_upgrade("confirm")
    assert "REFUSED" in out
    assert other in out
    assert KERNEL not in out
    assert _real_apt_nodes(calls) == []


# ── reviewer CHANGES (t_cdeee1af): DGX shapes + 'kept back' + installed-not-booted ──
#
# The parsers above scanned EVERY word of the simulation output and accepted
# any name containing 'nvidia' that ended with the kernel version. On the DGX
# nodes that is a false pass twice over:
#   (a) the kernel image itself is `linux-image-7.0.0-1028-nvidia` — it both
#       contains 'nvidia' and ends with the kernel version 7.0.0-1028-nvidia,
#       so a transaction with NO nvidia module at all passed the gate;
#   (b) a module listed only under 'kept back' was scanned like an install.
# The fix parses ONLY 'Inst ' lines (apt's per-package install/removal plan;
# 'The following packages have been kept back:' is never one) and accepts
# only real module families carrying the EXACT version:
#   linux-modules-nvidia-<driver>-<kver>, nvidia-dkms-<driver>-<kver>,
#   linux-objects-nvidia-<driver>-<kver>.
# NEVER: linux-image-*, linux-headers-*, linux-modules-<ver>, linux-tools-*.

# DGX-shaped kernel: the version string itself ends in '-nvidia'.
DGX_KVER = "7.0.0-1028-nvidia"
DGX_REVISION = "7.0.0-1028.30"

#: The reviewer's false pass (a): the DGX transaction installs the kernel
#: image + generic kernel packages, and NO nvidia module. Pre-fix,
#: linux-image[-unsigned]-7.0.0-1028-nvidia satisfied the nvidia check.
SIM_DGX_NO_MODULE = f"""Reading package lists...
Building dependency tree...
Calculating upgrade...
The following NEW packages will be installed:
  linux-headers-{DGX_KVER} linux-image-{DGX_KVER}
  linux-image-unsigned-{DGX_KVER} linux-modules-{DGX_KVER}
  linux-modules-extra-{DGX_KVER} linux-tools-{DGX_KVER}
The following packages will be upgraded:
  linux-tools-common
6 upgraded, 6 newly installed, 0 to remove and 0 not upgraded.
Inst linux-tools-common [6.8.0-85.85] ({DGX_REVISION} Ubuntu:24.04/noble [arm64])
Inst linux-headers-{DGX_KVER} (6.8.0-87.88 Ubuntu:24.04/noble [arm64])
Inst linux-image-{DGX_KVER} ({DGX_REVISION} Ubuntu:24.04/noble [arm64])
Inst linux-image-unsigned-{DGX_KVER} ({DGX_REVISION} Ubuntu:24.04/noble [arm64])
Inst linux-modules-{DGX_KVER} ({DGX_REVISION} Ubuntu:24.04/noble [arm64])
Inst linux-modules-extra-{DGX_KVER} ({DGX_REVISION} Ubuntu:24.04/noble [arm64])
Inst linux-tools-{DGX_KVER} ({DGX_REVISION} Ubuntu:24.04/noble [arm64])
Conf linux-image-unsigned-{DGX_KVER} ({DGX_REVISION} Ubuntu:24.04/noble [arm64])
"""

#: The reviewer's false pass (b): the nvidia module EXISTS in the transaction
#: summary but only as 'kept back' — apt will not install it, yet its name is
#: printed. 'Inst ' lines are the only install truth.
SIM_KEPT_BACK = f"""Reading package lists...
Building dependency tree...
Calculating upgrade...
The following packages have been kept back:
  linux-modules-nvidia-535-{KERNEL} nvidia-dkms-535
The following packages will be upgraded:
  linux-image-{KERNEL}
1 upgraded, 0 newly installed, 0 to remove and 2 not upgraded.
Inst linux-image-{KERNEL} [6.8.0-85.85] (6.8.0-85.86 Ubuntu:24.04/noble [arm64])
Conf linux-image-{KERNEL} (6.8.0-85.86 Ubuntu:24.04/noble [arm64])
"""


def test_dgx_kernel_image_is_never_the_nvidia_match():
    """False pass (a): linux-image-7.0.0-1028-nvidia must not satisfy the gate."""
    assert plugin._upgrade_target_kernels(SIM_DGX_NO_MODULE) == [DGX_KVER]
    assert plugin._transaction_has_nvidia(SIM_DGX_NO_MODULE, DGX_KVER) is False


def test_kept_back_nvidia_module_is_not_installed():
    """False pass (b): a module listed only under 'kept back' is NOT installed."""
    assert plugin._upgrade_target_kernels(SIM_KEPT_BACK) == [KERNEL]
    assert plugin._transaction_has_nvidia(SIM_KEPT_BACK, KERNEL) is False


def test_nvidia_match_accepts_all_real_families_via_inst_lines():
    """The three real module families, each carrying the EXACT kernel version,
    in 'Inst ' form, are matches."""
    for name in (f"linux-modules-nvidia-535-{KERNEL}",
                 f"nvidia-dkms-535-{KERNEL}",
                 f"linux-objects-nvidia-535-{KERNEL}"):
        sim = SIM_MISSING + f"Inst {name} (535.216.03-1ubuntu1 Ubuntu:24.04/noble [arm64])\n"
        assert plugin._transaction_has_nvidia(sim, KERNEL) is True


def test_dgx_named_modules_are_never_the_image_match():
    """linux-headers/modules/tools carrying the exact DGX version — the
    families the fix must NEVER count — stay non-matches."""
    for name in (f"linux-headers-{DGX_KVER}",
                 f"linux-modules-{DGX_KVER}",
                 f"linux-modules-extra-{DGX_KVER}",
                 f"linux-tools-{DGX_KVER}"):
        sim = SIM_MISSING + f"Inst {name} ({DGX_REVISION} Ubuntu:24.04/noble [arm64])\n"
        assert plugin._transaction_has_nvidia(sim, DGX_KVER) is False


# ── installed-not-booted: the SAME check must pass before ANY reboot ────────
#
# A kernel installed by an earlier run (or manually) that has not been booted
# yet is exactly as dangerous as one a new transaction would pull: the next
# reboot boots it. The gate therefore also reads dpkg's INSTALLED package set
# and compares it against `uname -r` (the booted kernel).

#: dpkg-query -f '${db:Status-Status} ${Package}\n' -W 'linux-image-*' —
#: the DGX pair is normal, and since t_7d9e2885 every row carries its
#: dpkg status (only `installed` rows are read as present).
INSTALLED_DGX = (f"installed linux-image-{DGX_KVER}\n"
                 f"installed linux-image-unsigned-{DGX_KVER}\n")
BOOTED_OLD = "6.8.0-85-generic"


def test_installed_kernel_without_module_is_detected():
    """An installed kernel the node has not booted yet, with no nvidia module
    installed for it, is detected as an unsafe reboot target."""
    assert plugin._installed_unbooted_kernels(INSTALLED_DGX, DGX_KVER) == []
    assert (plugin._installed_unbooted_kernels(
        INSTALLED_DGX, BOOTED_OLD) == [DGX_KVER])


def test_installed_kernel_with_installed_module_passes_same_check():
    modules = (f"installed linux-modules-nvidia-535-{DGX_KVER}\n"
               f"installed linux-modules-{DGX_KVER}\n")
    assert plugin._installed_unbooted_kernels(INSTALLED_DGX, BOOTED_OLD,
                                              modules) == []
    # the image names alone are still not a match
    assert plugin._installed_unbooted_kernels(INSTALLED_DGX, BOOTED_OLD,
                                              INSTALLED_DGX) == [DGX_KVER]


def _install_upgrade_ssh(monkeypatch, sim_by_node, installed_kernels="",
                         modules="", booted=BOOTED_OLD, apt_output=""):
    """Fake ssh_exec for the full cmd_cluster_apt_upgrade flow: simulation,
    the installed-not-booted reads, the real apt leg, and the reboot chain's
    own surface (ssh_exec_parallel / gateway placement are stubbed out)."""
    calls = []

    def fake_ssh(node, remote_cmd, timeout=120):
        calls.append((node, remote_cmd))
        if "-s upgrade" in remote_cmd:
            return sim_by_node.get(node, (True, SIM_NO_KERNEL, ""))
        if "dpkg-query" in remote_cmd and "linux-image" in remote_cmd:
            return (True, installed_kernels, "")
        if "dpkg-query" in remote_cmd:
            return (True, modules, "")
        if "uname -r" in remote_cmd:
            return (True, booted + "\n", "")
        return (True, apt_output, "")

    monkeypatch.setattr(cmdlib, "ssh_exec", fake_ssh)
    monkeypatch.setattr(cmdlib, "read_units", lambda: SERVING["units"])
    monkeypatch.setattr(cmdlib, "gateway_on_cluster", lambda: False)
    monkeypatch.setattr(cmdlib, "ssh_exec_parallel",
                        lambda nodes, remote_cmd, timeout=120: calls.append(
                            ("parallel", remote_cmd)) or {})
    return calls


def test_installed_unbooted_kernel_refuses_before_any_apt(monkeypatch):
    """A DGX kernel already installed but not booted, with no nvidia module
    installed, refuses the run before apt touches anything."""
    calls = _install_upgrade_ssh(monkeypatch, {}, installed_kernels=INSTALLED_DGX,
                                 modules=f"installed linux-modules-{DGX_KVER}\n",
                                 booted=BOOTED_OLD)
    out = plugin.cmd_cluster_apt_upgrade("confirm")
    assert "REFUSED" in out
    assert DGX_KVER in out
    assert _real_apt_nodes(calls) == []


def test_pre_reboot_gate_refuses_chain_naming_the_kernel(monkeypatch):
    """apt installed a new kernel and the node now demands a reboot — the
    chain runs the SAME check against the installed set and refuses before
    /cluster-reboot fires. Nothing reboots into a GPU-less kernel."""
    calls = _install_upgrade_ssh(
        monkeypatch, {},
        installed_kernels=INSTALLED_DGX,
        modules=f"installed linux-modules-{DGX_KVER}\n",
        booted=BOOTED_OLD, apt_output="REBOOT_NEEDED\n")
    out = plugin.cmd_cluster_apt_upgrade("confirm")
    assert "REFUSED" in out
    assert DGX_KVER in out
    assert not any("shutdown -r" in c for _n, c in calls)


def test_pre_reboot_gate_fires_chain_when_module_installed(monkeypatch):
    """Same flow with the matching module installed — the reboot chain runs."""
    calls = _install_upgrade_ssh(
        monkeypatch, {},
        installed_kernels=INSTALLED_DGX,
        modules=f"installed linux-modules-nvidia-535-{DGX_KVER}\n",
        booted=BOOTED_OLD, apt_output="REBOOT_NEEDED\n")
    out = plugin.cmd_cluster_apt_upgrade("confirm")
    assert "REFUSED" not in out
    assert any("shutdown -r" in c for _n, c in calls)


# ── reviewer CHANGES round 2 (t_7d9e2885): the four-node reality ────────────
#
# Round 2 ran the gate's three commands read-only on FOUR real DGX OS 7.6
# nodes and every node was refused. Each refusal had a normal dpkg answer:
#   (1) `dpkg-query -W pat1 pat2 pat3` EXITS 1 as soon as ANY one pattern
#       matches nothing — 'linux-objects-nvidia-*' matches nothing on all
#       four — while the other families' rows still print on stdout.
#       Round 1 read rc!=0 as 'cannot list' and refused every node.
#   (2) `-W` without a status filter also lists packages dpkg only knows
#       about: state un/hn (not-installed) or rc/hc (removed, config
#       files kept). `linux-modules-nvidia-580-open-6.17.0-1014-nvidia`
#       is hc and counted as a module. Read '${db:Status-Status}
#       ${Package}' and keep only `installed`.
#   (3) An OLDER installed kernel without a module refused the run. Only
#       a kernel NEWER than the booted one is what the next reboot
#       starts; compare versions the way dpkg does, not as strings
#       ('6.17.0' < '6.8.0' is the string answer, and it is wrong).
#   (4) linux-modules-nvidia-fs-* is the GPUDirect STORAGE module, not
#       the GPU driver. It shares the prefix and ends with the kernel
#       version, so it satisfied the check on its own. Exclude it in
#       both arms.
#
# The dpkg-query fixtures below are the two-column command's VERBATIM
# output shapes (status then package, one row per line).

R2_BOOTED = "6.17.0-1014-nvidia"   # the kernel the node booted
R2_NEW = "6.17.0-1018-nvidia"      # installed, newer, next reboot boots it

#: `dpkg-query -f '${db:Status-Status} ${Package}\n' -W 'linux-image-*'`
#: — a real node's kernel set: the booted DGX pair, a newer kernel, a
#: never-installed metapackage, and an old kernel whose files are gone.
DPKG_IMAGES_R2 = (
    f"installed linux-image-{R2_BOOTED}\n"
    f"installed linux-image-unsigned-{R2_BOOTED}\n"
    f"installed linux-image-{R2_NEW}\n"
    f"installed linux-image-unsigned-{R2_NEW}\n"
    "not-installed linux-image-generic\n"
    "config-files linux-image-6.8.0-85-generic\n"
)

#: The module query on one of the four nodes: two families answer,
#: 'linux-objects-nvidia-*' matches nothing, so rc is 1 and the reason is
#: on stderr — but the newer kernel's module row IS on stdout.
DPKG_MODULES_R2_PARTIAL = f"installed linux-modules-nvidia-580-{R2_NEW}\n"
DPKG_QUERY_NOMATCH_ERR = ("dpkg-query: no packages found matching "
                          "'linux-objects-nvidia-*'")


def _install_query_ssh(monkeypatch, images=(True, "", ""), modules=(True, "", ""),
                       booted=BOOTED_OLD, sim_by_node=None, apt_output=""):
    """Fake ssh_exec handing the two dpkg-query reads VERBATIM (ok, out,
    err) triples, so the four-node shapes — exit 1 with partial matches,
    status-column rows — replay exactly as the reviewer saw them."""
    calls = []

    def fake_ssh(node, remote_cmd, timeout=120):
        calls.append((node, remote_cmd))
        if "-s upgrade" in remote_cmd:
            return (sim_by_node or {}).get(node, (True, SIM_NO_KERNEL, ""))
        if "dpkg-query" in remote_cmd and "linux-image" in remote_cmd:
            return images
        if "dpkg-query" in remote_cmd:
            return modules
        if "uname -r" in remote_cmd:
            return (True, booted + "\n", "")
        return (True, apt_output, "")

    monkeypatch.setattr(cmdlib, "ssh_exec", fake_ssh)
    monkeypatch.setattr(cmdlib, "read_units", lambda: SERVING["units"])
    monkeypatch.setattr(cmdlib, "gateway_on_cluster", lambda: False)
    monkeypatch.setattr(cmdlib, "ssh_exec_parallel",
                        lambda nodes, remote_cmd, timeout=120: calls.append(
                            ("parallel", remote_cmd)) or {})
    return calls


# (1) dpkg-query exit 1 with partial matches is a NORMAL answer ─────────────

def test_dpkg_query_no_match_only_classifies_stderr():
    """Only stderr consisting ENTIRELY of 'no packages found matching'
    lines is the normal absent-family answer; anything else stays a
    failure (fail-closed law kept)."""
    assert plugin._dpkg_query_no_match_only(DPKG_QUERY_NOMATCH_ERR) is True
    assert plugin._dpkg_query_no_match_only(
        "dpkg-query: no packages found matching 'nvidia-dkms-*'\n"
        + DPKG_QUERY_NOMATCH_ERR + "\n") is True
    assert plugin._dpkg_query_no_match_only("") is False
    assert plugin._dpkg_query_no_match_only(
        "ssh: connect to host 192.0.2.2 port 22: Operation timed out") is False
    assert plugin._dpkg_query_no_match_only(
        DPKG_QUERY_NOMATCH_ERR
        + "\ndpkg-query: error: parsing file '/var/lib/dpkg/status' near line 5") is False


def test_dpkg_exit1_with_partial_matches_passes_gate(monkeypatch):
    """The reviewer's every-node refusal: the module query exits 1 because
    'linux-objects-nvidia-*' matches nothing, yet the target kernel's
    module row is among the matches. The gate must PASS and apt must run."""
    calls = _install_query_ssh(
        monkeypatch,
        images=(True, DPKG_IMAGES_R2, ""),
        modules=(False, DPKG_MODULES_R2_PARTIAL, DPKG_QUERY_NOMATCH_ERR),
        booted=R2_BOOTED)
    out = plugin.cmd_cluster_apt_upgrade("confirm")
    assert "REFUSED" not in out
    assert _real_apt_nodes(calls) == ["192.0.2.1", "192.0.2.2"]


def test_dpkg_query_transport_failure_still_refuses(monkeypatch):
    """Exit 1 is forgiven ONLY for the no-match answer — a transport
    failure stays fail-closed and no apt runs."""
    calls = _install_query_ssh(
        monkeypatch,
        images=(True, DPKG_IMAGES_R2, ""),
        modules=(False, "",
                 "ssh: connect to host 192.0.2.2 port 22: Operation timed out"),
        booted=R2_BOOTED)
    out = plugin.cmd_cluster_apt_upgrade("confirm")
    assert "REFUSED" in out
    assert "cannot list installed nvidia module packages" in out
    assert _real_apt_nodes(calls) == []


# (2) only status `installed` counts as present ──────────────────────────────

def test_installed_names_keeps_only_installed_status():
    """not-installed (un/hn), config-files (rc/hc, removed with files left)
    and the half-* states are NOT installed; a row without the status
    column is not certifiable and is dropped."""
    assert plugin._installed_names(
        "installed linux-image-6.17.0-1014-nvidia\n"
        "not-installed linux-image-generic\n"
        "config-files linux-image-6.8.0-85-generic\n"
        "half-installed linux-image-6.5.0-9-generic\n"
        "unpacked linux-image-6.5.0-10-generic\n"
        "half-configured linux-image-6.5.0-11-generic\n"
        "linux-image-no-status-column\n") == ["linux-image-6.17.0-1014-nvidia"]


def test_removed_config_files_module_row_is_not_installed():
    """Reviewer's verbatim case: the removed ('hc' → config-files)
    linux-modules-nvidia-580-open-<kver> is a name dpkg knows, not a
    module installed for the newer kernel — the kernel stays refused."""
    assert plugin._installed_unbooted_kernels(
        f"installed linux-image-{R2_NEW}\n", R2_BOOTED,
        f"config-files linux-modules-nvidia-580-open-{R2_NEW}\n") == [R2_NEW]
    # same for a never-installed (un/hn) row
    assert plugin._installed_unbooted_kernels(
        f"installed linux-image-{R2_NEW}\n", R2_BOOTED,
        f"not-installed linux-modules-nvidia-580-{R2_NEW}\n") == [R2_NEW]


# (3) only a kernel NEWER than the booted one may block ──────────────────────

def test_dpkg_version_compare_orders_numerically():
    """dpkg --compare-versions semantics, NOT string order: 6.17.0 beats
    6.8.0, -9 is below -10, '~' sorts before everything, an empty revision
    is below a real one."""
    cmp_ = plugin._compare_dpkg_versions
    assert cmp_("6.17.0-1014-nvidia", "6.8.0-85-generic") > 0
    assert cmp_("6.8.0-9-generic", "6.8.0-10-generic") < 0
    assert cmp_("6.8.0-85-generic", "6.8.0-85-generic") == 0
    assert cmp_("7.0.0-1028-nvidia", "6.17.0-1014-nvidia") > 0
    assert cmp_("1.0~rc1-1", "1.0-1") < 0
    assert cmp_("1.0-1", "1.0") > 0
    assert cmp_("1:6.8.0-1", "6.8.0-2") > 0


def test_older_installed_kernel_without_module_does_not_block():
    """Reviewer: an older installed kernel with no module must NOT refuse —
    the next reboot never starts it. A newer one without a module still
    does. (String compare would call 6.8.0-85 'greater' than the booted
    6.17.0-1014 and refuse anyway.)"""
    images = (f"installed linux-image-{R2_BOOTED}\n"
              f"installed linux-image-unsigned-{R2_BOOTED}\n"
              "installed linux-image-6.8.0-85-generic\n")
    assert plugin._installed_unbooted_kernels(images, R2_BOOTED, "") == []
    assert plugin._installed_unbooted_kernels(
        images + f"installed linux-image-{R2_NEW}\n", R2_BOOTED,
        "") == [R2_NEW]


def test_older_kernel_only_node_passes_gate_end_to_end(monkeypatch):
    """Same reality at flow level: node booted 6.17.x, an old 6.8.x kernel
    lingers with no module — gate passes, apt runs."""
    calls = _install_query_ssh(
        monkeypatch,
        images=(True, f"installed linux-image-{R2_BOOTED}\n"
                      "installed linux-image-6.8.0-85-generic\n", ""),
        modules=(False, "", DPKG_QUERY_NOMATCH_ERR),
        booted=R2_BOOTED)
    out = plugin.cmd_cluster_apt_upgrade("confirm")
    assert "REFUSED" not in out
    assert _real_apt_nodes(calls) == ["192.0.2.1", "192.0.2.2"]


# (4) linux-modules-nvidia-fs-* is GPUDirect storage, never the driver ───────

def test_nvidia_fs_module_is_never_a_match_transaction_arm():
    """The fs family carries the exact kernel version and shares the
    prefix — it must not satisfy the transaction check."""
    assert plugin._is_nvidia_module_for(
        f"linux-modules-nvidia-fs-580-{KERNEL}", KERNEL) is False
    sim = SIM_MISSING + (
        f"Inst linux-modules-nvidia-fs-580-{KERNEL} "
        "(580.95.05-0ubuntu1 Ubuntu:24.04/noble [arm64])\n")
    assert plugin._transaction_has_nvidia(sim, KERNEL) is False


def test_nvidia_fs_module_is_never_a_match_installed_arm():
    """Same exclusion on the installed set: an installed -fs row alone
    leaves the newer kernel refused."""
    assert plugin._installed_unbooted_kernels(
        f"installed linux-image-{R2_NEW}\n", R2_BOOTED,
        f"installed linux-modules-nvidia-fs-580-{R2_NEW}\n") == [R2_NEW]

"""Node clock guard layer (install_node_clock_guard.py) — GB10 RTC-write defect.

Two layers, exactly as the GPU-clock sibling:

  * fabricated-transport tests — a scripted ``ssh_cmd`` responder, asserting
    the decisions (applies on GB10 / not-needed on other GPUs / not guarded /
    unreachable / opt-out / bad config / dry-run) and that "3 of 4 guarded"
    is not ok;
  * a bash-backed fake node — runs the REAL generated node-side script with
    ``sudo`` / ``systemctl`` / ``apt-get`` / ``sed`` / ``chronyd`` /
    ``nvidia-smi`` shimmed into a sandbox, so a script that claims "applied"
    while leaving timesyncd unmasked or rtcsync active fails here, and the
    GB10 gate is proven to block EVERY mutating step on a non-GB10 name.

The DoD case is the hand-guarded GB10 node: a node where chrony runs,
timesyncd is masked and rtcsync is already commented must end with
``unchanged`` and ZERO new files — the fleet's four nodes were fixed by hand,
the stage is a no-op on them.

The applies-only-on-GB10 law: the guard mutates ONLY where the GPU name
contains GB10. A non-GB10 name (or no nvidia-smi at all) is a ``not_needed``
no-op with nothing touched — pinned per-mutating-mode on the real script.

No test opens a socket or contacts a node; addresses are TEST-NET placeholders.
"""

import json
import os
import shutil
import subprocess

import pytest

import install_node_clock_guard as cg

NODE = "192.0.2.1"
OTHER = "192.0.2.2"


def _state_out(chronyd="/usr/sbin/chronyd", chrony_enabled="enabled",
               chrony_active="active", ts_enabled="masked", ts_active="inactive",
               dropin=False, rtcsync=0, action=None, rc=0,
               gpu="NVIDIA GB10", gb10=None):
    # the gate answer is DERIVED from the name, exactly as the node script's
    # case-match does — a fake that decoupled them could hide a gate bug.
    if gb10 is None:
        gb10 = "GB10" in gpu
    lines = []
    if action:
        lines.append(f"HSCC_ACTION: {action}")
    lines += [f"HSCC_GPU_NAME: {gpu}",
              f"HSCC_GB10: {1 if gb10 else 0}",
              f"HSCC_CHRONYD: {chronyd}",
              f"HSCC_CHRONY_ENABLED: {chrony_enabled}",
              f"HSCC_CHRONY_ACTIVE: {chrony_active}",
              f"HSCC_TIMESYNCD_ENABLED: {ts_enabled}",
              f"HSCC_TIMESYNCD_ACTIVE: {ts_active}",
              f"HSCC_DROPIN_PRESENT: {1 if dropin else 0}",
              f"HSCC_DROPIN_MATCH: {1 if dropin else 0}",
              f"HSCC_RTCSYNC_ACTIVE: {rtcsync}",
              f"HSCC_RC: {rc}"]
    return {"ok": rc == 0, "stdout": "\n".join(lines), "stderr": "", "code": rc}


def _responder(by_mode):
    """ssh_cmd fake: picks the reply by which mode the command carries."""
    calls = []

    def ssh(cmd, _timeout):
        import base64
        script = base64.b64decode(cmd.split("'")[3]).decode()
        mode = next(m for m in ("state", "install", "uninstall") if f'MODE="{m}"' in script)
        calls.append(mode)
        return by_mode[mode]
    ssh.calls = calls
    return ssh


# ── config ──────────────────────────────────────────────────────────────────

def _cfg(tmp_path, block):
    p = tmp_path / "cluster.json"
    p.write_text(json.dumps({"node_recovery": block}))
    return str(p)


def test_config_default_when_absent(tmp_path):
    c = cg.guard_config(str(tmp_path / "missing.json"))
    assert c == {"enabled": True, "config_error": ""}


def test_config_opt_out(tmp_path):
    assert cg.guard_config(_cfg(tmp_path, {"clock_guard": False}))["enabled"] is False


@pytest.mark.parametrize("bad", ["false", 0, 1, "yes", None])
def test_config_bad_value_stays_on_and_says_so(tmp_path, bad):
    c = cg.guard_config(_cfg(tmp_path, {"clock_guard": bad}))
    assert c["enabled"] is True
    assert "clock_guard" in c["config_error"]


def test_sibling_subkeys_do_not_flip_this_layer(tmp_path):
    c = cg.guard_config(_cfg(tmp_path, {"gpu_clock_cap_mhz": False,
                                        "firmware_notifier_mask": False}))
    assert c["enabled"] is True


# ── verdicts ────────────────────────────────────────────────────────────────

def test_guarded_node_is_ok():
    r = cg.probe_node(NODE, ssh_cmd=_responder({"state": _state_out()}))
    assert r["guarded"] and r["outcome"] == cg.OK_UNCHANGED


def test_gb10_name_is_where_the_guard_applies():
    """The apply face of the gate: a GB10 GPU name is business as usual."""
    ssh = _responder({"install": _state_out(action="applied", gpu="NVIDIA GB10")})
    r = cg.guard_node(NODE, ssh_cmd=ssh)
    assert r["outcome"] == cg.OK_APPLIED and r["guarded"]


# ── the GB10 gate (public-hardware law: applies ONLY on GB10) ───────────────

def test_non_gb10_probe_reports_not_needed_not_guarded():
    """A non-GB10 GPU name is an ANSWER, never a failure: not_needed, and the
    stock chrony state of a non-GB10 node is NOT reported as a problem."""
    r = cg.probe_node(NODE, ssh_cmd=_responder({
        "state": _state_out(gpu="NVIDIA H200", ts_enabled="enabled", ts_active="active")}))
    assert r["outcome"] == cg.OK_NOT_NEEDED and not r["guarded"]
    assert "not needed" in r["message"] and "NVIDIA H200" in r["message"]


def test_no_gpu_name_reports_not_needed():
    """An absent nvidia-smi simply is not a GB10 — not_needed, not UNVERIFIABLE."""
    r = cg.probe_node(NODE, ssh_cmd=_responder({"state": _state_out(gpu="")}))
    assert r["outcome"] == cg.OK_NOT_NEEDED and "not needed" in r["message"]


def test_unanswered_gate_is_unverifiable_not_not_needed():
    """A response with NO HSCC_GB10 answer is a broken probe — never a silent
    'not needed' (fail-closed on unreadable, fail-open only on a real name)."""
    out = _state_out()
    out["stdout"] = "\n".join(ln for ln in out["stdout"].splitlines()
                              if not ln.startswith("HSCC_GB10"))
    r = cg.probe_node(NODE, ssh_cmd=_responder({"state": out}))
    assert r["outcome"] == cg.ERROR and "UNVERIFIABLE" in r["message"]


def test_guard_node_non_gb10_never_plans_or_touches():
    ssh = _responder({"install": _state_out(action="not-needed", gpu="NVIDIA H200")})
    r = cg.guard_node(NODE, ssh_cmd=ssh)
    assert r["outcome"] == cg.OK_NOT_NEEDED and "nothing touched" in r["message"]


def test_dry_run_non_gb10_says_not_needed_instead_of_a_plan():
    """Dry-run must not even PLAN apt-get on a machine without the defect class."""
    ssh = _responder({"state": _state_out(gpu="AMD Instinct MI300X", ts_enabled="enabled",
                                          chronyd="", rtcsync=1)})
    r = cg.guard_node(NODE, ssh_cmd=ssh, dry_run=True)
    assert r["outcome"] == cg.OK_NOT_NEEDED
    assert r["message"].startswith("not needed") and "would be touched" in r["message"]


def test_install_claiming_steps_without_gb10_is_refused():
    """A script that says 'applied' on a response whose GPU name is NOT GB10 is
    a contradiction — it must never read as a taken guard."""
    ssh = _responder({"install": _state_out(action="applied", gpu="NVIDIA H200")})
    r = cg.guard_node(NODE, ssh_cmd=ssh)
    assert r["outcome"] == cg.ERROR and "GB10" in r["message"]


def test_rollback_on_non_gb10_is_a_not_needed_noop():
    """Unguarding a machine we never guarded must not unmask its timesyncd."""
    ssh = _responder({"uninstall": _state_out(action="not-needed", gpu="NVIDIA H200",
                                             ts_enabled="enabled", ts_active="active")})
    r = cg.unguard_node(NODE, ssh_cmd=ssh)
    assert r["outcome"] == cg.OK_NOT_NEEDED and ssh.calls == ["uninstall"]


def test_fleet_mixed_gb10_and_non_gb10_is_ok(tmp_path):
    """One GB10 + one H200: a green pass of 1 guarded, 1 not needed."""
    replies = {NODE: _responder({"install": _state_out(action="applied")}),
               OTHER: _responder({"install": _state_out(action="not-needed",
                                                        gpu="NVIDIA H200")})}
    s = cg.guard_fleet([NODE, OTHER], ssh_factory=replies.__getitem__,
                       config_path=str(tmp_path / "none.json"))
    assert s["ok"] and s["guarded"] == [NODE] and s["not_needed"] == [OTHER]
    assert not s["needing_attention"]
    lines = cg.bootstrap_lines(s)
    assert lines[0].startswith("OK|") and "2/2 node(s)" in lines[0]
    assert any("not needed" in ln for ln in lines[1:])


def test_doctor_non_gb10_node_is_satisfied(tmp_path):
    res = cg.doctor_check([NODE], ssh_factory=lambda _h: _responder({
        "state": _state_out(gpu="NVIDIA H200", ts_enabled="enabled", ts_active="active")}),
        config_path=str(tmp_path / "none.json"))
    assert res["ok"] and res["fatal"] is False
    assert "1/1" in res["detail"] and "not needed" in res["detail"]


def test_hand_guarded_without_our_dropin_is_still_guarded():
    """The fleet's four nodes have NO managed drop-in — detection scans for
    the STATE (rtcsync commented), never for our own files."""
    r = cg.probe_node(NODE, ssh_cmd=_responder({"state": _state_out(dropin=False)}))
    assert r["guarded"], r["message"]


@pytest.mark.parametrize("kw,needle", [
    ({"chronyd": ""}, "chrony is not installed"),
    ({"chrony_enabled": "disabled"}, "chrony is-enabled=disabled"),
    ({"chrony_active": "inactive"}, "chrony is-active=inactive"),
    ({"ts_enabled": "enabled"}, "systemd-timesyncd is-enabled=enabled (want masked)"),
    ({"ts_active": "active"}, "systemd-timesyncd is still ACTIVE"),
    ({"rtcsync": 2}, "2 ACTIVE rtcsync directive(s) remain"),
    ({"rtcsync": "x"}, "rtcsync state unreadable"),
])
def test_each_missing_condition_is_not_guarded(kw, needle):
    r = cg.probe_node(NODE, ssh_cmd=_responder({"state": _state_out(**kw)}))
    assert not r["guarded"] and needle in r["message"]


def test_unreachable_is_error_not_guarded():
    dead = {"ok": False, "stdout": "", "stderr": "Host is down", "code": 255}
    r = cg.probe_node(NODE, ssh_cmd=_responder({"state": dead}))
    assert r["outcome"] == cg.ERROR and "UNVERIFIABLE" in r["message"] and "Host is down" in r["message"]


def test_install_applies_and_reads_back():
    ssh = _responder({"install": _state_out(action="applied")})
    r = cg.guard_node(NODE, ssh_cmd=ssh)
    assert r["outcome"] == cg.OK_APPLIED and ssh.calls == ["install"]


def test_unchanged_is_a_clean_noop_message():
    ssh = _responder({"install": _state_out(action="unchanged")})
    r = cg.guard_node(NODE, ssh_cmd=ssh)
    assert r["outcome"] == cg.OK_UNCHANGED and "no-op" in r["message"]


def test_install_that_does_not_take_is_error():
    """Script says 'applied' but the read-back still shows an active rtcsync."""
    ssh = _responder({"install": _state_out(action="applied", rtcsync=1)})
    r = cg.guard_node(NODE, ssh_cmd=ssh)
    assert r["outcome"] == cg.ERROR and "read-back" in r["message"]


def test_sudo_refusal_is_named():
    out = {"ok": False,
           "stdout": "HSCC_MSG: sudo -n mask refused: a password is required\nHSCC_RC: 5",
           "stderr": "", "code": 5}
    r = cg.guard_node(NODE, ssh_cmd=_responder({"install": out}))
    assert r["outcome"] == cg.ERROR and "sudo -n" in r["message"]


def test_dry_run_only_reads_and_names_the_plan():
    ssh = _responder({"state": _state_out(chronyd="", ts_enabled="enabled", rtcsync=1)})
    r = cg.guard_node(NODE, ssh_cmd=ssh, dry_run=True)
    assert ssh.calls == ["state"]
    assert r["message"].startswith("would: ")
    for frag in ("apt-get install -y chrony", "mask systemd-timesyncd", "comment out 1"):
        assert frag in r["message"], r["message"]


def test_dry_run_on_guarded_node_says_noop():
    ssh = _responder({"state": _state_out()})
    r = cg.guard_node(NODE, ssh_cmd=ssh, dry_run=True)
    assert ssh.calls == ["state"] and "would be a no-op" in r["message"]


def test_planned_actions_empty_when_guarded():
    assert cg.planned_actions(cg._state_from(cg._hscc_lines(
        _state_out()["stdout"]))) == []


def test_rollback_reports_the_documented_surface():
    ssh = _responder({"uninstall": _state_out(chronyd="/usr/sbin/chronyd",
                                             chrony_enabled="disabled",
                                             chrony_active="inactive",
                                             ts_enabled="enabled",
                                             ts_active="active",
                                             action="rolled-back")})
    r = cg.unguard_node(NODE, ssh_cmd=ssh)
    assert r["outcome"] == cg.OK_APPLIED and ssh.calls == ["uninstall"]
    assert "timesyncd restored" in r["message"] and "stay commented" in r["message"]


# ── fleet ───────────────────────────────────────────────────────────────────

def test_fleet_partial_is_not_ok(tmp_path):
    replies = {NODE: _responder({"install": _state_out(action="applied")}),
               OTHER: _responder({"install": {"ok": False, "stdout": "", "stderr": "down",
                                              "code": 255}})}
    s = cg.guard_fleet([NODE, OTHER], ssh_factory=replies.__getitem__,
                       config_path=str(tmp_path / "none.json"))
    assert not s["ok"] and s["guarded"] == [NODE]
    assert cg.bootstrap_lines(s)[0].startswith("WARN|")


def test_fleet_opt_out_touches_nothing(tmp_path):
    ssh = _responder({})
    s = cg.guard_fleet([NODE], ssh_factory=lambda _h: ssh,
                       config_path=_cfg(tmp_path, {"clock_guard": False}))
    assert s["ok"] and ssh.calls == [] and s["nodes"][0]["outcome"] == cg.SKIP_DISABLED


def test_fleet_dry_run_flows_into_bootstrap_lines(tmp_path):
    ssh = _responder({"state": _state_out()})
    s = cg.guard_fleet([NODE], ssh_factory=lambda _h: ssh, dry_run=True,
                       config_path=str(tmp_path / "none.json"))
    head = cg.bootstrap_lines(s)[0]
    assert head.startswith("OK|") and "dry-run" in head


def test_fleet_opt_out_line_names_the_rollback_command(tmp_path):
    s = cg.guard_fleet([NODE], ssh_factory=lambda _h: _responder({}),
                       config_path=_cfg(tmp_path, {"clock_guard": False}))
    line = cg.bootstrap_lines(s)
    assert line[0].startswith("OK|") and "skipped" in line[0]
    # the per-node row is only produced through guard_fleet's message:
    assert "--uninstall --apply" in s["nodes"][0]["message"]


# ── doctor ──────────────────────────────────────────────────────────────────

def test_doctor_check_shape(tmp_path):
    good = _responder({"state": _state_out()})
    res = cg.doctor_check([NODE], ssh_factory=lambda _h: good,
                          config_path=str(tmp_path / "none.json"))
    assert set(res) == {"name", "ok", "detail", "fix", "fatal"}
    assert res["ok"] and res["fatal"] is False and "1/1" in res["detail"]


def test_doctor_default_transport_refused_in_pytest(tmp_path):
    res = cg.doctor_check([NODE], config_path=str(tmp_path / "none.json"))
    assert not res["ok"] and "refused inside a pytest" in res["detail"]


_FAKE_CLUSTER = json.dumps([{"name": "hscc", "default": True, "hosts": [NODE, OTHER]}])


def test_doctor_check_empty_hosts_resolves_via_doctor_node_hosts(monkeypatch, tmp_path):
    """RT-3: callers pass no hosts — the check must RESOLVE, not short-answer.
    The resolution seam is doctor.py's own ``_run_cluster_list``; no live
    sparkrun, no second transport."""
    import doctor
    monkeypatch.setattr(doctor, "_run_cluster_list", lambda: _FAKE_CLUSTER)
    good = _responder({"state": _state_out()})
    probed = []

    def factory(host):
        probed.append(host)
        return good

    res = cg.doctor_check([], ssh_factory=factory,
                          config_path=str(tmp_path / "none.json"))
    assert probed == [NODE, OTHER]
    assert res["ok"] and "2/2" in res["detail"]


def test_doctor_check_empty_hosts_still_named_when_unresolvable(monkeypatch, tmp_path):
    """``_node_hosts()`` itself returning [] keeps the honest named error —
    the fix resolves hosts, it never invents them."""
    import doctor
    monkeypatch.setattr(doctor, "_run_cluster_list", lambda: "")
    res = cg.doctor_check([], ssh_factory=lambda _h: pytest.fail(
        "no ssh may be attempted while no hosts are resolved"),
        config_path=str(tmp_path / "none.json"))
    assert not res["ok"] and "no cluster hosts resolved" in res["detail"]
    assert res["fatal"] is False


def test_doctor_opt_out_skips_the_probe(tmp_path):
    res = cg.doctor_check([NODE],
                          ssh_factory=lambda _h: pytest.fail("opt-out must not ssh"),
                          config_path=_cfg(tmp_path, {"clock_guard": False}))
    assert res["ok"] and "opted out" in res["detail"]


# ── CLI ─────────────────────────────────────────────────────────────────────

def test_parse_hosts_splits_bootstrap_csv():
    assert cg.parse_hosts(["--hosts", "192.0.2.1,192.0.2.2", "--bootstrap-lines"]) == [NODE, OTHER]
    assert cg.parse_hosts(["--hosts", "192.0.2.1", "192.0.2.2"]) == [NODE, OTHER]


def test_cli_help_unknown_noargs_never_touch_the_fleet(monkeypatch, capsys):
    def forbidden(*_a, **_k):
        pytest.fail("CLI reached the fleet before parsing was settled")

    monkeypatch.setattr(cg, "_default_ssh_factory", forbidden)
    with pytest.raises(SystemExit) as exc:
        cg.main(["--help"])
    assert exc.value.code == 0 and "usage:" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        cg.main(["--typo"])
    assert exc.value.code == 2 and "usage:" in capsys.readouterr().err
    assert cg.main([]) == 2 and "usage:" in capsys.readouterr().out


def test_cli_defaults_to_dry_run(monkeypatch, capsys):
    seen = {}

    def fake_fleet(hosts, **kw):
        seen.update(kw)
        return {"ok": True, "dry_run": kw.get("dry_run"), "nodes": [],
                "guarded": [], "needing_attention": []}

    monkeypatch.setattr(cg, "guard_fleet", fake_fleet)
    assert cg.main(["--hosts", NODE]) == 0
    assert seen["dry_run"] is True and seen["uninstall"] is False
    assert cg.main(["--apply", "--hosts", NODE]) == 0
    assert seen["dry_run"] is False


# ── generated script hygiene ────────────────────────────────────────────────

def test_unknown_mode_raises_before_any_script():
    with pytest.raises(ValueError):
        cg.install_script("install-please")


def test_dropin_states_the_opt_out_with_no_active_directive():
    text = cg.dropin_text()
    lines = [ln for ln in text.splitlines() if ln.strip()]
    assert all(ln.startswith("#") for ln in lines)  # comment-only = chrony-safe
    assert "# rtcsync" in text


def test_command_for_round_trips_the_script():
    import base64
    cmd = cg.command_for("state")
    assert base64.b64decode(cmd.split("'")[3]).decode() == cg.install_script("state")


# ── bash-backed fake node: the REAL script against shimmed tools ────────────

pytestmark_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


# The ONLY system tools the node script (and its shims) resolve outside bin/ —
# symlinked into a fixture-owned sysbin so the script's PATH never contains a
# host directory. Deliberately EXCLUDED: a host ``chronyd`` — its presence is
# simulated only by planting bin/chronyd (or apt-get's drop), never by the
# runner's PATH — and a host ``nvidia-smi``: the GB10 gate must be satisfied
# only by a fixture-planted bin/nvidia-smi, never by the runner's own GPU
# tooling. ``bash`` is here because the shim shebangs resolve it against the
# child's (controlled) PATH.
_SYS_TOOLS = ("bash", "base64", "cat", "chmod", "cp", "env", "grep",
              "mkdir", "mktemp", "mv", "rm")


class FakeNode:
    """Sandbox with shims: sudo (runs the command; ``install`` → cp),
    systemctl (enabled/active/mask in per-unit files), apt-get (drops a fake
    chronyd on PATH), sed (``-i`` comments active rtcsync lines — the one
    rewrite we shim, macOS sed's -i semantics differ from GNU's).

    Hermeticity: the node script runs with PATH = bin:sysbin only, both fully
    fixture-owned. A chrony installed on the CI host can therefore never
    satisfy the script's ``command -v chronyd`` — and a host nvidia-smi can
    never satisfy the GB10 gate — ``command -v`` is pure resolution (a shim
    exiting 1 would still be FOUND), so resolvability itself must be
    fixture-owned."""

    def __init__(self, root):
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        self.sysbin = root / "sysbin"
        self.sysbin.mkdir()
        for tool in _SYS_TOOLS:
            src = shutil.which(tool)
            assert src, f"host lacks {tool!r} — FakeNode sysbin cannot be built"
            os.symlink(src, self.sysbin / tool)
        self.state = root / "units"
        self.state.mkdir()
        self.etc = root / "etc" / "chrony"
        self.conf_d = self.etc / "conf.d"
        self.conf_d.mkdir(parents=True)
        self.main_conf = self.etc / "chrony.conf"
        self.main_conf.write_text("# distro default\n#rtcsync\n")
        self.dropin = self.conf_d / cg.DROPIN_NAME
        self._shim("sudo", r'''[ "$1" = -n ] && shift
if [ "$1" = install ]; then shift; while [ $# -gt 2 ]; do shift; done; cp "$1" "$2"
elif [ "$1" = mkdir ] || [ "$1" = rm ]; then "$@"
else "$@"; fi''')
        self._shim("systemctl", rf'''
S="{self.state}"
st() {{ [ -f "$S/$1.$2" ] && cat "$S/$1.$2" || true; }}
CMD="$1"; shift || true
UNIT=""
for a in "$@"; do case "$a" in -*) ;; *) UNIT="$a"; break ;; esac; done
NOW=0
for a in "$@"; do [ "$a" = --now ] && NOW=1; done
case "$CMD" in
  is-enabled) st "$UNIT" enabled ;;
  is-active)  cat "$S/$UNIT.active" 2>/dev/null || echo inactive ;;
  cat)        [ -f "$S/$UNIT.enabled" ] || exit 1 ;;
  mask)       echo masked > "$S/$UNIT.enabled" ;;
  unmask)     echo disabled > "$S/$UNIT.enabled" ;;
  enable)     echo enabled > "$S/$UNIT.enabled"
              if [ "$NOW" = 1 ]; then echo active > "$S/$UNIT.active"; fi ;;
  start)      echo active > "$S/$UNIT.active" ;;
  restart)    echo active > "$S/$UNIT.active" ;;
  disable)    echo disabled > "$S/$UNIT.enabled"; echo inactive > "$S/$UNIT.active" ;;
esac''')
        self._shim("apt-get", rf'''#!/usr/bin/env bash
[ -x "{self.bin}/chronyd" ] || {{ printf '#!/bin/sh\nexit 0\n' > "{self.bin}/chronyd"; chmod 755 "{self.bin}/chronyd"; }}
echo "Setting up chrony"''')
        self._shim("sed", r'''#!/usr/bin/env bash
# understands ONLY our own invocation: sudo -n sed -i.hscgbak -E <expr> <file>
file="${@: -1}"
out="$file.tmp"
: > "$out"
while IFS= read -r ln || [ -n "$ln" ]; do
  case "$ln" in
    rtcsync*|" rtcsync*") printf '# %s (hscc-clock-guard: off on purpose on GB10)\n' "$ln" >> "$out" ;;
    *) printf '%s\n' "$ln" >> "$out" ;;
  esac
done < "$file"
mv "$out" "$file"''')
        # Default GPU: a GB10 Spark — the fleet's own hardware. The gate tests
        # re-plant it (set_gpu) or remove it; the gate never reads the host.
        self.set_gpu("NVIDIA GB10")

    def set_gpu(self, name):
        """Plant a fixture nvidia-smi answering with GPU *name* ("" = remove)."""
        p = self.bin / "nvidia-smi"
        if not name:
            p.unlink(missing_ok=True)
            return
        p.write_text(f'#!/usr/bin/env bash\necho "{name}"\n')
        p.chmod(0o755)

    def _shim(self, name, body):
        p = self.bin / name
        body = body if body.startswith("#!") else "#!/usr/bin/env bash\n" + body + "\n"
        p.write_text(body)
        p.chmod(0o755)

    def set_unit(self, unit, enabled=None, active=None):
        if enabled is not None:
            (self.state / f"{unit}.enabled").write_text(enabled)
        if active is not None:
            (self.state / f"{unit}.active").write_text(active)

    def run(self, mode):
        script = cg.install_script(mode, main_conf=str(self.main_conf),
                                   conf_d=str(self.conf_d),
                                   dropin_path=str(self.dropin))
        # PATH fully REPLACED (never appended): no host directory — and so no
        # host chrony — is resolvable by the node script.
        env = dict(os.environ, PATH=f"{self.bin}:{self.sysbin}")
        p = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True,
                           env=env, timeout=60)
        return {"ok": p.returncode == 0, "stdout": p.stdout, "stderr": p.stderr,
                "code": p.returncode}


def _stock_node(root):
    """A node as a fresh Ubuntu install reads: no chronyd, timesyncd owning
    time, and one distro image that UN-commented rtcsync (the defect state)."""
    node = FakeNode(root)
    node.set_unit("systemd-timesyncd", enabled="enabled", active="active")
    node.main_conf.write_text("# distro default\nrtcsync\n")
    return node


@pytestmark_bash
def test_real_script_stock_node_becomes_guarded_then_idempotent(tmp_path):
    node = _stock_node(tmp_path)
    out = node.run("install")
    lines = cg._hscc_lines(out["stdout"])
    assert lines["HSCC_RC"] == "0", (out, lines)
    assert lines["HSCC_ACTION"] == "applied"
    actions = lines["HSCC_ACTIONS"].split()
    assert actions == ["install-chrony", "mask-timesyncd", "write-dropin",
                       "comment-rtcsync(1)", "enable-chrony", "start-chrony"], actions
    st = cg._state_from(lines)
    assert cg.guard_problems(st) == [], st
    assert node.dropin.read_text() == cg.dropin_text()
    main = node.main_conf.read_text()
    assert "# rtcsync" in main
    import re
    assert not [ln for ln in main.splitlines() if re.match(r"\s*rtcsync(\s|$)", ln)]

    # a second run finds nothing to do — zero actions, drop-in untouched
    again = cg._hscc_lines(node.run("install")["stdout"])
    assert again["HSCC_ACTION"] == "unchanged" and "HSCC_ACTIONS" not in again


@pytestmark_bash
def test_host_chrony_on_the_runner_path_cannot_reach_the_script(tmp_path, monkeypatch):
    """CI regression (PR #1123, run 52027782560): a host with chrony installed
    made the stock-node arm skip install-chrony and the sudo-refusal arm read
    rc 0 — the script resolved ``command -v chronyd`` into the runner's PATH.
    A stock FakeNode stays 'no chronyd' even with a decoy chronyd FIRST on the
    runner PATH: the node script's PATH is fixture-owned, never inherited."""
    decoy = tmp_path / "runner-path-with-chrony"
    decoy.mkdir()
    (decoy / "chronyd").write_text("#!/bin/sh\nexit 0\n")
    (decoy / "chronyd").chmod(0o755)
    monkeypatch.setenv("PATH", f"{decoy}:{os.environ['PATH']}")
    node = _stock_node(tmp_path)
    lines = cg._hscc_lines(node.run("install")["stdout"])
    assert lines["HSCC_RC"] == "0", (lines,)
    assert lines["HSCC_ACTIONS"].split()[0] == "install-chrony", lines["HSCC_ACTIONS"]


@pytestmark_bash
def test_decoy_sudo_on_the_runner_path_never_reaches_the_script(tmp_path, monkeypatch):
    """The SUDO face of the same CI regression — pinned, not just fixed by
    construction. A runner-style NOPASSWD sudo (runs anything, and MARKS that
    it ran) planted FIRST on the runner PATH must stay unreachable: with the
    fake sudo removed, the script's first privileged step dies at rc 7 with
    the named error, no drop-in appears, and the marker is never written.
    Red before the fixture-owned PATH landed (measured on the appending
    harness: rc 5 with the marker present — the 'refused' steps ran through
    the decoy sudo)."""
    hostbin = tmp_path / "runner-path-with-sudo"
    hostbin.mkdir()
    marker = hostbin / "leaked"
    sudo = hostbin / "sudo"
    sudo.write_text(f'#!/bin/sh\n: >> "{marker}"\nexec "$@"\n')
    sudo.chmod(0o755)
    monkeypatch.setenv("PATH", f"{hostbin}:{os.environ['PATH']}")
    node = _stock_node(tmp_path)
    node.bin.joinpath("sudo").unlink()
    lines = cg._hscc_lines(node.run("install")["stdout"])
    assert lines["HSCC_RC"] == "7" and "apt-get install chrony failed" in lines["HSCC_MSG"]
    assert not node.dropin.exists()
    assert not marker.exists(), "the node script reached a HOST sudo"


@pytestmark_bash
def test_real_script_hand_guarded_node_is_a_clean_noop(tmp_path):
    """THE DoD case: chrony running, timesyncd masked, rtcsync already
    commented by hand — the stage must write NOTHING, not even our drop-in."""
    node = FakeNode(tmp_path)
    node.set_unit("chrony", enabled="enabled", active="active")
    node.set_unit("systemd-timesyncd", enabled="masked", active="inactive")
    (node.bin / "chronyd").write_text("#!/bin/sh\nexit 0\n")
    (node.bin / "chronyd").chmod(0o755)
    out = node.run("install")
    lines = cg._hscc_lines(out["stdout"])
    assert lines["HSCC_ACTION"] == "unchanged", lines
    assert not node.dropin.exists()


@pytestmark_bash
def test_real_script_dry_state_needs_no_root(tmp_path):
    """state mode issues zero sudo calls — a probe of an unreadable system
    still fails honestly, but a healthy one never touches it."""
    node = _stock_node(tmp_path)
    (node.bin / "chronyd").write_text("#!/bin/sh\nexit 0\n")
    (node.bin / "chronyd").chmod(0o755)
    node.bin.joinpath("sudo").unlink()  # no sudo binary at all
    lines = cg._hscc_lines(node.run("state")["stdout"])
    assert lines["HSCC_RC"] == "0"
    assert lines["HSCC_TIMESYNCD_ENABLED"] == "enabled"


@pytestmark_bash
def test_real_script_rollback_restores_timesyncd_and_removes_dropin(tmp_path):
    node = _stock_node(tmp_path)
    node.set_unit("chrony", enabled="enabled", active="active")
    cg._hscc_lines(node.run("install")["stdout"])
    assert node.dropin.exists()

    lines = cg._hscc_lines(node.run("uninstall")["stdout"])
    assert lines["HSCC_RC"] == "0" and lines["HSCC_ACTION"].startswith("rolled-back")
    assert not node.dropin.exists()
    assert (node.state / "systemd-timesyncd.enabled").read_text().strip() == "enabled"
    assert (node.state / "systemd-timesyncd.active").read_text().strip() == "active"
    assert (node.state / "chrony.enabled").read_text().strip() == "disabled"
    # rollback leaves the rtcsync opt-out IN PLACE — documented, not a drift
    assert "# rtcsync" in node.main_conf.read_text()


@pytestmark_bash
def test_real_script_sudo_refusal_fails_the_named_step(tmp_path):
    """No sudo binary at all: the first privileged step fails THAT node with
    a named error and rc — it never reads as guarded."""
    node = _stock_node(tmp_path)
    node.bin.joinpath("sudo").unlink()
    lines = cg._hscc_lines(node.run("install")["stdout"])
    assert lines["HSCC_RC"] == "7" and "apt-get install chrony failed" in lines["HSCC_MSG"]
    assert not node.dropin.exists()


@pytestmark_bash
def test_real_script_comment_pass_covers_conf_d_files_too(tmp_path):
    node = _stock_node(tmp_path)
    (node.conf_d / "10-site.conf").write_text("server time.example.gov iburst\nrtcsync\n")
    lines = cg._hscc_lines(node.run("install")["stdout"])
    assert "comment-rtcsync(2)" in lines["HSCC_ACTIONS"]
    assert cg._state_from(lines)["rtcsync_active"] == 0
    assert "# rtcsync" in (node.conf_d / "10-site.conf").read_text()


# ── the GB10 gate on the REAL script: a non-GB10 name is a zero-touch no-op ──

@pytestmark_bash
def test_real_script_non_gb10_install_touches_nothing(tmp_path):
    """The reviewer's public-hardware law: a non-GB10 GPU name reports
    not-needed and NOTHING is mutated. Pinned hard: sudo is removed from the
    sandbox entirely, so even one attempted privileged step would fail the
    run — rc 0 with 'not-needed' proves the gate exited before any of it."""
    node = _stock_node(tmp_path)
    node.set_gpu("NVIDIA H200")
    node.bin.joinpath("sudo").unlink()
    lines = cg._hscc_lines(node.run("install")["stdout"])
    assert lines["HSCC_RC"] == "0" and lines["HSCC_ACTION"] == "not-needed", lines
    assert lines["HSCC_GB10"] == "0" and lines["HSCC_GPU_NAME"] == "NVIDIA H200"
    assert not node.dropin.exists()
    assert not (node.bin / "chronyd").exists(), "apt-get ran on a non-GB10 node"
    # timesyncd files untouched — the shim never got a mask/disable call
    assert (node.state / "systemd-timesyncd.enabled").read_text() == "enabled"
    assert (node.state / "systemd-timesyncd.active").read_text() == "active"
    # the stock rtcsync line stays exactly where it is: we do not own this node
    assert node.main_conf.read_text() == "# distro default\nrtcsync\n"


@pytestmark_bash
def test_real_script_no_nvidia_smi_is_not_needed(tmp_path):
    """An absent nvidia-smi is simply 'no GB10 name' — not-needed, not an error."""
    node = _stock_node(tmp_path)
    node.set_gpu("")
    node.bin.joinpath("sudo").unlink()
    lines = cg._hscc_lines(node.run("install")["stdout"])
    assert lines["HSCC_RC"] == "0" and lines["HSCC_ACTION"] == "not-needed"
    assert lines["HSCC_GB10"] == "0"


@pytestmark_bash
def test_real_script_uninstall_on_non_gb10_touches_nothing(tmp_path):
    """Rollback is gated too: a machine we never guarded keeps its timesyncd.
    (Gate leak + no sudo binary would surface as rc 5 'unmask refused'.)"""
    node = _stock_node(tmp_path)
    node.set_gpu("NVIDIA H200")
    node.bin.joinpath("sudo").unlink()
    lines = cg._hscc_lines(node.run("uninstall")["stdout"])
    assert lines["HSCC_RC"] == "0" and lines["HSCC_ACTION"] == "not-needed", lines
    assert (node.state / "systemd-timesyncd.enabled").read_text() == "enabled"


@pytestmark_bash
def test_host_nvidia_smi_cannot_satisfy_the_gate(tmp_path, monkeypatch):
    """The gate face of the PATH-seal law (fcb81ce658/299d7a42a8): a GB10-answering
    nvidia-smi planted FIRST on the RUNNER PATH must stay invisible to the node
    script — a fixture without bin/nvidia-smi stays 'no GB10'."""
    decoy = tmp_path / "runner-path-with-nvidia"
    decoy.mkdir()
    (decoy / "nvidia-smi").write_text('#!/bin/sh\necho "NVIDIA GB10"\n')
    (decoy / "nvidia-smi").chmod(0o755)
    monkeypatch.setenv("PATH", f"{decoy}:{os.environ['PATH']}")
    node = _stock_node(tmp_path)
    node.set_gpu("")
    node.bin.joinpath("sudo").unlink()
    lines = cg._hscc_lines(node.run("install")["stdout"])
    assert lines["HSCC_RC"] == "0" and lines["HSCC_ACTION"] == "not-needed", lines
    assert not node.dropin.exists()


@pytestmark_bash
def test_real_script_state_mode_reports_the_gpu_answer(tmp_path):
    """state mode is where the doctor learns the gate answer — it must carry
    GPU_NAME/GB10 next to the chrony fields, still with zero sudo."""
    node = _stock_node(tmp_path)
    node.bin.joinpath("sudo").unlink()
    lines = cg._hscc_lines(node.run("state")["stdout"])
    assert lines["HSCC_RC"] == "0"
    assert lines["HSCC_GPU_NAME"] == "NVIDIA GB10" and lines["HSCC_GB10"] == "1"

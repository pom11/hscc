"""t_ca46414d — the three runtime doctor rows, against fake trees only.

Every check's default target is operator state (the runtime checkout, the live
interpreters, ~/Library/LaunchAgents), so each test builds a tmp tree and
injects its probes; the no-injection-under-pytest REFUSAL is pinned per check
so a future caller cannot silently aim a suite at the live machine.
"""

import json
import plistlib

import doctor
import doctor_hermes_runtime as dhr


class _Res:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


# ---------------------------------------------------------------------------
# 1. hermes runtime pin
# ---------------------------------------------------------------------------

TAG = "v9.9.9"
PIN_PATCHES = ["fix(kanban): alpha", "feat(kanban): beta"]


def _pin_fixture(tmp_path, subjects=PIN_PATCHES, describe=None, tag=TAG,
                 ancestor=0):
    """Fake runtime-versions.json + patches/hermes + a scripted git runner.

    ``ancestor`` is the exit code of the ANCESTRY read (0 = the pinned tag sits
    under HEAD, 1 = it does not) — t_782a7562 moved this row's verdict off
    `git describe` and onto that read plus the commit set, so a fake that only
    scripted `describe` no longer describes a runtime at all.
    """
    rv = tmp_path / "runtime-versions.json"
    rv.write_text(json.dumps(
        {"dependencies": {"hermes-agent": {"repo": "x/y", "tag": tag}}}))
    pdir = tmp_path / "patches" / "hermes"
    pdir.mkdir(parents=True)
    for i, s in enumerate(subjects):
        (pdir / f"{i:04d}-x.patch").write_text(
            f"From 000\nSubject: [PATCH] {s}\n\nbody\n")

    described = describe if describe is not None else f"{tag}-2-abc1234"

    def runner(argv):
        if "describe" in argv:
            return _Res(0, described + "\n")
        if "merge-base" in argv:
            return _Res(ancestor)
        if "log" in argv:
            return _Res(0, "\n".join(subjects) + "\n")
        return _Res(128, "", "not a git repo")

    return rv, pdir, runner


def test_runtime_pin_ok_on_full_carrier(tmp_path):
    rv, pdir, runner = _pin_fixture(tmp_path)
    res = dhr.check_runtime_pin(tmp_path / "checkout", _runner=runner,
                                runtime_versions=rv, patches_dir=pdir)
    assert res["ok"] is True, res
    assert "carrier" in res["detail"] and TAG in res["detail"]


def test_runtime_pin_fail_off_pinned_tag(tmp_path):
    """A checkout the pin is NOT an ancestor of (behind, or diverged) stays
    red — the face t_782a7562 must not regress."""
    rv, pdir, runner = _pin_fixture(tmp_path, describe="v0.1.0-3-deadbee",
                                    ancestor=1)
    res = dhr.check_runtime_pin(tmp_path, _runner=runner,
                                runtime_versions=rv, patches_dir=pdir)
    assert res["ok"] is False
    assert "not at or above" in res["detail"]
    assert "v0.1.0" in res["detail"] and TAG in res["fix"]


def test_runtime_pin_fail_missing_carrier_commit(tmp_path):
    rv, pdir, runner = _pin_fixture(tmp_path)

    def thinner(argv):  # history carries only the first patch
        if "log" in argv:
            return _Res(0, PIN_PATCHES[0] + "\n")
        return runner(argv)

    res = dhr.check_runtime_pin(tmp_path, _runner=thinner,
                                runtime_versions=rv, patches_dir=pdir)
    assert res["ok"] is False
    assert "beta" in res["detail"] and "apply_patches" in res["fix"]


def test_runtime_pin_fail_tag_unreachable(tmp_path):
    """The tag itself does not resolve: git exits outside {0, 1} on the
    ancestry read, which is a missing tag, not a drifted checkout."""
    rv, pdir, runner = _pin_fixture(tmp_path)

    def no_tag(argv):
        if "merge-base" in argv:
            return _Res(128, "", "Not a valid object name")
        return runner(argv)

    res = dhr.check_runtime_pin(tmp_path, _runner=no_tag,
                                runtime_versions=rv, patches_dir=pdir)
    assert res["ok"] is False and "fetch --tags" in res["fix"]
    assert "cannot read the pinned tag" in res["detail"]


def test_runtime_pin_describe_is_display_only(tmp_path):
    """t_782a7562: no `git describe` answer can flip this row.

    Upstream cuts a canary tag on the same commit as the release tag and
    describe breaks that tie by its own precedence, so a describe that names
    the canary — or fails outright — must not redden a checkout the pin sits
    under with exactly the carrier above it.
    """
    rv, pdir, _ = _pin_fixture(tmp_path)

    def scripted(describe_argv_ok=True, described=""):
        def runner(argv):
            if "describe" in argv:
                if not describe_argv_ok:
                    return _Res(128, "", "No names found")
                return _Res(0, described + "\n")
            if "merge-base" in argv:
                return _Res(0)
            if "log" in argv:
                return _Res(0, "\n".join(PIN_PATCHES) + "\n")
            return _Res(128, "", "not a git repo")
        return runner

    canary = "canary.20261224T205128Z-" + TAG
    res = dhr.check_runtime_pin(tmp_path, _runner=scripted(described=canary),
                                runtime_versions=rv, patches_dir=pdir)
    assert res["ok"] is True, res
    # The name shown is the one describe answered with — a display string,
    # never the reason the row was red.
    assert "carrier" in res["detail"]

    res2 = dhr.check_runtime_pin(tmp_path, _runner=scripted(describe_argv_ok=False),
                                 runtime_versions=rv, patches_dir=pdir)
    assert res2["ok"] is True, res2
    assert TAG in res2["detail"], \
        "with no name available the row names the pin and the commit count"


def test_runtime_pin_fail_missing_pinned_tag_in_config(tmp_path):
    pdir = tmp_path / "patches"
    pdir.mkdir()
    (pdir / "0001-x.patch").write_text("Subject: [PATCH] a\n\n")
    rv = tmp_path / "runtime-versions.json"
    rv.write_text(json.dumps({"dependencies": {}}))
    res = dhr.check_runtime_pin(tmp_path, _runner=lambda argv: _Res(0, "x"),
                                runtime_versions=rv, patches_dir=pdir)
    assert res["ok"] is False and "runtime-versions.json" in res["detail"]


def test_runtime_pin_refuses_uninjected_under_pytest():
    # The pytest marker is TRUE right here, with nothing injected.
    res = dhr.check_runtime_pin()
    assert res["ok"] is False and "refused" in res["detail"]
    assert "_runner" in res["detail"]


def test_derived_subjects_match_the_real_carrier_series():
    """Regression for the 2.5-cutover near-miss: `git am` FOLDS and re-wraps
    long patch subjects, so a naive one-line / exact-equal derivation matched
    nothing. Read the repo's own patches/hermes/ (pure file reads — the git
    half stays injected). The series length is DERIVED from the directory
    listing, never a literal: appending a carrier patch must never redden
    this row again. The fold teeth are self-discovering — every patch whose
    raw Subject header wraps is re-checked independently against its derived
    subject, so 0001..00N and anything added later are all covered."""
    from pathlib import Path
    import apply_patches
    here = Path(dhr.__file__).resolve().parent
    pdir = here.parent / "patches" / "hermes"
    files = sorted(pdir.glob("*.patch"))
    subs = dhr._patch_subjects(pdir)
    # one subject per carrier patch (a Subject-less header silently drops)
    assert len(subs) == len(files), [f.name for f in files]
    assert all("\n" not in s and not s.startswith("[PATCH") for s in subs), subs
    assert subs[0] == "fix(kanban): rewrite unknown create-assignee to " \
        "default_assignee", subs[0]
    # The formerly-folded subjects: independently find each wrapped Subject
    # header and require its FINAL continuation fragment to survive verbatim
    # in the derived subject. A parse that stops at the fold truncates the
    # subject yet still passes the newline/leak checks — this catches it.
    folded = 0
    for f, s in zip(files, subs):
        lines = f.read_text(errors="replace").splitlines()
        i = next(i for i, line in enumerate(lines)
                 if line.startswith("Subject:"))
        cont = []
        j = i + 1
        while j < len(lines) and lines[j][:1] in (" ", "\t"):
            cont.append(lines[j].strip())
            j += 1
        if not cont:
            continue
        folded += 1
        # The fragment may itself be an RFC2047 encoded-word (0020): the
        # fold law is about CONTENT surviving the join, so the fragment is
        # decoded with the SAME production helper before the membership
        # check — raw-vs-decoded would pin the pre-decode shape.
        frag = apply_patches._decode_encoded_words(cont[-1])
        assert frag in s, (f.name, s)
    assert folded, "no folded Subject headers in patches/hermes/ — the fold " \
        "regression this test exists for can no longer be exercised here"


# ---------------------------------------------------------------------------
# 2. memori envs — managed installs AND the runtime venv
# ---------------------------------------------------------------------------

def _memori_tree(tmp_path, n_envs=2):
    """installs/i1/environments/e{n}/venv/bin/python + hermes-agent/venv."""
    home = tmp_path / ".hermes"
    for n in range(n_envs):
        py = home / "installs" / "i1" / "environments" / f"e{n}" / "venv" / "bin" / "python"
        py.parent.mkdir(parents=True)
        py.write_text("#!fake\n")
    runtime = home / "hermes-agent" / "venv" / "bin" / "python"
    runtime.parent.mkdir(parents=True)
    runtime.write_text("#!fake\n")
    return home, runtime


def _memori_runner(fail_for=()):
    def runner(argv):
        return _Res(1 if argv[0] in {str(p) for p in fail_for} else 0)
    return runner


def test_memori_envs_ok_covers_runtime_venv(tmp_path):
    home, runtime = _memori_tree(tmp_path)
    seen = []

    def spy(argv):
        seen.append(argv[0])
        return _Res(0)

    res = dhr.check_memori_envs(str(home), hermes_root=home / "hermes-agent",
                                _runner=spy)
    assert res["ok"] is True, res
    assert str(runtime) in seen, "the runtime venv MUST be probed — the " \
        "ensure_memori_sdk glob gap is exactly what this row exists for"


def test_memori_envs_fail_managed_env_missing_sdk(tmp_path):
    home, _ = _memori_tree(tmp_path)
    bad = home / "installs" / "i1" / "environments" / "e0" / "venv" / "bin" / "python"
    res = dhr.check_memori_envs(str(home), hermes_root=home / "hermes-agent",
                                _runner=_memori_runner(fail_for=[bad]))
    assert res["ok"] is False and str(bad) in res["detail"]


def test_memori_envs_probe_a_live_install_with_the_test_marker(tmp_path):
    """Hermes leaves test-environment/ on the live install after its own
    tests; the row must still probe the environment the launcher runs."""
    import hashlib

    home, _ = _memori_tree(tmp_path)
    checkout = home / "hermes-agent"
    (checkout / ".hermes" / "bin").mkdir(parents=True)
    (checkout / ".hermes" / "bin" / "hermes").write_text("#!/bin/sh\n")
    root = home / "installs" / hashlib.sha256(
        str(checkout.resolve()).encode()).hexdigest()[:16]
    live = root / "environments" / "live" / "venv" / "bin" / "python"
    live.parent.mkdir(parents=True)
    live.write_text("")
    (live.parents[1] / "pyvenv.cfg").write_text("home = bin\n")
    (root / "facts.json").write_text(json.dumps(
        {"packages": {"venv": {"environment": str(live.parents[1])}}}))
    (root / "test-environment").mkdir()
    res = dhr.check_memori_envs(str(home), hermes_root=checkout,
                                _runner=_memori_runner(fail_for=[live]))
    assert res["ok"] is False and str(live) in res["detail"]


def test_memori_envs_fail_runtime_venv_missing_sdk(tmp_path):
    """The 2.5 regression: every managed env green, runtime venv dark."""
    home, runtime = _memori_tree(tmp_path)
    res = dhr.check_memori_envs(str(home), hermes_root=home / "hermes-agent",
                                _runner=_memori_runner(fail_for=[runtime]))
    assert res["ok"] is False
    assert str(runtime) in res["detail"]
    assert "outside the ensure script's glob" in res["fix"]


def test_memori_envs_fail_runtime_venv_absent(tmp_path):
    home, runtime = _memori_tree(tmp_path)
    runtime.unlink()
    res = dhr.check_memori_envs(str(home), hermes_root=home / "hermes-agent",
                                _runner=_memori_runner())
    assert res["ok"] is False and "runtime venv missing" in res["detail"]


def test_memori_envs_refuses_uninjected_under_pytest():
    res = dhr.check_memori_envs()
    assert res["ok"] is False and "refused" in res["detail"]


def test_memori_envs_default_root_is_home_dot_hermes_agent(tmp_path):
    """Reviewer fixup: the default root resolution (NO hermes_root= seam —
    exactly the shape the live doctor run takes) must land on
    ``<home>/hermes-agent``, NOT ``home.parent``. The pre-fix
    ``home.parent / 'hermes-agent'`` aimed the probe one level too high
    (``~/hermes-agent``) and false-failed a healthy fleet with 'runtime
    venv missing'. RED before the shared-helper fix: the runtime probe
    path does not exist and the row fails on a green tree."""
    home, runtime = _memori_tree(tmp_path)
    seen = []

    def spy(argv):
        seen.append(argv[0])
        return _Res(0)

    # hermes_home injected (the suite gate), hermes_root NOT — the root must
    # resolve to <home>/hermes-agent via the SAME helper check_runtime_pin
    # aims with.
    res = dhr.check_memori_envs(str(home), _runner=spy)
    assert res["ok"] is True, res
    assert str(runtime) in seen, seen


# ---------------------------------------------------------------------------
# 3. gateway plist HSCC env block
# ---------------------------------------------------------------------------

def _write_plist(path, env):
    path.write_bytes(plistlib.dumps({"Label": "ai.hermes.gateway",
                                     "EnvironmentVariables": env}))
    return path


def test_gateway_plist_env_ok(tmp_path):
    p = _write_plist(tmp_path / "g.plist", {k: "v" for k in
                                            dhr.GATEWAY_HSCC_ENV_KEYS})
    res = dhr.check_gateway_plist_env(plist_path=p)
    assert res["ok"] is True and "4 HSCC env key(s)" in res["detail"]


def test_gateway_plist_env_fail_missing_keys(tmp_path):
    env = {k: "v" for k in dhr.GATEWAY_HSCC_ENV_KEYS}
    del env["HSCC_MAX_IN_PROGRESS"]
    env["HSCC_MEMORI_AUGMENT_MODEL"] = "   "  # blank == absent
    p = _write_plist(tmp_path / "g.plist", env)
    res = dhr.check_gateway_plist_env(plist_path=p)
    assert res["ok"] is False
    assert "HSCC_MAX_IN_PROGRESS" in res["detail"]
    assert "HSCC_MEMORI_AUGMENT_MODEL" in res["detail"]


def test_gateway_plist_env_fail_no_env_block(tmp_path):
    p = tmp_path / "g.plist"
    p.write_bytes(plistlib.dumps({"Label": "ai.hermes.gateway"}))
    res = dhr.check_gateway_plist_env(plist_path=p)
    assert res["ok"] is False and "no EnvironmentVariables" in res["detail"]


def test_gateway_plist_env_fail_plist_absent(tmp_path):
    res = dhr.check_gateway_plist_env(plist_path=tmp_path / "gone.plist")
    assert res["ok"] is False and "no gateway plist" in res["detail"]


def test_gateway_plist_env_fail_unparseable(tmp_path):
    p = tmp_path / "g.plist"
    p.write_bytes(b"not a plist")
    res = dhr.check_gateway_plist_env(plist_path=p)
    assert res["ok"] is False and "cannot parse" in res["detail"]


def test_gateway_plist_env_refuses_uninjected_under_pytest():
    res = dhr.check_gateway_plist_env()
    assert res["ok"] is False and "refused" in res["detail"]


# ---------------------------------------------------------------------------
# 4. gateway plist Hermes service identity (t_2b16f873)
# ---------------------------------------------------------------------------

_IDENTITY_ARGS = ["/sandbox/venv/bin/python", "-m", "hermes_cli.main",
                  "gateway", "run"]
_IDENTITY_ENV = {"HERMES_HOME": "/sandbox/home/.hermes",
                 "HERMES_SUPERVISED_CHILD": "1"}


def _write_identity_plist(path, args=None, env=None):
    path.write_bytes(plistlib.dumps({
        "Label": "ai.hermes.gateway",
        "ProgramArguments": _IDENTITY_ARGS if args is None else args,
        "EnvironmentVariables": (_IDENTITY_ENV if env is None else env)}))
    return path


def test_service_identity_ok(tmp_path):
    p = _write_identity_plist(tmp_path / "gw.plist")
    res = dhr.check_gateway_service_identity(plist_path=str(p))
    assert res["ok"] is True and res["fatal"] is False, res
    assert res["name"] == dhr.CHECK_NAME_IDENTITY


def test_service_identity_names_each_violation(tmp_path):
    """var-missing, --replace, and BOTH at once — the row names whichever of
    the two is missing, always both when both are (Hermes' own branches check
    them in opposite order and each hides the other; a worker's death string
    names only one)."""
    r1 = dhr.check_gateway_service_identity(plist_path=str(
        _write_identity_plist(
            tmp_path / "a.plist",
            env={"HERMES_HOME": "/sandbox/home/.hermes"})))
    assert r1["ok"] is False and "HERMES_SUPERVISED_CHILD" in r1["detail"]

    r2 = dhr.check_gateway_service_identity(plist_path=str(
        _write_identity_plist(tmp_path / "b.plist",
                              args=_IDENTITY_ARGS + ["--replace"])))
    assert r2["ok"] is False and "--replace" in r2["detail"]

    r3 = dhr.check_gateway_service_identity(plist_path=str(
        _write_identity_plist(
            tmp_path / "c.plist", args=_IDENTITY_ARGS + ["--replace"],
            env={})))
    assert r3["ok"] is False
    assert "HERMES_SUPERVISED_CHILD" in r3["detail"]
    assert "--replace" in r3["detail"]
    # The fix names the repair OWNER and the reload that lands it — this
    # row is detect-only and never touches launchd or writes the plist.
    assert "ensure_gateway_plist.py --apply" in r3["fix"]
    assert "reload" in r3["fix"]
    assert "launchctl" not in r3["fix"]


def test_service_identity_skips_absent_plist(tmp_path):
    # No job installed is not a failure — the env-block row owns that alarm
    # (doctor_supervision fail-open rule).
    res = dhr.check_gateway_service_identity(
        plist_path=str(tmp_path / "absent.plist"))
    assert res["ok"] is True and "skipped" in res["detail"]


def test_service_identity_fail_unparseable(tmp_path):
    p = tmp_path / "bad.plist"
    p.write_bytes(b"not a plist at all")
    res = dhr.check_gateway_service_identity(plist_path=str(p))
    assert res["ok"] is False and "cannot parse" in res["detail"]


def test_service_identity_refuses_uninjected_under_pytest():
    res = dhr.check_gateway_service_identity()
    assert res["ok"] is False and "refused" in res["detail"]


# ---------------------------------------------------------------------------
# registry wiring
# ---------------------------------------------------------------------------

def test_doctor_constants_equal_feature_check_names():
    assert doctor._HERMES_RUNTIME_PIN_CHECK_NAME == dhr.CHECK_NAME_PIN
    assert doctor._MEMORI_ENVS_CHECK_NAME == dhr.CHECK_NAME_MEMORI
    assert doctor._GATEWAY_PLIST_ENV_CHECK_NAME == dhr.CHECK_NAME_PLIST
    assert doctor._GATEWAY_SERVICE_IDENTITY_CHECK_NAME == \
        dhr.CHECK_NAME_IDENTITY


def test_rows_inject_verdicts_through_run_doctor_seams(tmp_path, monkeypatch):
    """The three seams land as three rows via **feature_rows — no new
    run_doctor keyword exists (registry contract)."""
    import inspect
    params = inspect.signature(doctor.run_doctor).parameters
    for seam in ("_hermes_runtime_pin_check", "_memori_envs_check",
                 "_gateway_plist_env_check",
                 "_gateway_service_identity_check"):
        assert seam not in params

    injected = {
        "_hermes_runtime_pin_check": lambda: {
            "name": dhr.CHECK_NAME_PIN, "ok": True, "fatal": False,
            "detail": "seam pin", "fix": ""},
        "_memori_envs_check": lambda: {
            "name": dhr.CHECK_NAME_MEMORI, "ok": True, "fatal": False,
            "detail": "seam memori", "fix": ""},
        "_gateway_plist_env_check": lambda: {
            "name": dhr.CHECK_NAME_PLIST, "ok": True, "fatal": False,
            "detail": "seam plist", "fix": ""},
        "_gateway_service_identity_check": lambda: {
            "name": dhr.CHECK_NAME_IDENTITY, "ok": True, "fatal": False,
            "detail": "seam identity", "fix": ""},
    }
    # Render the registry directly (run_doctor's fleet legs shell out); the
    # render path is the same one run_doctor() calls.
    rows = doctor_rows_render(injected)
    by_name = {r.name: r for r in rows}
    assert by_name[dhr.CHECK_NAME_PIN].detail == "seam pin"
    assert by_name[dhr.CHECK_NAME_MEMORI].detail == "seam memori"
    assert by_name[dhr.CHECK_NAME_PLIST].detail == "seam plist"
    assert by_name[dhr.CHECK_NAME_IDENTITY].detail == "seam identity"


def doctor_rows_render(seams):
    import doctor_rows
    return doctor_rows.render_rows(
        doctor, [s for s in doctor.FEATURE_CHECK_ROWS
                 if s.seam_kwarg in seams], seams)


def test_registry_entry_point_dispatches_per_row_and_refuses():
    """build_row calls feature.doctor_check(**row_kwargs); with the marker set
    and no seam injected, each dispatch name must route to its own check and
    each must REFUSE — never raise, never read."""
    assert dhr.doctor_check(pin_row=dhr.CHECK_NAME_PIN)["name"] \
        == dhr.CHECK_NAME_PIN
    res_m = dhr.doctor_check(memori_row=dhr.CHECK_NAME_MEMORI)
    res_p = dhr.doctor_check(plist_row=dhr.CHECK_NAME_PLIST)
    res_i = dhr.doctor_check(identity_row=dhr.CHECK_NAME_IDENTITY)
    for res in (res_m, res_p, res_i):
        assert res["ok"] is False and "refused" in res["detail"], res
    assert res_m["name"] == dhr.CHECK_NAME_MEMORI
    assert res_p["name"] == dhr.CHECK_NAME_PLIST
    assert res_i["name"] == dhr.CHECK_NAME_IDENTITY


# ── installed payload: no carrier manifest (t_4d99f345) ──────────────────────
#
# Measured on the brew 2.24.0 install: the rows run from ~/.hermes/plugins,
# which ships no patches/ folder, and the row answered
#   "no carrier patches found under ~/.hermes/plugins/patches/hermes"
#   fix: "Re-checkout the hscc repo — patches/hermes/*.patch is the carrier
#         manifest this row verifies against."
# on a runtime that sat ON the pin and carried the 0021 gate. The checkout-side
# checks need no manifest, so the row now reports from the checkout and names
# what stayed unverified — it never tells a person to re-checkout a repo their
# payload was never supposed to carry.

def test_runtime_pin_installed_payload_reports_from_checkout(tmp_path):
    rv = tmp_path / "runtime-versions.json"
    rv.write_text(json.dumps(
        {"dependencies": {"hermes-agent": {"repo": "x/y", "tag": TAG}}}))
    pdir = tmp_path / "plugins-payload" / "patches" / "hermes"
    pdir.mkdir(parents=True)                      # the fan-out: exists, empty
    carried = "feat(kanban): generic dispatch gate — the veto hook before claim"

    def runner(argv):
        if "describe" in argv:
            return _Res(0, f"{TAG}\n")
        if "merge-base" in argv:
            return _Res(0)
        if "log" in argv:
            return _Res(0, carried + "\n")
        return _Res(128, "", "not a git repo")

    res = dhr.check_runtime_pin(tmp_path / "checkout", _runner=runner,
                                runtime_versions=rv, patches_dir=pdir)
    assert res["ok"] is True, res
    assert "UNVERIFIED" in res["detail"], \
        "the carriers this payload cannot see must stay named-unverified"
    assert "Re-checkout" not in res["detail"] and \
           "Re-checkout" not in res["fix"], res


def test_runtime_pin_installed_payload_still_red_when_gate_absent(tmp_path):
    rv = tmp_path / "runtime-versions.json"
    rv.write_text(json.dumps(
        {"dependencies": {"hermes-agent": {"repo": "x/y", "tag": TAG}}}))
    pdir = tmp_path / "plugins-payload2" / "patches" / "hermes"
    pdir.mkdir(parents=True)

    def runner(argv):
        if "describe" in argv:
            return _Res(0, f"{TAG}\n")
        if "merge-base" in argv:
            return _Res(0)
        if "log" in argv:
            return _Res(0, "feat(kanban): something else\n")
        return _Res(128, "", "not a git repo")

    res = dhr.check_runtime_pin(tmp_path / "checkout", _runner=runner,
                                runtime_versions=rv, patches_dir=pdir)
    assert res["ok"] is False and "missing" in res["detail"], res
